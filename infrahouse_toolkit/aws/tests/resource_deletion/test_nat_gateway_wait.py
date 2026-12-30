"""Tests for waiting on EC2 NAT gateways during :class:`ResourceDeleter` runs (issue #313)."""

from typing import List

from infrahouse_toolkit.aws.resource_deletion import (
    DeletionPlan,
    DeletionState,
    ResourceDeleter,
)
from infrahouse_toolkit.aws.resource_discovery import resource_for_arn
from infrahouse_toolkit.aws.tests.resource_deletion.conftest import (
    ACCOUNT,
    REGION,
    FakeClock,
    client_error,
    resource,
    target,
)

NAT_ID = "nat-0123456789abcdef0"
NAT_ARN = f"arn:aws:ec2:{REGION}:{ACCOUNT}:natgateway/{NAT_ID}"
EIP_ARN = f"arn:aws:ec2:{REGION}:{ACCOUNT}:elastic-ip/eipalloc-0123456789abcdef0"
IGW_ARN = f"arn:aws:ec2:{REGION}:{ACCOUNT}:internet-gateway/igw-0123456789abcdef0"
SUBNET_ARN = f"arn:aws:ec2:{REGION}:{ACCOUNT}:subnet/subnet-0123456789abcdef0"
RT_ARN = f"arn:aws:ec2:{REGION}:{ACCOUNT}:route-table/rtb-0123456789abcdef0"
VPC_ARN = f"arn:aws:ec2:{REGION}:{ACCOUNT}:vpc/vpc-0123456789abcdef0"


def _deleter(session, clock: FakeClock, max_wait: float = 900, lines: List[str] = None) -> ResourceDeleter:
    return ResourceDeleter(
        session, max_wait, (lines if lines is not None else []).append, sleeper=clock.sleep, clock=clock
    )


def _nat_poll_states(clients, *ids_by_call) -> None:
    """Make describe_nat_gateways paginator return the given NAT gateway IDs as not deleted, call by call."""
    clients["ec2"].get_paginator.return_value.paginate.side_effect = [
        [{"NatGateways": [{"NatGatewayId": gid} for gid in ids]}] for ids in ids_by_call
    ]


def test_waits_for_deleted_nat_gateway_before_vpc_dependents(session, clients, clock) -> None:
    """Deleting a NAT gateway waits until it is deleted so EIP, IGW, subnet, route table and VPC succeed first try."""
    state = {"nat": "available"}
    events: List[str] = []

    nat = resource()

    def _delete_nat() -> None:
        events.append("delete-nat")
        state["nat"] = "deleting"

    nat.delete.side_effect = _delete_nat
    clients["ec2"].describe_nat_gateways.return_value = {
        "NatGateways": [{"NatGatewayId": NAT_ID, "State": "available"}]
    }

    polls = {"count": 0}

    def _paginate(**kwargs):
        events.append("poll-nat")
        assert kwargs["Filter"][0] == {"Name": "nat-gateway-id", "Values": [NAT_ID]}
        polls["count"] += 1
        if polls["count"] >= 2:
            state["nat"] = "deleted"
            return [{"NatGateways": []}]
        return [{"NatGateways": [{"NatGatewayId": NAT_ID, "State": "deleting"}]}]

    clients["ec2"].get_paginator.return_value.paginate.side_effect = _paginate

    dependents = []
    for label, arn in [
        ("eip", EIP_ARN),
        ("igw", IGW_ARN),
        ("subnet", SUBNET_ARN),
        ("rt", RT_ARN),
        ("vpc", VPC_ARN),
    ]:
        dep = resource()

        def _make_delete(name: str):
            def _delete_dep() -> None:
                assert state["nat"] == "deleted", f"{name} deleted while NAT gateway still {state['nat']}"
                events.append(f"delete-{name}")

            return _delete_dep

        dep.delete.side_effect = _make_delete(label)
        dependents.append(target(arn, dep))

    lines: List[str] = []
    targets = [target(NAT_ARN, nat), *dependents]
    _deleter(session, clock, lines=lines).delete(targets)

    assert events == [
        "delete-nat",
        "poll-nat",
        "poll-nat",
        "delete-eip",
        "delete-igw",
        "delete-subnet",
        "delete-rt",
        "delete-vpc",
    ]
    assert [t.state for t in targets] == [DeletionState.DELETED] * len(targets)
    assert clock.sleeps == [15]
    assert "Waiting for 1 NAT gateway(s) to be deleted ..." in lines
    assert "  Deleted.\n" in lines


