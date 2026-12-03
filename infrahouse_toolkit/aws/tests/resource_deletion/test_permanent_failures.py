"""
Tests for the failures :class:`~infrahouse_toolkit.aws.resource_deletion.ResourceDeleter` doesn't retry: those that
neither time nor the run's own deletions can fix (:class:`~infrahouse_toolkit.aws.resource_deletion.FailureTriage`).
"""

from typing import List, Optional, Sequence
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import EndpointConnectionError
from infrahouse_core.aws.exceptions import (
    IHCognitoUserPoolDeletionProtected,
    IHSecurityGroupInUse,
)
from infrahouse_core.aws.security_group import NetworkInterface

from infrahouse_toolkit.aws.exceptions import (
    IHDeletionProtected,
    IHSecretOwnerRoleDenied,
    IHSecretOwnerRoleError,
)
from infrahouse_toolkit.aws.resource_deletion import (
    PERMANENT_ERROR_TYPES,
    DeletionPlan,
    DeletionState,
    DeletionTarget,
    ResourceDeleter,
)
from infrahouse_toolkit.aws.tests.resource_deletion.conftest import (
    ACCOUNT,
    ALARM_ARN,
    ASG_ARN,
    INSTANCE_ARN,
    REGION,
    FakeClock,
    client_error,
    resource,
    target,
)

GROUP_ID = "sg-06f2dd8f7bd764f6e"
GROUP_ARN = f"arn:aws:ec2:{REGION}:{ACCOUNT}:security-group/{GROUP_ID}"
DEFAULT_GROUP_ARN = f"arn:aws:ec2:{REGION}:{ACCOUNT}:security-group/sg-018c0b27a7691925a"
RDS_ID = "pytest-postgres-942b4991"
RDS_ARN = f"arn:aws:rds:{REGION}:{ACCOUNT}:db:{RDS_ID}"
LAMBDA_ARN = f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:pmm-raft"
SECRET_ARN = f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:pmm-admin-AbCdEf"
OWNER = f"arn:aws:iam::{ACCOUNT}:role/pmm-ecs-tester"

RDS_INTERFACE = NetworkInterface(
    network_interface_id="eni-0e47c89313a5b922f",
    status="in-use",
    interface_type="interface",
    description="RDSNetworkInterface",
    attachment_id="ela-attach-0123456789abcdef0",
)
LAMBDA_INTERFACE = NetworkInterface(
    network_interface_id="eni-0aaaaaaaaaaaaaaaa",
    status="in-use",
    interface_type="lambda",
    description="AWS Lambda VPC ENI-pmm-raft",
    attachment_id="ela-attach-0aaaaaaaaaaaaaaaa",
)
INSTANCE_INTERFACE = NetworkInterface(
    network_interface_id="eni-0bbbbbbbbbbbbbbbb",
    status="in-use",
    interface_type="interface",
    description="",
    attachment_id="eni-attach-0bbbbbbbbbbbbbbbb",
    instance_id="i-0123456789abcdef0",
)


def _deleter(session, clock: FakeClock, max_wait: float = 900, lines: List[str] = None) -> ResourceDeleter:
    return ResourceDeleter(
        session, max_wait, (lines if lines is not None else []).append, sleeper=clock.sleep, clock=clock
    )


def _in_use(*interfaces: NetworkInterface, group_id: str = GROUP_ID) -> IHSecurityGroupInUse:
    """What core's SecurityGroup.delete() raises for a group the interfaces are in."""
    listed = ", ".join(interface.describe() for interface in interfaces)
    return IHSecurityGroupInUse(
        f"Security group {group_id} is in use by {len(interfaces)} network interface(s): {listed}.",
        client_error("DependencyViolation", f"resource {group_id} has a dependent object", "DeleteSecurityGroup"),
        group_id=group_id,
        network_interfaces=interfaces,
    )


def _rds_instances(clients, *instances: dict) -> None:
    """Make DescribeDBInstances return *instances*."""
    clients["rds"].get_paginator.return_value.paginate.return_value = [{"DBInstances": list(instances)}]


