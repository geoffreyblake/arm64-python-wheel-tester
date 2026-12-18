import re

from aws_cdk import (
    ArnFormat,
    CfnOutput,
    CfnParameter,
    Duration,
    Size,
    Stack,
    aws_batch as batch,
    aws_ec2 as ec2,
    aws_ecs as ecs,
    aws_events as events,
    aws_events_targets as events_targets,
    aws_iam as iam,
    aws_logs as logs,
    aws_s3 as s3,
    aws_scheduler as scheduler,
    aws_scheduler_targets as scheduler_targets,
    aws_sns as sns,
    aws_sns_subscriptions as sns_subscriptions,
)
from constructs import Construct

# test/run-on-batch.sh refers to the queue by this name, and to its repository's
# job definition by this prefix and the repository's owner.
JOB_QUEUE_NAME = 'arm64-wheel-tester'
JOB_DEFINITION_PREFIX = 'arm64-wheel-tester-'
REPOSITORY_NAME = 'arm64-python-wheel-tester'
GITHUB_OIDC_HOST = 'token.actions.githubusercontent.com'
GITHUB_ENVIRONMENT = 'batch'

# Runs in the job container before the repository is checked out: fetch the
# commit given in the job's parameters and hand over to its test/batch-job.sh.
JOB_BOOTSTRAP = r'''set -euo pipefail
[[ $1 =~ ^[0-9a-f]{40}$ ]] || { echo "not a commit SHA: $1" >&2; exit 2; }
dnf install -y -q git-core
repo=/var/lib/wheel-tester/$AWS_BATCH_JOB_ID
git init -q "$repo"
git -C "$repo" fetch -q --depth=1 "$REPO_URL" "$1"
git -C "$repo" checkout -q --detach FETCH_HEAD
exec "$repo/test/batch-job.sh"
'''


