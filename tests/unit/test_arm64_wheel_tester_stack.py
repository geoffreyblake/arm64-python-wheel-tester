import json
import re
import subprocess
from pathlib import Path

import aws_cdk as cdk
from aws_cdk.assertions import Match, Template

from arm64_wheel_tester_stack.arm64_wheel_tester_stack import (
    GITHUB_ENVIRONMENT, JOB_BOOTSTRAP, Arm64WheelTesterStack)

ROOT = Path(__file__).parents[2]
WORKFLOW = ROOT / '.github' / 'workflows' / 'wheel-test.yaml'
OWNERS = ['geoffreyblake', 'AWSjswinney']


def synth(context=None):
    app = cdk.App(context={'github_owners': OWNERS, **(context or {})})
    stack = Arm64WheelTesterStack(app, 'test', env=cdk.Environment(region='us-east-1'))
    return Template.from_stack(stack)


def only(template, resource_type):
    resources = template.find_resources(resource_type)
    assert len(resources) == 1, resources
    return next(iter(resources.values()))['Properties']


def join(*parts):
    return {'Fn::Join': ['', list(parts)]}


def resources_of(template, resource_type, prefix):
    found = {k: v['Properties'] for k, v in template.find_resources(resource_type).items() if k.startswith(prefix)}
    assert len(found) == 1, found
    return next(iter(found.items()))


def policy_of(template, role_prefix):
    policies = [p['Properties'] for p in template.find_resources('AWS::IAM::Policy').values()
                if p['Properties']['Roles'][0]['Ref'].startswith(role_prefix)]
    assert len(policies) == 1, policies
    return policies[0]['PolicyDocument']['Statement']


def bucket_arn(template):
    return {'Fn::GetAtt': [next(iter(template.find_resources('AWS::S3::Bucket'))), 'Arn']}


def test_github_role_trusts_only_the_environment_of_the_repository():
    template = synth()
    provider = template.find_resources('AWS::IAM::OIDCProvider')
    assert [p['Properties'] for p in provider.values()] == [{
        'Url': 'https://token.actions.githubusercontent.com',
        'ClientIdList': ['sts.amazonaws.com'],
    }]
    roles = [r for r in template.find_resources('AWS::IAM::Role').values()
             if 'Federated' in r['Properties']['AssumeRolePolicyDocument']['Statement'][0]['Principal']]
    assert sorted(r['Properties']['RoleName'] for r in roles) == sorted(
        f'arm64-wheel-tester-github-{owner}' for owner in OWNERS)
    for owner in OWNERS:
        _, role = resources_of(template, 'AWS::IAM::Role', f'GitHubRole{owner}')
        assert role['AssumeRolePolicyDocument']['Statement'] == [{
            'Action': 'sts:AssumeRoleWithWebIdentity',
            'Effect': 'Allow',
            'Principal': {'Federated': {'Ref': next(iter(provider))}},
            'Condition': {
                'StringEquals': {
                    'token.actions.githubusercontent.com:aud': 'sts.amazonaws.com',
                    'token.actions.githubusercontent.com:sub':
                        f'repo:{owner}/arm64-python-wheel-tester:environment:batch',
                },
            },
        }]
    # A job that asks for an OIDC token (id-token: write) must be in the environment, or it
    # cannot assume the role.
    jobs = re.split(r'^  ([\w-]+):\n', WORKFLOW.read_text().split('\njobs:\n', 1)[1], flags=re.M)
    with_token = [(name, body) for name, body in zip(jobs[1::2], jobs[2::2])
                  if re.search(r'^      id-token: write$', body, re.M)]
    assert with_token
    for name, body in with_token:
        assert re.search(rf'^    environment: {GITHUB_ENVIRONMENT}$', body, re.M), name


def test_existing_oidc_provider_is_used_when_asked():
    template = synth({'create_github_oidc_provider': 'false'})
    template.resource_count_is('AWS::IAM::OIDCProvider', 0)
    template.has_resource_properties('AWS::IAM::Role', {
        'AssumeRolePolicyDocument': {
            'Statement': [Match.object_like({
                'Principal': {'Federated': join(
                    'arn:', {'Ref': 'AWS::Partition'}, ':iam::', {'Ref': 'AWS::AccountId'},
                    ':oidc-provider/token.actions.githubusercontent.com')},
            })],
        },
    })


def test_hosts_accept_no_inbound_traffic():
    template = synth()
    template.resource_count_is('AWS::EC2::SecurityGroupIngress', 0)
    for group in template.find_resources('AWS::EC2::SecurityGroup').values():
        assert 'SecurityGroupIngress' not in group['Properties']


def test_launch_template_leaves_the_ami_to_batch():
    data = only(synth(), 'AWS::EC2::LaunchTemplate')['LaunchTemplateData']
    assert 'ImageId' not in data
    assert data['MetadataOptions'] == {'HttpTokens': 'required', 'HttpPutResponseHopLimit': 1}