def _rds_instance(status: str = "available", groups: Sequence[str] = (GROUP_ID,), cluster: Optional[str] = None):
    """An RDS DB instance as DescribeDBInstances gives it, in the security groups *groups*."""
    instance = {
        "DBInstanceIdentifier": RDS_ID,
        "DBInstanceStatus": status,
        "VpcSecurityGroups": [{"VpcSecurityGroupId": group, "Status": "active"} for group in groups],
    }
    if cluster:
        instance["DBClusterIdentifier"] = cluster
    return instance


def test_default_security_group_isnt_retried(session, clock) -> None:
    """
    A VPC's default security group, if it is tried at all, fails with CannotDelete: reported at once, not retried,
    and a run with only that failure left ends without waiting out --max-wait.
    """
    group = resource(
        delete_effect=client_error(
            "CannotDelete",
            'the specified group: "sg-018c0b27a7691925a" name: "default" cannot be deleted by a user',
            "DeleteSecurityGroup",
        )
    )
    targets = [target(DEFAULT_GROUP_ARN, group)]
    lines: List[str] = []

    _deleter(session, clock, lines=lines).delete(targets)

    assert group.delete.call_count == 1
    assert targets[0].state is DeletionState.FAILED
    assert targets[0].permanent_reason == (
        "EC2 deletes it only with what it belongs to, as a VPC's default security group with its VPC"
    )
    assert clock.sleeps == []
    assert "1 resource(s) failed for good; nothing is left to retry.\n" in lines
    assert f"  Not retried: {targets[0].permanent_reason}.\n" in lines


def test_cannot_delete_of_another_service_is_retried(session, clock) -> None:
    """The codes are by service: CannotDelete is permanent for EC2 only."""
    alarm = resource(delete_effect=[client_error("CannotDelete", "busy"), None])
    targets = [target(ALARM_ARN, alarm)]

    _deleter(session, clock).delete(targets)

    assert targets[0].state is DeletionState.DELETED
    assert alarm.delete.call_count == 2


@pytest.mark.parametrize(
    "error",
    [
        IHDeletionProtected("RDS DB instance", RDS_ID),
        IHCognitoUserPoolDeletionProtected("us-east-1_CWbduwxZL"),
        IHSecretOwnerRoleError("Can't assume the owner role", secret_arn=SECRET_ARN, owner=OWNER),
        IHSecretOwnerRoleDenied(
            client_error("AccessDeniedException", "explicit deny in a resource-based policy", "DeleteSecret"),
            secret_arn=SECRET_ARN,
            owner=OWNER,
        ),
    ],
    ids=lambda error: type(error).__name__,
)
def test_permanent_error_types_arent_retried(session, clock, error: Exception) -> None:
    """Deletion protection and a secret's owner role that can't delete it fail for good, with their reason."""
    failing = resource(delete_effect=error)
    targets = [target(SECRET_ARN, failing)]

    _deleter(session, clock).delete(targets)

    assert failing.delete.call_count == 1
    assert targets[0].state is DeletionState.FAILED
    assert targets[0].permanent_reason == PERMANENT_ERROR_TYPES[type(error)]
    assert clock.sleeps == []


def test_retryable_failure_is_still_retried_beside_a_permanent_one(session, clock) -> None:
    """A permanent failure is tried once; the passes go on for the others."""
    protected = resource(delete_effect=IHDeletionProtected("RDS DB instance", RDS_ID))
    flaky = resource(delete_effect=[client_error("ResourceInUse", "busy"), None])
    targets = [target(RDS_ARN, protected), target(ALARM_ARN, flaky)]
    lines: List[str] = []

    _deleter(session, clock, lines=lines).delete(targets)

    assert protected.delete.call_count == 1
    assert [t.state for t in targets] == [DeletionState.FAILED, DeletionState.DELETED]
    assert clock.sleeps == [15]
    assert "Pass 2: retrying 1 resource(s).\n" in lines
    assert "1 resource(s) failed for good; nothing is left to retry.\n" in lines


