#!/bin/bash

set -e

cd /io

# Check if we will have a mismatch between latest release and wheel, by doing a dry-run
# Its output stays in a file, since test-packages.py searches this script's output for wheel
# downloads and builds. If it fails, go on: older releases may install. Its last lines are
# printed at exit, after a line test-packages.py looks for.
pip3 install --dry-run --progress-bar off --report pip_latest.json $PIP_EXTRA_ARGS $PACKAGE_LIST &> dryrun_output.log ||
    trap 'echo "The dry run, with the latest releases, failed:"; tail -n 19 dryrun_output.log' EXIT

pip3 install --prefer-binary --progress-bar off --report pip_binary.json $PIP_EXTRA_ARGS $PACKAGE_LIST
python3 test-script.py