def test_nat_gateway_already_deleting_at_start_is_waited_for(session, clients, clock) -> None:
    """A NAT gateway already in deleting when the run starts is not marked gone by discovery and is waited for."""
    clients["ec2"].describe_nat_gateways.return_value = {"NatGateways": [{"NatGatewayId": NAT_ID, "State": "deleting"}]}
    _nat_poll_states(clients, [NAT_ID], [])

    nat_resource = resource_for_arn(NAT_ARN, region=REGION, session=session)
    assert nat_resource.exists is True

    eip = resource()
    vpc = resource()
    plan = DeletionPlan(
        [
            {"arn": NAT_ARN, "tags": {}, "exists": nat_resource.exists},
            {"arn": EIP_ARN, "tags": {}, "exists": True},
            {"arn": VPC_ARN, "tags": {}, "exists": True},
        ],
        lambda arn: {NAT_ARN: nat_resource, EIP_ARN: eip, VPC_ARN: vpc}[arn],
    )
    assert len(plan.gone) == 0
    assert len(plan.to_delete) == 3

    lines: List[str] = []
    _deleter(session, clock, lines=lines).delete(plan.to_delete)

    clients["ec2"].delete_nat_gateway.assert_not_called()
    assert plan.targets[0].state is DeletionState.IN_PROGRESS
    assert plan.targets[1].state is DeletionState.DELETED
    assert plan.targets[2].state is DeletionState.DELETED
    assert clock.sleeps == [15]
    assert "Waiting for 1 NAT gateway(s) to be deleted ..." in lines
    assert "  Deleted.\n" in lines


def test_nat_gateway_wait_respects_max_wait_and_continues(session, clients, clock) -> None:
    """A NAT gateway that isn't deleted within --max-wait stops waiting and leaves dependents to the passes."""
    clients["ec2"].describe_nat_gateways.return_value = {
        "NatGateways": [{"NatGatewayId": NAT_ID, "State": "available"}]
    }
    _nat_poll_states(clients, [NAT_ID], [NAT_ID], [NAT_ID])

    nat = resource()
    eip = resource(delete_effect=client_error("AuthFailure", "not authorized", "ReleaseAddress"))
    lines: List[str] = []
    targets = [target(NAT_ARN, nat), target(EIP_ARN, eip)]

    _deleter(session, clock, max_wait=20, lines=lines).delete(targets)

    assert clock.sleeps == [15, 5]
    assert f"  Not deleted within --max-wait: {NAT_ID}\n" in lines
    assert targets[0].state is DeletionState.DELETED
    assert targets[1].state is DeletionState.FAILED


def test_nat_gateway_wait_describe_error_continues_to_dependents(session, clients, clock) -> None:
    """If describe_nat_gateways fails during the wait, the run reports it and still attempts dependents."""
    clients["ec2"].describe_nat_gateways.return_value = {
        "NatGateways": [{"NatGatewayId": NAT_ID, "State": "available"}]
    }
    clients["ec2"].get_paginator.return_value.paginate.side_effect = client_error(
        "UnauthorizedOperation", "denied", "DescribeNatGateways"
    )

    nat = resource()
    eip = resource()
    lines: List[str] = []
    targets = [target(NAT_ARN, nat), target(EIP_ARN, eip)]

    _deleter(session, clock, lines=lines).delete(targets)

    assert any("Can't check the NAT gateways' state, going on:" in line for line in lines)
    assert targets[1].state is DeletionState.DELETED