def test_group_held_by_rds_outside_the_run_fails_at_once(session, clients, clock) -> None:
    """
    The issue's case: an RDS instance that isn't in the run holds the group.  Nothing in the run frees it: the
    group fails on the first pass, naming the instance, and the run doesn't wait.
    """
    _rds_instances(
        clients, _rds_instance(), {**_rds_instance(groups=["sg-0ffffffffffffffff"]), "DBInstanceIdentifier": "other"}
    )
    group = resource(delete_effect=_in_use(RDS_INTERFACE))
    targets = [target(GROUP_ARN, group)]

    _deleter(session, clock).delete(targets)

    assert group.delete.call_count == 1
    assert targets[0].state is DeletionState.FAILED
    assert targets[0].permanent_reason == (
        f"the group is held by RDS DB instance {RDS_ID} (available), which this run doesn't delete"
    )
    assert clock.sleeps == []


def test_group_held_by_rds_in_the_run_is_retried(session, clients, clock) -> None:
    """An RDS instance this run deletes frees the group once it's gone: the group is retried until then."""
    _rds_instances(clients, _rds_instance(status="deleting"))
    group = resource(delete_effect=[_in_use(RDS_INTERFACE), _in_use(RDS_INTERFACE), None])
    targets = [target(RDS_ARN, resource()), target(GROUP_ARN, group)]

    _deleter(session, clock).delete(targets)

    assert [t.state for t in targets] == [DeletionState.DELETED, DeletionState.DELETED]
    assert group.delete.call_count == 3


def test_group_held_by_rds_whose_deletion_failed_for_good(session, clients, clock) -> None:
    """An RDS instance in the run whose deletion protection is on holds the group for good too."""
    _rds_instances(clients, _rds_instance())
    group = resource(delete_effect=_in_use(RDS_INTERFACE))
    targets = [
        target(RDS_ARN, resource(delete_effect=IHDeletionProtected("RDS DB instance", RDS_ID))),
        target(GROUP_ARN, group),
    ]

    _deleter(session, clock).delete(targets)

    assert targets[1].permanent_reason == (
        f"the group is held by RDS DB instance {RDS_ID} (available), whose deletion failed for good"
    )
    assert clock.sleeps == []


def test_group_held_by_rds_being_deleted_outside_the_run_is_retried(session, clients, clock) -> None:
    """An RDS instance being deleted, though not by this run, frees the group: it is retried."""
    _rds_instances(clients, _rds_instance(status="deleting"))
    group = resource(delete_effect=[_in_use(RDS_INTERFACE), None])
    targets = [target(GROUP_ARN, group)]

    _deleter(session, clock).delete(targets)

    assert targets[0].state is DeletionState.DELETED


def test_group_held_by_a_member_of_a_cluster_in_the_run_is_retried(session, clients, clock) -> None:
    """An Aurora instance whose cluster this run deletes is deleted with the cluster: the group is retried."""
    _rds_instances(clients, _rds_instance(cluster="pmm-aurora"))
    group = resource(delete_effect=[_in_use(RDS_INTERFACE), None])
    targets = [target(f"arn:aws:rds:{REGION}:{ACCOUNT}:cluster:pmm-aurora", resource()), target(GROUP_ARN, group)]

    _deleter(session, clock).delete(targets)

    assert targets[1].state is DeletionState.DELETED


@pytest.mark.parametrize(
    "lookup",
    [
        # No RDS instance uses the group: the interface may belong to one RDS is still releasing.
        [{"DBInstances": []}],
        # The lookup fails.
        EndpointConnectionError(endpoint_url="https://rds"),
    ],
    ids=["no-instance-found", "lookup-error"],
)
def test_group_held_by_rds_is_retried_when_in_doubt(session, clients, clock, lookup) -> None:
    """When which RDS instance holds the group can't be told, the group is retried."""
    paginate = clients["rds"].get_paginator.return_value.paginate
    if isinstance(lookup, Exception):
        paginate.side_effect = lookup
    else:
        paginate.return_value = lookup
    group = resource(delete_effect=[_in_use(RDS_INTERFACE), None])
    targets = [target(GROUP_ARN, group)]

    _deleter(session, clock).delete(targets)

    assert targets[0].state is DeletionState.DELETED
    assert group.delete.call_count == 2


def test_group_held_by_a_lambda_deleted_in_the_run_is_retried(session, clients, clock) -> None:
    """
    A Lambda function deleted in this run leaves its interfaces until AWS releases them: the group is retried
    until they go, with no lookup.
    """
    group = resource(delete_effect=[_in_use(LAMBDA_INTERFACE), _in_use(LAMBDA_INTERFACE), None])
    targets = [target(LAMBDA_ARN, resource()), target(GROUP_ARN, group)]

    _deleter(session, clock).delete(targets)

    assert [t.state for t in targets] == [DeletionState.DELETED, DeletionState.DELETED]
    assert group.delete.call_count == 3
    clients["rds"].get_paginator.assert_not_called()


