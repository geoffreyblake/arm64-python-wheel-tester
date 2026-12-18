#!/bin/bash
# Runs the tests in the AWS Batch job and uploads the results file to S3.
# The job definition in the CDK stack checks out the commit and starts this.

set -euo pipefail

cd "$( dirname "${BASH_SOURCE[0]}" )/.."

dnf install -y -q awscli-2 docker shadow-utils util-linux

# setup-containers.sh builds the testhost image for the user who runs it, and
# that user cannot be root, so run the tests as a user who can use the host's
# Docker socket, as on the self-hosted runner.
docker_gid=$(stat -c '%g' /var/run/docker.sock)
getent group "$docker_gid" > /dev/null || groupadd -g "$docker_gid" docker-host
useradd -m -G "$docker_gid" tester
chown -R tester: .

su tester -c 'test/setup-containers.sh'
su tester -c 'docker run --rm \
    -u $(id -u) \
    -v /var/run/docker.sock:/var/run/docker.sock \
    -v $(pwd)/test:/io \
    --env WORK_PATH=$(realpath test) \
    wheel-tester/testhost python3 /io/test-packages.py --skip-webpage'

aws s3 cp test/results/ "s3://$RESULTS_BUCKET/$RESULTS_PREFIX$AWS_BATCH_JOB_ID/" \
    --recursive --exclude '*' --include 'results-*.json.gz' --no-progress
