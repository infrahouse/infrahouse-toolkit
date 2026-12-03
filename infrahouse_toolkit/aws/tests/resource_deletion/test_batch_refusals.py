"""
Deletions that AWS refuses in a successful response, as batch calls do: ECS's ``DeleteTaskDefinitions`` lists the
revision under ``failures``, EC2's ``DeleteVpcEndpoints`` the endpoint under ``Unsuccessful``.  The resource fails
with the refusal's own message, never shows as deleted, and is retried.
"""

from typing import List
from unittest.mock import MagicMock

from infrahouse_core.aws.exceptions import IHVPCEndpointDeletionRefused

from infrahouse_toolkit.aws.resource_deletion import DeletionState, ResourceDeleter
from infrahouse_toolkit.aws.resource_discovery import ECSTaskDefinition
from infrahouse_toolkit.aws.tests.resource_deletion.conftest import (
    ACCOUNT,
    REGION,
    FakeClock,
    ecs_error,
    resource,
    target,
)

TASK_DEFINITION_ARN = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/sqs-test-cw-agent-daemon:1"
VPC_ENDPOINT_ID = "vpce-0c2b65c4ab21fb36f"
VPC_ENDPOINT_ARN = f"arn:aws:ec2:{REGION}:{ACCOUNT}:vpc-endpoint/{VPC_ENDPOINT_ID}"


def _task_definition(ecs: MagicMock) -> ECSTaskDefinition:
    task_definition = ECSTaskDefinition(TASK_DEFINITION_ARN, region=REGION)
    task_definition._client_instance = ecs  # pylint: disable=protected-access
    return task_definition


def _deleter(session, clock: FakeClock, lines: List[str], max_wait: float = 0) -> ResourceDeleter:
    return ResourceDeleter(session, max_wait, lines.append, sleeper=clock.sleep, clock=clock)


def test_deregister_error_fails_the_resource_with_its_message(session, clock) -> None:
    """A deregister error fails the task definition with that error's message, not one about the revision's state."""
    ecs = MagicMock()
    ecs.describe_task_definition.return_value = {"taskDefinition": {"status": "ACTIVE"}}
    ecs.deregister_task_definition.side_effect = ecs_error(
        "AccessDeniedException", "not authorized to perform: ecs:DeregisterTaskDefinition", "DeregisterTaskDefinition"
    )
    targets = [target(TASK_DEFINITION_ARN, _task_definition(ecs))]
    lines: List[str] = []

    _deleter(session, clock, lines).delete(targets)

    assert targets[0].state is DeletionState.FAILED
    assert targets[0].last_error == "not authorized to perform: ecs:DeregisterTaskDefinition"
    assert "  FAILED: not authorized to perform: ecs:DeregisterTaskDefinition\n" in lines
    ecs.delete_task_definitions.assert_not_called()


def test_failure_entry_isnt_reported_as_deleted(session, clock) -> None:
    """A revision DeleteTaskDefinitions lists under failures fails, with the failure's reason."""
    ecs = MagicMock()
    ecs.describe_task_definition.return_value = {"taskDefinition": {"status": "INACTIVE"}}
    ecs.delete_task_definitions.return_value = {
        "taskDefinitions": [],
        "failures": [{"arn": TASK_DEFINITION_ARN, "reason": "Some reason"}],
    }
    targets = [target(TASK_DEFINITION_ARN, _task_definition(ecs))]
    lines: List[str] = []

    _deleter(session, clock, lines).delete(targets)

    assert targets[0].state is DeletionState.FAILED
    assert targets[0].permanent_reason is None
    assert f"  FAILED: ECS refused to delete task definition {TASK_DEFINITION_ARN}: Some reason.\n" in lines
    assert not [line for line in lines if "OK:" in line], lines


def test_task_definition_refusal_is_retried(session, clock) -> None:
    """The refusal isn't permanent: a later pass deletes the revision."""
    ecs = MagicMock()
    ecs.describe_task_definition.return_value = {"taskDefinition": {"status": "INACTIVE"}}
    ecs.delete_task_definitions.side_effect = [
        {"taskDefinitions": [], "failures": [{"arn": TASK_DEFINITION_ARN, "reason": "Some reason"}]},
        {"taskDefinitions": [{"status": "DELETE_IN_PROGRESS"}], "failures": []},
    ]
    targets = [target(TASK_DEFINITION_ARN, _task_definition(ecs))]

    _deleter(session, clock, [], max_wait=900).delete(targets)

    assert targets[0].state is DeletionState.DELETED
    assert ecs.delete_task_definitions.call_count == 2


def test_vpc_endpoint_refusal_is_retried(session, clock) -> None:
    """
    A VPC endpoint EC2 refuses to delete is retried, whatever the refusal's code: a Gateway Load Balancer endpoint
    is refused while routes to it exist, and the run deletes route tables after VPC endpoints.  (EC2 doesn't model
    its error codes; the one here is a placeholder.)
    """
    refused = IHVPCEndpointDeletionRefused(VPC_ENDPOINT_ID, "PlaceholderCode", "EC2's message")
    endpoint = resource(delete_effect=[refused, None])
    targets = [target(VPC_ENDPOINT_ARN, endpoint)]
    lines: List[str] = []

    _deleter(session, clock, lines, max_wait=900).delete(targets)

    assert targets[0].state is DeletionState.DELETED
    assert endpoint.delete.call_count == 2
    assert f"  FAILED: {refused.message}\n" in lines
