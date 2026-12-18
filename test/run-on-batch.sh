#!/bin/bash
# Runs the tests for a commit as an AWS Batch job, waits for it, and copies
# its results file into test/results/. Needs credentials for the role that the
# CDK stack creates for the workflow.
#
# usage: test/run-on-batch.sh COMMIT_SHA
#
# GITHUB_REPOSITORY_OWNER (set by GitHub Actions) picks the repository's job
# definition.

set -euo pipefail

cd "$( dirname "${BASH_SOURCE[0]}" )"
commit=$1
owner=${GITHUB_REPOSITORY_OWNER:?set GITHUB_REPOSITORY_OWNER to the owner of the repository}

# The queue and job definition names are set in the CDK stack.
job_id=$(aws batch submit-job \
    --job-name "wheel-tester-${commit:0:12}" \
    --job-queue arm64-wheel-tester \
    --job-definition "arm64-wheel-tester-$owner" \
    --parameters "commit=$commit" \
    --query jobId --output text)
echo "Submitted job $job_id"

status=
while [[ $status != SUCCEEDED && $status != FAILED ]]; do
    sleep 60
    previous=$status
    status=$(aws batch describe-jobs --jobs "$job_id" --query 'jobs[0].status' --output text)
    [[ $status == "$previous" ]] || echo "$(date -u +%H:%M:%S) $status"
done

job=$(aws batch describe-jobs --jobs "$job_id" --query 'jobs[0]' --output json)
log_group=$(jq -r '.container.logConfiguration.options["awslogs-group"]' <<< "$job")
log_stream=$(jq -r '.container.logStreamName // empty' <<< "$job")
if [[ -n $log_stream ]]; then
    echo "Last lines of the job's log ($log_group, $log_stream):"
    aws logs get-log-events --log-group-name "$log_group" --log-stream-name "$log_stream" \
        --limit 100 --query 'events[].message' --output json | jq -r '.[]'
fi

if [[ $status != SUCCEEDED ]]; then
    echo "Job $job_id failed: $(jq -r '.statusReason // "no reason given"' <<< "$job")" >&2
    exit 1
fi

bucket=$(jq -r '.container.environment[] | select(.name == "RESULTS_BUCKET") | .value' <<< "$job")
prefix=$(jq -r '.container.environment[] | select(.name == "RESULTS_PREFIX") | .value' <<< "$job")
aws s3 cp "s3://$bucket/$prefix$job_id/" results/ --recursive --no-progress
