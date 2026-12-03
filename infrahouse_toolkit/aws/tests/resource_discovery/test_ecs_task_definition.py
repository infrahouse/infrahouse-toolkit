"""
Tests for :class:`infrahouse_toolkit.aws.resource_discovery.ECSTaskDefinition`.

The error codes come from botocore's ``ecs`` model.  ECS doesn't model ``DeleteTaskDefinitions``' failure reasons,
so ``delete()`` never matches one: it reads the revision's status, an enum of the model, instead.  Nor does it model
a not-found error for ``DescribeTaskDefinition``: for a revision that doesn't exist it returns the generic
``ClientException`` with the message ``Unable to describe task definition.`` (checked live), the one error ``exists``
reads as gone.
"""

from unittest.mock import MagicMock, call

import botocore.session
import pytest
from botocore.exceptions import ClientError
from infrahouse_core.aws.exceptions import IHAWSException as IHCoreAWSException

from infrahouse_toolkit.aws.exceptions import IHECSTaskDefinitionDeletionRefused
from infrahouse_toolkit.aws.resource_discovery import (
    ECS_TASK_DEFINITION_ACTIVE,
    ECS_TASK_DEFINITION_DELETE_IN_PROGRESS,
    ECS_TASK_DEFINITION_NOT_FOUND_CODE,
    ECS_TASK_DEFINITION_NOT_FOUND_MESSAGE,
    ECSTaskDefinition,
)
from infrahouse_toolkit.aws.tests.resource_deletion.conftest import ecs_error

ARN = "arn:aws:ecs:us-east-1:123456789012:task-definition/sqs-test-cw-agent-daemon:1"
NOT_FOUND_MESSAGE = "Unable to describe task definition."


def _described(*statuses: str) -> list:
    """``DescribeTaskDefinition`` responses for the revision, one per status."""
    return [{"taskDefinition": {"taskDefinitionArn": ARN, "status": status}} for status in statuses]


def _deleted(*failures: dict) -> dict:
    """A ``DeleteTaskDefinitions`` response: the revision deleted, or listed under *failures*."""
    if failures:
        return {"taskDefinitions": [], "failures": list(failures)}
    return {"taskDefinitions": [{"taskDefinitionArn": ARN, "status": "DELETE_IN_PROGRESS"}], "failures": []}


@pytest.fixture(name="ecs")
def _ecs() -> MagicMock:
    """A mocked ECS client: the revision is ``ACTIVE``, and ``DeleteTaskDefinitions`` deletes it."""
    client = MagicMock()
    client.describe_task_definition.side_effect = _described("ACTIVE")
    client.delete_task_definitions.return_value = _deleted()
    return client


@pytest.fixture(name="task_definition")
def _task_definition(ecs: MagicMock) -> ECSTaskDefinition:
    task_definition = ECSTaskDefinition(ARN, region="us-east-1")
    task_definition._client_instance = ecs  # pylint: disable=protected-access
    return task_definition


def test_statuses_are_the_models() -> None:
    """The statuses delete() acts on are values of botocore's TaskDefinitionStatus enum."""
    model = botocore.session.get_session().get_service_model("ecs").shape_for("TaskDefinitionStatus")

    assert {ECS_TASK_DEFINITION_ACTIVE, ECS_TASK_DEFINITION_DELETE_IN_PROGRESS} <= set(model.enum)


@pytest.mark.parametrize("status, expected", [("ACTIVE", True), ("INACTIVE", True), ("DELETE_IN_PROGRESS", False)])
def test_exists_by_status(task_definition: ECSTaskDefinition, ecs: MagicMock, status: str, expected: bool) -> None:
    """An ACTIVE or INACTIVE revision exists; one being deleted doesn't."""
    ecs.describe_task_definition.side_effect = _described(status)

    assert task_definition.exists is expected


def test_not_found_code_is_the_models() -> None:
    """The not-found error's code is the one botocore's ecs model gives ClientException, and its message ECS's."""
    error = ecs_error("ClientException", NOT_FOUND_MESSAGE, "DescribeTaskDefinition")

    assert error.response["Error"]["Code"] == ECS_TASK_DEFINITION_NOT_FOUND_CODE
    assert ECS_TASK_DEFINITION_NOT_FOUND_MESSAGE == NOT_FOUND_MESSAGE


def test_exists_is_false_when_not_found(task_definition: ECSTaskDefinition, ecs: MagicMock) -> None:
    """A revision ECS can't describe because it doesn't exist is gone."""
    ecs.describe_task_definition.side_effect = ecs_error("ClientException", NOT_FOUND_MESSAGE, "DescribeTaskDefinition")

    assert task_definition.exists is False


@pytest.mark.parametrize(
    "shape, message",
    [
        ("AccessDeniedException", "User is not authorized to perform: ecs:DescribeTaskDefinition"),
        ("ClientException", "ECS's message"),
        ("InvalidParameterException", NOT_FOUND_MESSAGE),
        ("ServerException", NOT_FOUND_MESSAGE),
        ("ServerException", "ECS's message"),
    ],
)
def test_exists_raises_any_other_error(task_definition: ECSTaskDefinition, ecs: MagicMock, shape: str, message: str):
    """
    Any other describe error is raised as it is, never read as gone: the four errors the model gives
    DescribeTaskDefinition, a ClientException with another message, and another code with the not-found message.
    """
    error = ecs_error(shape, message, "DescribeTaskDefinition")
    ecs.describe_task_definition.side_effect = error

    with pytest.raises(ClientError) as exc_info:
        _ = task_definition.exists

    assert exc_info.value is error


def test_delete_active_deregisters_first(task_definition: ECSTaskDefinition, ecs: MagicMock) -> None:
    """An ACTIVE revision is deregistered, then deleted."""
    task_definition.delete()

    ecs.deregister_task_definition.assert_called_once_with(taskDefinition=ARN)
    ecs.delete_task_definitions.assert_called_once_with(taskDefinitions=[ARN])