def test_root_volume_keeps_up_with_the_tests():
    data = only(synth(), 'AWS::EC2::LaunchTemplate')['LaunchTemplateData']
    assert data['BlockDeviceMappings'] == [{'DeviceName': '/dev/xvda', 'Ebs': {
        'VolumeSize': 200, 'VolumeType': 'gp3', 'Iops': 16000, 'Throughput': 1000, 'Encrypted': True}}]


def test_compute_environment_can_move_to_new_amis():
    properties = only(synth(), 'AWS::Batch::ComputeEnvironment')
    # Infrastructure updates need the service-linked role.
    assert 'ServiceRole' not in properties
    resources = properties['ComputeResources']
    assert resources['AllocationStrategy'] == 'BEST_FIT_PROGRESSIVE_ORDERED'
    assert resources['Ec2Configuration'] == [{'ImageType': 'ECS_AL2023'}]
    # The order is the preference: newest Graviton first, m7g as the fallback.
    assert resources['InstanceTypes'] == ['m9g.4xlarge', 'm8g.4xlarge', 'm7g.4xlarge']
    assert resources['UpdateToLatestImageVersion'] is True
    assert (resources['MinvCpus'], resources['MaxvCpus']) == (0, 16)
    assert properties['UpdatePolicy'].get('TerminateJobsOnUpdate', False) is False
    assert properties['UpdatePolicy']['JobExecutionTimeoutMinutes'] == 120


def test_hosts_launch_the_latest_template_version():
    template = synth()
    launch_template = next(iter(template.find_resources('AWS::EC2::LaunchTemplate')))
    resources = only(template, 'AWS::Batch::ComputeEnvironment')['ComputeResources']
    # Without a version Batch uses $Default, which stack updates leave on the first version.
    assert resources['LaunchTemplate'] == {'LaunchTemplateId': {'Ref': launch_template},
        'Version': {'Fn::GetAtt': [launch_template, 'LatestVersionNumber']}}


def test_schedule_updates_the_compute_environment_weekly():
    template = synth()
    compute_environment = next(iter(template.find_resources('AWS::Batch::ComputeEnvironment')))
    compute_environment_arn = {'Fn::GetAtt': [compute_environment, 'ComputeEnvironmentArn']}
    schedule = only(template, 'AWS::Scheduler::Schedule')
    assert schedule['ScheduleExpression'] == 'cron(0 12 ? * SUN *)'
    assert schedule['Target']['Arn'] == join(
        'arn:', {'Ref': 'AWS::Partition'}, ':scheduler:::aws-sdk:batch:updateComputeEnvironment')
    parts = schedule['Target']['Input']['Fn::Join'][1]
    assert parts[1] == compute_environment_arn
    assert json.loads(parts[0] + 'x' + parts[2]) == {
        'ComputeEnvironment': 'x',
        'ComputeResources': {'UpdateToLatestImageVersion': True},
        'UpdatePolicy': {'TerminateJobsOnUpdate': False, 'JobExecutionTimeoutMinutes': 120},
    }
    template.has_resource_properties('AWS::IAM::Policy', {
        'PolicyDocument': {'Statement': [{
            'Action': 'batch:UpdateComputeEnvironment',
            'Effect': 'Allow',
            'Resource': compute_environment_arn,
        }]},
        'Roles': [{'Ref': schedule['Target']['RoleArn']['Fn::GetAtt'][0]}],
    })


def test_each_repository_has_a_job_for_its_own_commits():
    template = synth()
    assert only(template, 'AWS::Batch::JobQueue')['JobQueueName'] == 'arm64-wheel-tester'
    template.resource_count_is('AWS::Batch::JobDefinition', len(OWNERS))
    for owner in OWNERS:
        _, job_definition = resources_of(template, 'AWS::Batch::JobDefinition', f'JobDefinition{owner}')
        # test/run-on-batch.sh submits arm64-wheel-tester-$GITHUB_REPOSITORY_OWNER.
        assert job_definition['JobDefinitionName'] == f'arm64-wheel-tester-{owner}'
        container = job_definition['ContainerProperties']
        command = container['Command']
        assert command[:2] == ['bash', '-c']
        assert 'Ref::' not in command[2]
        assert command[3:] == ['bootstrap', 'Ref::commit']
        assert {'Type': 'VCPU', 'Value': '16'} in container['ResourceRequirements']
        environment = {e['Name']: e['Value'] for e in container['Environment']}
        assert environment['REPO_URL'] == f'https://github.com/{owner}/arm64-python-wheel-tester.git'
        assert environment['RESULTS_PREFIX'] == f'{owner}/'
        assert set(environment) == {'REPO_URL', 'RESULTS_BUCKET', 'RESULTS_PREFIX'}
        role = container['JobRoleArn']['Fn::GetAtt'][0]
        assert role.startswith(f'JobRole{owner}')
        logs = container['LogConfiguration']['Options']['awslogs-group']['Ref']
        assert logs.startswith(f'JobLogs{owner}')
    script = (ROOT / 'test' / 'run-on-batch.sh').read_text()
    assert '--job-definition "arm64-wheel-tester-$owner"' in script
    assert 'owner=${GITHUB_REPOSITORY_OWNER:?' in script