def _attachments(clients, interface: NetworkInterface, device_index: int) -> None:
    """Make DescribeNetworkInterfaces give *interface* attached to its instance at *device_index*."""
    clients["ec2"].describe_network_interfaces.return_value = {
        "NetworkInterfaces": [
            {
                "NetworkInterfaceId": interface.network_interface_id,
                "Attachment": {"InstanceId": interface.instance_id, "DeviceIndex": device_index},
            }
        ]
    }


def _running(clients, instance_id: str = "i-0123456789abcdef0") -> None:
    """Make DescribeInstances give *instance_id* as running."""
    clients["ec2"].get_paginator.return_value.paginate.return_value = [
        {"Reservations": [{"Instances": [{"InstanceId": instance_id, "State": {"Name": "running"}}]}]}
    ]


def test_group_held_by_a_running_instance_outside_the_run_fails_at_once(session, clients, clock) -> None:
    """A running instance the run doesn't terminate holds the group for good, by its primary interface."""
    _attachments(clients, INSTANCE_INTERFACE, device_index=0)
    _running(clients)
    group = resource(delete_effect=_in_use(INSTANCE_INTERFACE))
    targets = [target(GROUP_ARN, group)]

    _deleter(session, clock).delete(targets)

    assert targets[0].permanent_reason == (
        "the group is held by instance i-0123456789abcdef0 (running), which this run doesn't delete"
    )
    clients["ec2"].describe_network_interfaces.assert_called_once_with(
        Filters=[{"Name": "network-interface-id", "Values": ["eni-0bbbbbbbbbbbbbbbb"]}]
    )
    filters = clients["ec2"].get_paginator.return_value.paginate.call_args.kwargs["Filters"]
    assert filters == [
        {"Name": "instance-id", "Values": ["i-0123456789abcdef0"]},
        {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]},
    ]


def test_group_held_by_an_ecs_task_interface_is_retried(session, clients, clock) -> None:
    """
    An ECS awsvpc task's interface is attached to its running container instance, outside the run, as a secondary
    interface.  ECS deletes it when the task stops: while the run deletes the service, the group is retried.
    """
    task_interface = NetworkInterface(
        network_interface_id="eni-0cccccccccccccccc",
        status="in-use",
        interface_type="interface",
        description=f"arn:aws:ecs:{REGION}:{ACCOUNT}:attachment/11111111-2222-3333-4444-555555555555",
        attachment_id="eni-attach-0cccccccccccccccc",
        instance_id="i-0123456789abcdef0",
    )
    _attachments(clients, task_interface, device_index=1)
    _running(clients)
    group = resource(delete_effect=[_in_use(task_interface), None])
    targets = [target(f"arn:aws:ecs:{REGION}:{ACCOUNT}:service/pmm-cluster/pmm", resource()), target(GROUP_ARN, group)]

    _deleter(session, clock).delete(targets)

    assert [t.state for t in targets] == [DeletionState.DELETED, DeletionState.DELETED]
    assert targets[1].permanent_reason is None
    clients["ec2"].get_paginator.assert_not_called()


def test_group_held_by_the_runs_own_interface_is_retried(session, clients, clock) -> None:
    """
    A network interface the run deletes itself, the secondary interface of an instance outside the run, may still
    be detaching when the group fails: the group is retried, without looking the interface up.
    """
    interface_arn = f"arn:aws:ec2:{REGION}:{ACCOUNT}:network-interface/{INSTANCE_INTERFACE.network_interface_id}"
    detaching = resource(delete_effect=[client_error("InvalidNetworkInterface.InUse", "still attached"), None])
    _attachments(clients, INSTANCE_INTERFACE, device_index=0)
    _running(clients)
    group = resource(delete_effect=[_in_use(INSTANCE_INTERFACE), None])
    targets = [target(interface_arn, detaching), target(GROUP_ARN, group)]

    _deleter(session, clock).delete(targets)

    assert [t.state for t in targets] == [DeletionState.DELETED, DeletionState.DELETED]
    clients["ec2"].describe_network_interfaces.assert_not_called()


