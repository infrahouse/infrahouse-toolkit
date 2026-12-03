"""
The cleanup of issue #293, end to end in :class:`~infrahouse_toolkit.aws.resource_deletion.DeletionPlan` and
:class:`~infrahouse_toolkit.aws.resource_deletion.ResourceDeleter`: a service-network VPC and a postgres RDS
instance, as pytest-infrahouse fixtures left them.

The RDS instance is the toolkit's ``RDSInstanceWithProtectionCheck`` over a fake RDS API that takes five minutes to
delete it.  The deleter's own lookups of RDS go to the same fake API, which lists the instance in its security group:
the run decides about the group from what really holds it.  The other resources are mocks that fail as EC2 and RDS
do while something still uses them.  Discovery leaves out the VPC's default security group and its main route table
(see the ``find_resources_by_tags`` tests), so they aren't here.
"""

import random
from typing import Dict, List

import pytest
from botocore.exceptions import ClientError
from infrahouse_core.aws.exceptions import IHRDSDBSubnetGroupInUse, IHSecurityGroupInUse
from infrahouse_core.aws.security_group import NetworkInterface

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
    FakeRDS,
    client_error,
    rds_error,
    resource,
)

RDS_ID = "pytest-postgres-942b4991"
SUBNET_GROUP = "pytest-postgres-9e2b3f3b44ea7a1c9ae0887939"
RDS_GROUP_ID = "sg-06f2dd8f7bd764f6e"
SUBNETS = ["subnet-01948c4b743456cd0", "subnet-01948c4b743456cd1", "subnet-01948c4b743456cd2", "subnet-0194c4b74345cd3"]
ROUTE_TABLES = ["rtb-0df112dead1400b11", "rtb-0df112dead1400b12", "rtb-0df112dead1400b13", "rtb-0df112dead1400b14"]

# Seconds RDS takes to delete the instance.
RDS_DELETION_TIME = 300


def _arn(resource_part: str, service: str = "ec2") -> str:
    return f"arn:aws:{service}:{REGION}:{ACCOUNT}:{resource_part}"


class Account:  # pylint: disable=too-many-instance-attributes
    """
    What is left in the account, and the mocks that delete it.  A delete fails while what AWS checks for is there:
    the security group while the RDS instance's network interface is in it, the DB subnet group while the instance
    is in it, a subnet while a network interface or the DB subnet group is in it, a route table while a subnet is
    associated with it, the VPC while anything is in it.
    """

    def __init__(self, clock: FakeClock, rds_status: str = "available"):
        self.clock = clock
        self.rds = FakeRDS()
        self.rds.add_instance(RDS_ID, status=rds_status, security_groups=[RDS_GROUP_ID])
        self.rds_deleted_at = None
        self.left = {
            "security-group",
            "subgrp",
            "vpc-endpoint",
            "vpc-flow-log",
            "elastic-ip",
            "internet-gateway",
            *SUBNETS,
            *ROUTE_TABLES,
            "vpc",
        }
        self.arns: Dict[str, str] = {
            _arn(f"db:{RDS_ID}", "rds"): "rds",
            _arn(f"security-group/{RDS_GROUP_ID}"): "security-group",
            _arn(f"subgrp:{SUBNET_GROUP}", "rds"): "subgrp",
            _arn("vpc-endpoint/vpce-0c2b65c4ab21fb36f"): "vpc-endpoint",
            _arn("vpc-flow-log/fl-006edb865c97f836c"): "vpc-flow-log",
            _arn("elastic-ip/eipalloc-08b4698003d9bf1b6"): "elastic-ip",
            _arn("internet-gateway/igw-0c17103ba50d331ec"): "internet-gateway",
            **{_arn(f"subnet/{subnet}"): subnet for subnet in SUBNETS},
            **{_arn(f"route-table/{table}"): table for table in ROUTE_TABLES},
            _arn("vpc/vpc-026855e1f21157f1b"): "vpc",
        }

    def resource_for(self, arn: str):
        """The object resource_for_arn() would give, over this account."""
        name = self.arns[arn]
        if name == "rds":
            return resource_for_arn(arn, region=REGION, session=self.rds.session())
        mocked = resource()
        mocked.delete.side_effect = lambda: self._delete(name)
        return mocked

    def sleep(self, seconds: float) -> None:
        """
        Let time pass: an instance busy with a backup becomes available, and RDS finishes deleting the instance
        after RDS_DELETION_TIME.
        """
        self.clock.sleep(seconds)
        if self.rds.instances.get(RDS_ID, {}).get("DBInstanceStatus") == "backing-up":
            self.rds.instances[RDS_ID]["DBInstanceStatus"] = "available"
        if self.rds_deleted_at is None and self.rds.instances.get(RDS_ID, {}).get("DBInstanceStatus") == "deleting":
            self.rds_deleted_at = self.clock.now - seconds
        if self.rds_deleted_at is not None and self.clock.now - self.rds_deleted_at >= RDS_DELETION_TIME:
            self.rds.settle()

    @property
    def _rds_exists(self) -> bool:
        return RDS_ID in self.rds.instances

    def _blocked(self, name: str) -> bool:
        if name == "security-group":
            return self._rds_exists
        if name == "subgrp":
            return self._rds_exists
        if name in SUBNETS:
            return self._rds_exists or "subgrp" in self.left or "vpc-endpoint" in self.left
        if name in ROUTE_TABLES:
            return SUBNETS[ROUTE_TABLES.index(name)] in self.left
        if name == "internet-gateway":
            return "elastic-ip" in self.left
        if name == "vpc":
            return self._rds_exists or bool(self.left - {"vpc"})
        return False

    def _delete(self, name: str) -> None:
        if self._blocked(name):
            raise self._in_use_error(name)
        self.left.discard(name)

    def _in_use_error(self, name: str) -> ClientError:
        if name == "security-group":
            interface = NetworkInterface(
                network_interface_id="eni-0e47c89313a5b922f",
                status="in-use",
                interface_type="interface",
                description="RDSNetworkInterface",
                attachment_id="ela-attach-0123456789abcdef0",
            )
            return IHSecurityGroupInUse(
                f"Security group {RDS_GROUP_ID} is in use by 1 network interface: {interface.describe()}.",
                client_error("DependencyViolation", "dependent object", "DeleteSecurityGroup"),
                group_id=RDS_GROUP_ID,
                network_interfaces=[interface],
            )
        if name == "subgrp":
            return IHRDSDBSubnetGroupInUse(
                SUBNET_GROUP,
                rds_error("InvalidDBSubnetGroupStateFault", "in use", "DeleteDBSubnetGroup"),
            )
        return client_error("DependencyViolation", f"{name} has dependencies and cannot be deleted")