def test_owners_come_from_cdk_json_and_are_checked():
    assert json.loads((ROOT / 'cdk.json').read_text())['context']['github_owners'] == OWNERS
    template = synth({'github_owners': 'one,two-2'})
    template.resource_count_is('AWS::Batch::JobDefinition', 2)
    for owners in [[], 'a b', ['-a'], ['a'] * 2, ['x' * 40]]:
        try:
            synth({'github_owners': owners})
        except ValueError:
            continue
        raise AssertionError(owners)


def test_bootstrap_rejects_anything_but_a_commit_sha():
    for commit in ['master', '--upload-pack=x', '0' * 39, '0' * 40 + '\nx']:
        proc = subprocess.run(['bash', '-c', JOB_BOOTSTRAP, 'bootstrap', commit], capture_output=True)
        assert proc.returncode == 2, (commit, proc)


def test_roles_have_only_the_permissions_they_need():
    template = synth()
    bucket = bucket_arn(template)
    queue = next(iter(template.find_resources('AWS::Batch::JobQueue')))
    for owner in OWNERS:
        objects = join(bucket, f'/{owner}/*')
        assert policy_of(template, f'JobRole{owner}') == [
            {'Action': 's3:PutObject', 'Effect': 'Allow', 'Resource': objects}]
        statements = policy_of(template, f'GitHubRole{owner}')
        github = {s['Action']: s['Resource'] for s in statements}
        assert set(github) == {
            'batch:SubmitJob', 'batch:DescribeJobs', 'logs:GetLogEvents', 's3:ListBucket', 's3:GetObject'}
        # Only the queue and this repository's job definition, not the other repositories'.
        assert github['batch:SubmitJob'][0] == {'Fn::GetAtt': [queue, 'JobQueueArn']}
        assert [json.dumps(r) for r in github['batch:SubmitJob'][1:]] == [
            json.dumps(r) for r in github['batch:SubmitJob'][1:] if f'job-definition/arm64-wheel-tester-{owner}' in json.dumps(r)]
        assert len(github['batch:SubmitJob']) == 3
        assert github['batch:DescribeJobs'] == '*'
        logs = next(s for s in statements if s['Action'] == 'logs:GetLogEvents')
        assert f'JobLogs{owner}' in json.dumps(logs['Resource'])
        listing = next(s for s in statements if s['Action'] == 's3:ListBucket')
        assert listing['Resource'] == bucket
        assert listing['Condition'] == {'StringLike': {'s3:prefix': f'{owner}/*'}}
        assert github['s3:GetObject'] == objects


def test_results_bucket_is_private_and_short_lived():
    bucket = only(synth(), 'AWS::S3::Bucket')
    assert bucket['PublicAccessBlockConfiguration'] == {
        'BlockPublicAcls': True, 'BlockPublicPolicy': True,
        'IgnorePublicAcls': True, 'RestrictPublicBuckets': True}
    assert bucket['LifecycleConfiguration']['Rules'] == [{'ExpirationInDays': 14, 'Status': 'Enabled'}]


def test_guardduty_findings_are_mailed():
    template = synth()
    topic = {'Ref': next(iter(template.find_resources('AWS::SNS::Topic')))}
    rule = only(template, 'AWS::Events::Rule')
    assert rule['State'] == 'ENABLED'
    assert rule['EventPattern'] == {'source': ['aws.guardduty'], 'detail-type': ['GuardDuty Finding']}
    [target] = rule['Targets']
    assert target['Arn'] == topic
    assert only(template, 'AWS::SNS::Subscription') == {
        'Protocol': 'email', 'Endpoint': {'Ref': 'AlertEmail'}, 'TopicArn': topic}
    # The rule publishes with its own role. A topic policy for EventBridge would let rules in
    # other accounts publish too.
    assert policy_of(template, target['RoleArn']['Fn::GetAtt'][0]) == [
        {'Action': 'sns:Publish', 'Effect': 'Allow', 'Resource': topic}]
    template.resource_count_is('AWS::SNS::TopicPolicy', 0)


def test_synth_needs_no_lambda_or_lookups():
    template = synth()
    template.resource_count_is('AWS::Lambda::Function', 0)
    assert not [r for r in template.to_json()['Resources'].values() if r['Type'].startswith('Custom::')]