def test_group_held_when_interfaces_cant_be_described_is_retried(session, clients, clock) -> None:
    """If the interfaces can't be described, which instance's primary interface holds the group isn't known."""
    clients["ec2"].describe_network_interfaces.side_effect = EndpointConnectionError(endpoint_url="https://ec2")
    _running(clients)
    group = resource(delete_effect=[_in_use(INSTANCE_INTERFACE), None])

    _deleter(session, clock).delete([target(GROUP_ARN, group)])

    assert group.delete.call_count == 2


def test_group_held_by_an_instance_shutting_down_is_retried(session, clients, clock) -> None:
    """An instance that isn't pending, running, stopping or stopped (shutting down) will release the group."""
    _attachments(clients, INSTANCE_INTERFACE, device_index=0)
    group = resource(delete_effect=[_in_use(INSTANCE_INTERFACE), None])
    targets = [target(GROUP_ARN, group)]

    _deleter(session, clock).delete(targets)

    assert targets[0].state is DeletionState.DELETED


def test_group_held_by_an_instance_in_the_run_is_retried(session, clients, clock) -> None:
    """An instance this run terminates frees the group."""
    clients["ec2"].get_paginator.return_value.paginate.side_effect = [
        [{"Reservations": [{"Instances": [{"InstanceId": "i-0123456789abcdef0"}]}]}],
        [{"Reservations": []}],
        [{"Reservations": []}],
    ]
    group = resource(delete_effect=[_in_use(INSTANCE_INTERFACE), None])
    targets = [target(INSTANCE_ARN, resource()), target(GROUP_ARN, group)]

    _deleter(session, clock).delete(targets)

    assert targets[1].state is DeletionState.DELETED


def test_group_held_by_an_instance_is_retried_while_a_group_may_terminate_it(session, clients, clock) -> None:
    """
    While the run has an auto scaling group it may still delete, an instance outside the run may be one of the
    group's: no instance is taken to hold the group for good, and its state isn't looked up.
    """
    clients["autoscaling"].describe_auto_scaling_groups.return_value = {"AutoScalingGroups": [{"Instances": []}]}
    asg = resource(delete_effect=[client_error("ScalingActivityInProgress", "Scaling activity in progress"), None])
    group = resource(delete_effect=[_in_use(INSTANCE_INTERFACE), None])
    targets = [target(ASG_ARN, asg), target(GROUP_ARN, group)]

    _deleter(session, clock).delete(targets)

    assert [t.state for t in targets] == [DeletionState.DELETED, DeletionState.DELETED]
    clients["ec2"].get_paginator.assert_not_called()


def test_group_held_by_rules_only_is_retried(session, clock) -> None:
    """A group in use by another group's rule, with no interface in it, is retried: the rule may go."""
    error = IHSecurityGroupInUse(
        "Rules in 1 security group reference it: sg-0ffffffffffffffff.",
        client_error("DependencyViolation", "dependent object", "DeleteSecurityGroup"),
        group_id=GROUP_ID,
        referencing_group_ids=["sg-0ffffffffffffffff"],
    )
    group = resource(delete_effect=[error, None])

    _deleter(session, clock).delete([target(GROUP_ARN, group)])

    assert group.delete.call_count == 2


def test_summary_names_the_reason_of_a_permanent_failure() -> None:
    """The summary lists a permanent failure's error, then why it wasn't retried."""
    plan = DeletionPlan([{"arn": RDS_ARN, "tags": {}}], lambda arn: MagicMock())
    failed: DeletionTarget = plan.targets[0]
    failed.state = DeletionState.FAILED
    failed.last_error = f"RDS DB instance {RDS_ID} has deletion protection on"
    failed.permanent_reason = "deletion protection is on, and this command never turns it off"
    lines: List[str] = []

    plan.summarize(lines.append)

    assert lines[1:] == [
        "\nLeft (1):",
        f"  {RDS_ARN}",
        f"    RDS DB instance {RDS_ID} has deletion protection on",
        "    Not retried: deletion protection is on, and this command never turns it off.",
    ]
