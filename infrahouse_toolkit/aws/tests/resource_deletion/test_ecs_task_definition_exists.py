"""
What ``ih-aws resources delete`` does with an ECS task definition revision that can't be described.

ECS answers a revision that doesn't exist with the generic ``ClientException``, message ``Unable to describe task
definition.``: only that one counts as gone.  Any other describe error leaves the deleter unable to tell, so it
tries ``delete()``, which raises the error: the revision fails, with that error's message, and is retried.
"""

from typing import List
from unittest.mock import MagicMock

from infrahouse_toolkit.aws.resource_deletion import DeletionState, ResourceDeleter
from infrahouse_toolkit.aws.resource_discovery import ECSTaskDefinition
from infrahouse_toolkit.aws.tests.resource_deletion.conftest import (
    ACCOUNT,
    REGION,
    FakeClock,
    ecs_error,
    target,
)

TASK_DEFINITION_ARN = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/sqs-test-cw-agent-daemon:1"
NOT_FOUND = ecs_error("ClientException", "Unable to describe task definition.", "DescribeTaskDefinition")


def _task_definition(ecs: MagicMock) -> ECSTaskDefinition:
    task_definition = ECSTaskDefinition(TASK_DEFINITION_ARN, region=REGION)
    task_definition._client_instance = ecs  # pylint: disable=protected-access
    return task_definition


def _deleter(session, clock: FakeClock, lines: List[str], max_wait: float = 0) -> ResourceDeleter:
    return ResourceDeleter(session, max_wait, lines.append, sleeper=clock.sleep, clock=clock)


def test_describe_error_fails_the_revision(session, clock) -> None:
    """A describe error other than not-found fails the revision with its message: it isn't counted as gone."""
    ecs = MagicMock()
    ecs.describe_task_definition.side_effect = ecs_error(
        "AccessDeniedException", "not authorized to perform: ecs:DescribeTaskDefinition", "DescribeTaskDefinition"
    )
    targets = [target(TASK_DEFINITION_ARN, _task_definition(ecs))]
    lines: List[str] = []

    _deleter(session, clock, lines).delete(targets)

    assert targets[0].state is DeletionState.FAILED
    assert targets[0].permanent_reason is None
    assert targets[0].last_error == "not authorized to perform: ecs:DescribeTaskDefinition"
    assert "  Already gone.\n" not in lines
    ecs.deregister_task_definition.assert_not_called()
    ecs.delete_task_definitions.assert_not_called()


def test_describe_error_is_retried(session, clock) -> None:
    """A describe error that goes away (a server error) is retried, and a later pass deletes the revision."""
    server_error = ecs_error("ServerException", "ECS's message", "DescribeTaskDefinition")
    active = {"taskDefinition": {"taskDefinitionArn": TASK_DEFINITION_ARN, "status": "ACTIVE"}}
    ecs = MagicMock()
    # Pass 1: exists can't tell, delete() fails on its own describe.  Pass 2: both describe the revision.
    ecs.describe_task_definition.side_effect = [server_error, server_error, active, active]
    ecs.delete_task_definitions.return_value = {"taskDefinitions": [{"status": "DELETE_IN_PROGRESS"}], "failures": []}
    targets = [target(TASK_DEFINITION_ARN, _task_definition(ecs))]
    lines: List[str] = []

    _deleter(session, clock, lines, max_wait=900).delete(targets)

    assert targets[0].state is DeletionState.DELETED
    assert "  FAILED: ECS's message\n" in lines
    ecs.delete_task_definitions.assert_called_once_with(taskDefinitions=[TASK_DEFINITION_ARN])


def test_not_found_is_already_gone(session, clock) -> None:
    """A revision that doesn't exist is already gone: nothing is deleted."""
    ecs = MagicMock()
    ecs.describe_task_definition.side_effect = NOT_FOUND
    targets = [target(TASK_DEFINITION_ARN, _task_definition(ecs))]
    lines: List[str] = []

    _deleter(session, clock, lines).delete(targets)

    assert targets[0].state is DeletionState.GONE
    assert "  Already gone.\n" in lines
    ecs.deregister_task_definition.assert_not_called()
    ecs.delete_task_definitions.assert_not_called()