class Arm64WheelTesterStack(Stack):

    def __init__(self, scope: Construct, id: str, **kwargs) -> None:
        super().__init__(scope, id, **kwargs)

        # The owners of the arm64-python-wheel-tester repositories whose workflows
        # may run the tests here (cdk.json, or -c github_owners=a,b). Each gets
        # its own role, job definition, logs and results prefix; the hosts and
        # the queue are shared, so their jobs run one after the other.
        github_owners = self.node.try_get_context('github_owners')
        if isinstance(github_owners, str):
            github_owners = github_owners.split(',')
        if not github_owners:
            raise ValueError('set the github_owners context to the repositories\' owners')
        for owner in github_owners:
            if not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?', owner):
                raise ValueError(f'not a GitHub owner: {owner!r}')
        if len(set(github_owners)) != len(github_owners):
            raise ValueError(f'github_owners lists an owner twice: {github_owners}')
        alert_email = CfnParameter(self, 'AlertEmail',
            description='Email address that gets the region\'s GuardDuty findings').value_as_string

        vpc = ec2.Vpc(self, 'Vpc',
            nat_gateways=0,
            subnet_configuration=[ec2.SubnetConfiguration(name='public', subnet_type=ec2.SubnetType.PUBLIC)])
        security_group = ec2.SecurityGroup(self, 'HostSecurityGroup', vpc=vpc, allow_all_outbound=True,
            description='Wheel tester Batch hosts: outbound only')

        launch_template = ec2.LaunchTemplate(self, 'HostLaunchTemplate',
            # No AMI here, so that Batch can move the hosts to the latest ECS AMI.
            # 16 tests at a time (one per vCPU) fill up to about 125 GiB and write
            # faster than gp3's default 125 MiB/s and 3,000 IOPS. A 4xlarge's EBS
            # baseline is lower than 1,000 MiB/s, but a run needs more for only a
            # few minutes, well within the 30 minutes a day it can burst.
            block_devices=[ec2.BlockDevice(device_name='/dev/xvda',
                volume=ec2.BlockDeviceVolume.ebs(200, volume_type=ec2.EbsDeviceVolumeType.GP3,
                    iops=16000, throughput=1000, encrypted=True))],
            # Hop limit 1 keeps the test containers away from the host's credentials.
            require_imdsv2=True,
            http_put_response_hop_limit=1)

        compute_environment = batch.ManagedEc2EcsComputeEnvironment(self, 'ComputeEnvironment',
            vpc=vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC),
            security_groups=[security_group],
            # Tried in this order (see the allocation strategy below): m7g only when
            # the newer types have no capacity.
            instance_types=[ec2.InstanceType('m9g.4xlarge'), ec2.InstanceType('m8g.4xlarge'),
                            ec2.InstanceType('m7g.4xlarge')],
            use_optimal_instance_classes=False,
            allocation_strategy=batch.AllocationStrategy.BEST_FIT_PROGRESSIVE,
            minv_cpus=0,
            maxv_cpus=16,
            images=[batch.EcsMachineImage(image_type=batch.EcsMachineImageType.ECS_AL2023)],
            launch_template=launch_template,
            update_to_latest_image_version=True,
            # Let a running job finish (see the job timeout) before an update replaces its host.
            update_timeout=Duration.hours(2))

        # BEST_FIT_PROGRESSIVE picks the lowest price per vCPU, which is m7g. The
        # ordered variant follows instance_types instead; aws-cdk-lib has no enum
        # value for it yet.
        compute_environment.node.default_child.add_property_override(
            'ComputeResources.AllocationStrategy', 'BEST_FIT_PROGRESSIVE_ORDERED')
        # With no version, Batch launches the template's $Default version, which a
        # stack update does not move. Naming the latest version makes every change
        # to the template update the compute environment, so new hosts get it.
        compute_environment.node.default_child.add_property_override(
            'ComputeResources.LaunchTemplate.Version', launch_template.latest_version_number)

        queue = batch.JobQueue(self, 'JobQueue',
            job_queue_name=JOB_QUEUE_NAME,
            compute_environments=[batch.OrderedComputeEnvironment(compute_environment=compute_environment, order=1)],
            job_state_time_limit_actions=[
                batch.JobStateTimeLimitAction(max_time=Duration.hours(1),
                    reason=batch.JobStateTimeLimitActionsReason.INSUFFICIENT_INSTANCE_CAPACITY),
                batch.JobStateTimeLimitAction(max_time=Duration.minutes(10),
                    reason=batch.JobStateTimeLimitActionsReason.JOB_RESOURCE_REQUIREMENT),
            ])

        # Batch picks the latest ECS AMI only when the compute environment is
        # updated, so ask for an update every week.
        scheduler.Schedule(self, 'UpdateAmiSchedule',
            description='Move the wheel tester Batch hosts to the latest ECS AMI',
            schedule=scheduler.ScheduleExpression.cron(minute='0', hour='12', week_day='SUN'),
            target=scheduler_targets.Universal(
                service='batch',
                action='updateComputeEnvironment',
                input=scheduler.ScheduleTargetInput.from_object({
                    'ComputeEnvironment': compute_environment.compute_environment_arn,
                    'ComputeResources': {'UpdateToLatestImageVersion': True},
                    'UpdatePolicy': {'TerminateJobsOnUpdate': False, 'JobExecutionTimeoutMinutes': 120},
                }),
                policy_statements=[iam.PolicyStatement(
                    actions=['batch:UpdateComputeEnvironment'],
                    resources=[compute_environment.compute_environment_arn])]))

        results_bucket = s3.Bucket(self, 'ResultsBucket',
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            lifecycle_rules=[s3.LifecycleRule(expiration=Duration.days(14))])

        if self.node.try_get_context('create_github_oidc_provider') in (None, True, 'true'):
            provider_arn = iam.OidcProviderNative(self, 'GitHubOidcProvider',
                url=f'https://{GITHUB_OIDC_HOST}',
                client_ids=['sts.amazonaws.com']).oidc_provider_arn
        else:
            provider_arn = self.format_arn(service='iam', region='', resource='oidc-provider',
                resource_name=GITHUB_OIDC_HOST)

        for owner in github_owners:
            self._add_repository(owner, provider_arn, queue, results_bucket)

        # The tests run code from PyPI with internet access, so mail what
        # GuardDuty finds (for example mining, scanning or stolen credentials).
        alerts = sns.Topic(self, 'GuardDutyFindings')
        alerts.add_subscription(sns_subscriptions.EmailSubscription(alert_email))
        events.Rule(self, 'GuardDutyFindingsRule',
            description='Email GuardDuty findings',
            event_pattern=events.EventPattern(source=['aws.guardduty'], detail_type=['GuardDuty Finding']),
            targets=[events_targets.SnsTopic(alerts, authorize_using_role=True)])

    def _add_repository(self, owner, provider_arn, queue, results_bucket):
        """Lets the batch environment of owner's repository run the tests for its own commits."""
        github_repo = f'{owner}/{REPOSITORY_NAME}'
        job_definition_name = f'{JOB_DEFINITION_PREFIX}{owner}'
        results_prefix = f'{owner}/'

        log_group = logs.LogGroup(self, f'JobLogs-{owner}', retention=logs.RetentionDays.ONE_MONTH)

        job_role = iam.Role(self, f'JobRole-{owner}', assumed_by=iam.ServicePrincipal('ecs-tasks.amazonaws.com'))
        job_role.add_to_policy(iam.PolicyStatement(
            actions=['s3:PutObject'],
            resources=[results_bucket.arn_for_objects(f'{results_prefix}*')]))

        # The job clones only this repository, so a role that may submit it can
        # run only that repository's commits (unless it overrides the command).
        batch.EcsJobDefinition(self, f'JobDefinition-{owner}',
            job_definition_name=job_definition_name,
            timeout=Duration.hours(2),
            container=batch.EcsEc2ContainerDefinition(self, f'JobContainer-{owner}',
                image=ecs.ContainerImage.from_registry('public.ecr.aws/amazonlinux/amazonlinux:2023'),
                command=['bash', '-c', JOB_BOOTSTRAP, 'bootstrap', 'Ref::commit'],
                # The tests run in sibling containers on the host's Docker, outside
                # this container's limits. Asking for every vCPU keeps one job per host.
                cpu=16,
                memory=Size.gibibytes(4),
                environment={
                    'REPO_URL': f'https://github.com/{github_repo}.git',
                    'RESULTS_BUCKET': results_bucket.bucket_name,
                    'RESULTS_PREFIX': results_prefix,
                },
                job_role=job_role,
                logging=ecs.LogDriver.aws_logs(stream_prefix='job', log_group=log_group),
                volumes=[
                    batch.HostVolume(name='docker-socket', host_path='/var/run/docker.sock',
                        container_path='/var/run/docker.sock'),
                    # Same path on the host and in the container, so that paths the
                    # job passes to docker resolve on the host.
                    batch.HostVolume(name='work', host_path='/var/lib/wheel-tester',
                        container_path='/var/lib/wheel-tester'),
                ]))

        # The repository's settings must limit this environment to master (see
        # the README).
        github_role = iam.Role(self, f'GitHubRole-{owner}',
            role_name=f'arm64-wheel-tester-github-{owner}',
            description=f'Assumed by the wheel tester workflow in the {GITHUB_ENVIRONMENT} environment of {github_repo}',
            assumed_by=iam.WebIdentityPrincipal(provider_arn, conditions={
                'StringEquals': {
                    f'{GITHUB_OIDC_HOST}:aud': 'sts.amazonaws.com',
                    f'{GITHUB_OIDC_HOST}:sub': f'repo:{github_repo}:environment:{GITHUB_ENVIRONMENT}',
                },
            }),
            max_session_duration=Duration.hours(4))
        github_role.add_to_policy(iam.PolicyStatement(
            actions=['batch:SubmitJob'],
            resources=[
                queue.job_queue_arn,
                self.format_arn(service='batch', resource='job-definition', resource_name=job_definition_name),
                self.format_arn(service='batch', resource='job-definition', resource_name=f'{job_definition_name}:*'),
            ]))
        # DescribeJobs has no resource-level permissions.
        github_role.add_to_policy(iam.PolicyStatement(actions=['batch:DescribeJobs'], resources=['*']))
        github_role.add_to_policy(iam.PolicyStatement(
            actions=['logs:GetLogEvents'],
            resources=[self.format_arn(service='logs', resource='log-group',
                resource_name=f'{log_group.log_group_name}:log-stream:*',
                arn_format=ArnFormat.COLON_RESOURCE_NAME)]))
        github_role.add_to_policy(iam.PolicyStatement(
            actions=['s3:ListBucket'],
            resources=[results_bucket.bucket_arn],
            conditions={'StringLike': {'s3:prefix': f'{results_prefix}*'}}))
        github_role.add_to_policy(iam.PolicyStatement(
            actions=['s3:GetObject'],
            resources=[results_bucket.arn_for_objects(f'{results_prefix}*')]))

        CfnOutput(self, f'GitHubRoleArn-{owner}', value=github_role.role_arn,
            description=f'Set as the AWS_ROLE_ARN variable of {github_repo}')
