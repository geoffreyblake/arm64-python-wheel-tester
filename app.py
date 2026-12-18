#!/usr/bin/env python3

import os

import aws_cdk as cdk

from arm64_wheel_tester_stack.arm64_wheel_tester_stack import Arm64WheelTesterStack

app = cdk.App()

Arm64WheelTesterStack(app, "arm64-wheel-tester-batch", env=cdk.Environment(region=os.getenv('CDK_DEFAULT_REGION')))

app.synth()