def test_delete_inactive_skips_deregister(task_definition: ECSTaskDefinition, ecs: MagicMock) -> None:
    """An INACTIVE revision is deleted without deregistering it again."""
    ecs.describe_task_definition.side_effect = _described("INACTIVE")

    task_definition.delete()

    ecs.deregister_task_definition.assert_not_called()
    ecs.delete_task_definitions.assert_called_once_with(taskDefinitions=[ARN])


def test_delete_in_progress_is_a_no_op(task_definition: ECSTaskDefinition, ecs: MagicMock) -> None:
    """A revision already being deleted counts as deleted: nothing is called after the describe."""
    ecs.describe_task_definition.side_effect = _described("DELETE_IN_PROGRESS")

    task_definition.delete()

    ecs.deregister_task_definition.assert_not_called()
    ecs.delete_task_definitions.assert_not_called()


@pytest.mark.parametrize(
    "shape, message",
    [
        (
            "AccessDeniedException",
            "User is not authorized to perform: ecs:DeregisterTaskDefinition on resource: " + ARN,
        ),
        ("ClientException", "ECS's message"),
        ("InvalidParameterException", "ECS's message"),
        ("ServerException", "ECS's message"),
    ],
)
def test_deregister_error_is_raised(task_definition: ECSTaskDefinition, ecs: MagicMock, shape: str, message: str):
    """
    Every deregister error is raised as it is, and the revision isn't deleted: the four errors the model gives
    DeregisterTaskDefinition.  The messages are placeholders; only the code is ECS's.
    """
    error = ecs_error(shape, message, "DeregisterTaskDefinition")
    ecs.deregister_task_definition.side_effect = error

    with pytest.raises(ClientError) as exc_info:
        task_definition.delete()

    assert exc_info.value is error
    ecs.delete_task_definitions.assert_not_called()


def test_describe_error_is_raised(task_definition: ECSTaskDefinition, ecs: MagicMock) -> None:
    """When the revision can't be described, delete() raises that error and calls nothing else."""
    error = ecs_error("AccessDeniedException", "not authorized", "DescribeTaskDefinition")
    ecs.describe_task_definition.side_effect = error

    with pytest.raises(ClientError) as exc_info:
        task_definition.delete()

    assert exc_info.value is error
    ecs.deregister_task_definition.assert_not_called()
    ecs.delete_task_definitions.assert_not_called()


def test_delete_error_is_raised(task_definition: ECSTaskDefinition, ecs: MagicMock) -> None:
    """An error of DeleteTaskDefinitions itself is raised as it is."""
    error = ecs_error("AccessDeniedException", "not authorized", "DeleteTaskDefinitions")
    ecs.delete_task_definitions.side_effect = error

    with pytest.raises(ClientError) as exc_info:
        task_definition.delete()

    assert exc_info.value is error


def test_failure_entry_raises_with_its_reason(task_definition: ECSTaskDefinition, ecs: MagicMock) -> None:
    """
    A revision listed under failures, and still INACTIVE afterwards, raises the refusal with the failure's reason
    and detail.
    """
    ecs.describe_task_definition.side_effect = _described("ACTIVE", "INACTIVE")
    ecs.delete_task_definitions.return_value = _deleted({"arn": ARN, "reason": "Some reason", "detail": "Some detail"})

    with pytest.raises(IHECSTaskDefinitionDeletionRefused) as exc_info:
        task_definition.delete()

    error = exc_info.value
    assert str(error) == f"ECS refused to delete task definition {ARN}: Some reason (Some detail)."
    assert (error.task_definition_arn, error.reason, error.detail) == (ARN, "Some reason", "Some detail")
    assert isinstance(error, IHCoreAWSException)
    assert ecs.describe_task_definition.call_args_list == [call(taskDefinition=ARN)] * 2


def test_failure_entry_without_detail(task_definition: ECSTaskDefinition, ecs: MagicMock) -> None:
    """A failure without a detail, or without a reason, still names the revision."""
    ecs.describe_task_definition.side_effect = _described("INACTIVE", "INACTIVE")
    ecs.delete_task_definitions.return_value = _deleted({"arn": ARN})

    with pytest.raises(IHECSTaskDefinitionDeletionRefused) as exc_info:
        task_definition.delete()

    assert str(exc_info.value) == f"ECS refused to delete task definition {ARN}: no reason given."


def test_failure_entry_for_a_revision_being_deleted(task_definition: ECSTaskDefinition, ecs: MagicMock) -> None:
    """A revision listed under failures that is DELETE_IN_PROGRESS afterwards counts as deleted."""
    ecs.describe_task_definition.side_effect = _described("INACTIVE", "DELETE_IN_PROGRESS")
    ecs.delete_task_definitions.return_value = _deleted({"arn": ARN, "reason": "Some reason"})

    task_definition.delete()

    assert ecs.describe_task_definition.call_count == 2


def test_failure_entry_when_the_revision_cant_be_described(task_definition: ECSTaskDefinition, ecs: MagicMock):
    """
    When the revision can't be described after a failure entry, the refusal is raised, chained to the describe
    error: the failure isn't taken as a deletion.
    """
    describe_error = ecs_error("ClientException", "ECS's message", "DescribeTaskDefinition")
    ecs.describe_task_definition.side_effect = _described("INACTIVE") + [describe_error]
    ecs.delete_task_definitions.return_value = _deleted({"arn": ARN, "reason": "Some reason"})

    with pytest.raises(IHECSTaskDefinitionDeletionRefused) as exc_info:
        task_definition.delete()

    assert exc_info.value.__cause__ is describe_error