@pytest.mark.parametrize("seed", range(3))
@pytest.mark.parametrize(
    "rds_status",
    [
        # Deleted in pass 1: the group is retried because RDS is deleting the instance that holds it.
        "available",
        # Busy with a backup, RDS refuses the delete in pass 1: the group is retried only because the instance that
        # holds it is in the run.
        "backing-up",
    ],
)
def test_issue_cleanup_deletes_everything_in_one_run(session, clients, clock, seed: int, rds_status: str) -> None:
    """
    The RDS instance, its security group, its DB subnet group and the VPC with everything in it are deleted in one
    run, within the default --max-wait, whatever order discovery found them in.
    """
    account = Account(clock, rds_status=rds_status)
    clients["rds"] = account.rds.client
    found = [{"arn": arn, "tags": {"created_by_test": "terraform-aws-pmm-ecs"}} for arn in account.arns]
    random.Random(seed).shuffle(found)
    plan = DeletionPlan(found, account.resource_for)
    lines: List[str] = []

    ResourceDeleter(session, 900, lines.append, sleeper=account.sleep, clock=clock).delete(plan.to_delete)

    assert {t.arn: t.state for t in plan.targets} == {arn: DeletionState.DELETED for arn in account.arns}
    assert account.left == set()
    assert account.rds.instances == {}
    assert sum(clock.sleeps) <= 900
    assert not any(line.startswith("  Not retried:") for line in lines)
    # The group's failures were decided from the RDS instance that holds it.
    account.rds.client.get_paginator.assert_called_with("describe_db_instances")


def test_rds_instance_outside_the_run_holds_its_group_for_good(session, clients, clock) -> None:
    """
    The issue's first run: the RDS instance isn't in the run.  Its security group fails on the first pass, naming
    the instance, and isn't tried again.
    """
    account = Account(clock)
    clients["rds"] = account.rds.client
    rds_arn = _arn(f"db:{RDS_ID}", "rds")
    group_arn = _arn(f"security-group/{RDS_GROUP_ID}")
    found = [{"arn": arn, "tags": {}} for arn in account.arns if arn != rds_arn]
    plan = DeletionPlan(found, account.resource_for)

    ResourceDeleter(session, 900, [].append, sleeper=account.sleep, clock=clock).delete(plan.to_delete)

    group = next(t for t in plan.targets if t.arn == group_arn)
    assert group.state is DeletionState.FAILED
    assert group.permanent_reason == (
        f"the group is held by RDS DB instance {RDS_ID} (available), which this run doesn't delete"
    )
    assert group.resource.delete.call_count == 1
    assert account.rds.instances[RDS_ID]["DBInstanceStatus"] == "available"
