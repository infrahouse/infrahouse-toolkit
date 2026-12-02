"""Fixtures for the resource deletion tests: a clock that only sleeps move, and a session of mocked clients."""

from typing import Dict, List
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from infrahouse_toolkit.aws.resource_deletion import DeletionTarget

ACCOUNT = "123456789012"
REGION = "us-east-1"
ASG_ARN = (
    f"arn:aws:autoscaling:{REGION}:{ACCOUNT}:autoScalingGroup:11111111-2222-3333-4444-555555555555:"
    "autoScalingGroupName/pmm-test"
)
INSTANCE_ARN = f"arn:aws:ec2:{REGION}:{ACCOUNT}:instance/i-0123456789abcdef0"
SG_ARN = f"arn:aws:ec2:{REGION}:{ACCOUNT}:security-group/sg-0abcdef1234567890"
DISTRIBUTION_ARN = f"arn:aws:cloudfront::{ACCOUNT}:distribution/E1A2B3C4D5E6F7"
ALARM_ARN = f"arn:aws:cloudwatch:{REGION}:{ACCOUNT}:alarm:pmm-test-cpu"
TOPIC_ARN = f"arn:aws:sns:{REGION}:{ACCOUNT}:pmm-test"


class FakeClock:
    """Monotonic time that moves only when :meth:`sleep` is called."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps: List[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        """Record the sleep and move the clock."""
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture(name="clock")
def _clock() -> FakeClock:
    return FakeClock()


@pytest.fixture(name="clients")
def _clients() -> Dict[str, MagicMock]:
    """The session's clients, by service.  No instance is left to terminate, and no group is being deleted."""
    ec2 = MagicMock()
    ec2.get_paginator.return_value.paginate.return_value = [{"Reservations": []}]
    autoscaling = MagicMock()
    autoscaling.describe_auto_scaling_groups.return_value = {"AutoScalingGroups": []}
    cloudfront = MagicMock()
    cloudfront.get_distribution.return_value = {"Distribution": {"Status": "Deployed"}}
    return {"ec2": ec2, "autoscaling": autoscaling, "cloudfront": cloudfront}


@pytest.fixture(name="session")
def _session(clients) -> MagicMock:
    session = MagicMock()
    session.client.side_effect = lambda service, **_: clients[service]
    return session


def resource(exists: bool = True, delete_effect=None) -> MagicMock:
    """
    A resource with ``exists`` and ``delete()``.

    :param exists: What ``exists`` reports.
    :param delete_effect: ``delete()``'s ``side_effect``: an exception, or a list of exceptions and ``None``.
    """
    mocked = MagicMock()
    mocked.exists = exists
    mocked.delete.side_effect = delete_effect
    return mocked


def target(arn: str, res) -> DeletionTarget:
    """A deletion target for *arn*, deleted with *res*."""
    return DeletionTarget(arn=arn, tags={"created_by": "infrahouse/terraform-aws-pmm-ecs"}, resource=res)


def client_error(code: str, message: str, operation: str = "Delete") -> ClientError:
    """A ``ClientError`` with *code* and *message*."""
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)
