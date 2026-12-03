"""
A throttled call is retried by the AWS client, not by the deleter's passes.

These tests run botocore's real retry handling: the clients come from a session configured with
:class:`~infrahouse_toolkit.aws.client_config.AWSClientConfig`, and AWS's HTTP answers are given in the
``before-send`` event, where botocore would otherwise send the request.  The retry delays are skipped.
"""

import json
from typing import Dict, List
from unittest import mock

import boto3
import pytest
from botocore.awsrequest import AWSResponse
from botocore.retries.bucket import TokenBucket

from infrahouse_toolkit.aws.client_config import AWSClientConfig
from infrahouse_toolkit.aws.resource_deletion import DeletionState, ResourceDeleter
from infrahouse_toolkit.aws.resource_discovery import ECSTaskDefinition
from infrahouse_toolkit.aws.tests.resource_deletion.conftest import (
    ACCOUNT,
    REGION,
    target,
)

TASK_DEFINITION_ARN = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/sqs-test-cw-agent-daemon:1"


class _Body:
    """The raw body of an HTTP response, as botocore reads it."""

    def __init__(self, content: bytes):
        self._content = content

    def stream(self, **_):
        """Yield the body in one chunk."""
        yield self._content


class ThrottlingECS:
    """
    ECS's HTTP answers: each operation in *throttled* is throttled that many times, then succeeds.  Every request
    is counted, by operation.

    :param throttled: Times to throttle each operation, by operation name.
    """

    RESPONSES = {
        "DescribeTaskDefinition": {"taskDefinition": {"taskDefinitionArn": TASK_DEFINITION_ARN, "status": "ACTIVE"}},
        "DeregisterTaskDefinition": {
            "taskDefinition": {"taskDefinitionArn": TASK_DEFINITION_ARN, "status": "INACTIVE"}
        },
        "DeleteTaskDefinitions": {
            "taskDefinitions": [{"taskDefinitionArn": TASK_DEFINITION_ARN, "status": "DELETE_IN_PROGRESS"}],
            "failures": [],
        },
    }

    def __init__(self, throttled: Dict[str, int]):
        self._throttled = throttled
        self.requests: Dict[str, int] = {}

    def answer(self, request, event_name: str, **_) -> AWSResponse:
        """The ``before-send`` handler: the response to *request*."""
        operation = event_name.rsplit(".", 1)[-1]
        self.requests[operation] = self.requests.get(operation, 0) + 1
        if self.requests[operation] <= self._throttled.get(operation, 0):
            body = {"__type": "ThrottlingException", "message": "Rate exceeded"}
            return AWSResponse(request.url, 400, {"x-amzn-RequestId": "throttled"}, _Body(json.dumps(body).encode()))
        return AWSResponse(request.url, 200, {}, _Body(json.dumps(self.RESPONSES[operation]).encode()))


@pytest.fixture(autouse=True)
def _no_retry_delays():
    """Skip the retry backoff and the adaptive rate limiter's waits; the retries themselves are botocore's."""
    with mock.patch("botocore.endpoint.time"), mock.patch.object(TokenBucket, "acquire", return_value=True):
        yield


def _deleter_run(ecs: ThrottlingECS, clock) -> List[str]:
    """Delete the task definition with a configured session whose ECS answers come from *ecs*; return the output."""
    session = AWSClientConfig.apply(
        boto3.Session(aws_access_key_id="testing", aws_secret_access_key="testing", region_name=REGION)
    )
    session.events.register("before-send.ecs", ecs.answer)
    output: List[str] = []
    task_definition = target(
        TASK_DEFINITION_ARN, ECSTaskDefinition(TASK_DEFINITION_ARN, region=REGION, session=session)
    )

    ResourceDeleter(session, max_wait=0, echo=output.append, sleeper=clock.sleep, clock=clock).delete([task_definition])

    return output + [f"state: {task_definition.state.value}"]


def test_throttled_calls_retried_by_the_client_do_not_fail(clock) -> None:
    """Throttled calls that succeed on a client retry don't show as FAILED, and no second pass runs."""
    ecs = ThrottlingECS({"DeregisterTaskDefinition": 2, "DeleteTaskDefinitions": 3})

    output = _deleter_run(ecs, clock)

    assert not [line for line in output if "FAILED" in line], output
    assert "  OK: ECSTaskDefinition deleted.\n" in output
    assert f"state: {DeletionState.DELETED.value}" in output
    assert not [line for line in output if line.startswith("Pass ")], output
    # One describe for exists, one in delete(), which deregisters only an ACTIVE revision.
    assert ecs.requests == {"DescribeTaskDefinition": 2, "DeregisterTaskDefinition": 3, "DeleteTaskDefinitions": 4}
    assert not clock.sleeps


def test_throttled_beyond_the_attempts_fails_the_resource(clock) -> None:
    """A call still throttled after the configured attempts fails the resource, with AWS's message."""
    ecs = ThrottlingECS({"DeleteTaskDefinitions": 100})

    output = _deleter_run(ecs, clock)

    assert "  FAILED: Rate exceeded\n" in output
    assert f"state: {DeletionState.FAILED.value}" in output
    assert ecs.requests["DeleteTaskDefinitions"] == 10
