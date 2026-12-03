"""
Tests for deleting RDS DB instances and clusters with :class:`~infrahouse_toolkit.aws.resource_deletion.ResourceDeleter`.

The instance and the cluster are the toolkit's ``RDSInstanceWithProtectionCheck`` and
``RDSClusterWithProtectionCheck``, as ``resource_for_arn()`` builds them, over a fake RDS API: a delete puts the
instance or cluster in ``deleting``, and :meth:`FakeRDS.settle` finishes it, as time between passes does.
"""

from typing import Dict, List, Optional
from unittest.mock import MagicMock

import botocore.session
import pytest
from botocore.exceptions import ClientError

from infrahouse_toolkit.aws.exceptions import IHDeletionProtected
from infrahouse_toolkit.aws.rds_deletion import (
    RDSClusterWithProtectionCheck,
    RDSInstanceWithProtectionCheck,
)
from infrahouse_toolkit.aws.resource_deletion import DeletionState, ResourceDeleter
from infrahouse_toolkit.aws.resource_discovery import resource_for_arn
from infrahouse_toolkit.aws.tests.resource_deletion.conftest import (
    ACCOUNT,
    REGION,
    SG_ARN,
    FakeClock,
    client_error,
    resource,
    target,
)

INSTANCE_ID = "pytest-postgres-942b4991"
INSTANCE_ARN = f"arn:aws:rds:{REGION}:{ACCOUNT}:db:{INSTANCE_ID}"
CLUSTER_ID = "pmm-aurora"
CLUSTER_ARN = f"arn:aws:rds:{REGION}:{ACCOUNT}:cluster:{CLUSTER_ID}"


def _rds_error(shape: str, message: str, operation: str) -> ClientError:
    """A ``ClientError`` with the code botocore's RDS model gives the error *shape*."""
    model = botocore.session.get_session().get_service_model("rds").shape_for(shape)
    code = model.metadata.get("error", {}).get("code", model.name)
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


class FakeRDS:
    """
    The RDS API for DB instances and clusters.  A delete puts one in ``deleting``; :meth:`settle` removes what is
    being deleted.  RDS refuses to delete a protected one, as AWS does, so a test can tell the toolkit didn't try.
    """

    def __init__(self):
        self.instances: Dict[str, dict] = {}
        self.clusters: Dict[str, dict] = {}
        self.client = MagicMock()
        self.client.describe_db_instances.side_effect = self._describe_db_instances
        self.client.describe_db_clusters.side_effect = self._describe_db_clusters
        self.client.delete_db_instance.side_effect = self._delete_db_instance
        self.client.delete_db_cluster.side_effect = self._delete_db_cluster

    def add_cluster(self, cluster_id: str, members: List[str], status: str = "available", protected: bool = False):
        """Add a cluster and its member instances."""
        self.clusters[cluster_id] = {"Status": status, "DeletionProtection": protected, "Members": members}
        for member in members:
            self.add_instance(member, cluster_id=cluster_id)

    def add_instance(
        self, instance_id: str, status: str = "available", protected: bool = False, cluster_id: Optional[str] = None
    ):
        """Add an instance."""
        self.instances[instance_id] = {"DBInstanceStatus": status, "DeletionProtection": protected}
        if cluster_id:
            self.instances[instance_id]["DBClusterIdentifier"] = cluster_id

    def session(self) -> MagicMock:
        """A session whose RDS client is this API."""
        session = MagicMock()
        session.client.return_value = self.client
        return session

    def settle(self) -> None:
        """Finish the deletions in progress."""
        self.instances = {k: v for k, v in self.instances.items() if v["DBInstanceStatus"] != "deleting"}
        self.clusters = {k: v for k, v in self.clusters.items() if v["Status"] != "deleting"}
        for cluster in self.clusters.values():
            cluster["Members"] = [m for m in cluster["Members"] if m in self.instances]

    def _delete_db_cluster(self, DBClusterIdentifier, SkipFinalSnapshot):  # pylint: disable=invalid-name
        assert SkipFinalSnapshot is True
        cluster = self._cluster(DBClusterIdentifier, "DeleteDBCluster")
        if cluster["DeletionProtection"]:
            raise client_error("InvalidParameterCombination", "Cannot delete protected Cluster", "DeleteDBCluster")
        cluster["Status"] = "deleting"

    def _delete_db_instance(self, DBInstanceIdentifier, SkipFinalSnapshot):  # pylint: disable=invalid-name
        assert SkipFinalSnapshot is True
        instance = self._instance(DBInstanceIdentifier, "DeleteDBInstance")
        if instance["DeletionProtection"]:
            raise client_error("InvalidParameterCombination", "Cannot delete protected DB Instance", "DeleteDBInstance")
        if instance["DBInstanceStatus"] == "deleting":
            raise _rds_error("InvalidDBInstanceStateFault", "Instance is already being deleted.", "DeleteDBInstance")
        instance["DBInstanceStatus"] = "deleting"

    def _describe_db_clusters(self, DBClusterIdentifier):  # pylint: disable=invalid-name
        cluster = self._cluster(DBClusterIdentifier, "DescribeDBClusters")
        return {
            "DBClusters": [
                {
                    "DBClusterIdentifier": DBClusterIdentifier,
                    "Status": cluster["Status"],
                    "DeletionProtection": cluster["DeletionProtection"],
                    "DBClusterMembers": [{"DBInstanceIdentifier": m} for m in cluster["Members"]],
                }
            ]
        }

    def _describe_db_instances(self, DBInstanceIdentifier):  # pylint: disable=invalid-name
        instance = self._instance(DBInstanceIdentifier, "DescribeDBInstances")
        return {"DBInstances": [{"DBInstanceIdentifier": DBInstanceIdentifier, **instance}]}

    def _cluster(self, cluster_id: str, operation: str) -> dict:
        if cluster_id not in self.clusters:
            raise _rds_error("DBClusterNotFoundFault", f"DBCluster {cluster_id} not found.", operation)
        return self.clusters[cluster_id]

    def _instance(self, instance_id: str, operation: str) -> dict:
        if instance_id not in self.instances:
            raise _rds_error("DBInstanceNotFoundFault", f"DBInstance {instance_id} not found.", operation)
        return self.instances[instance_id]


@pytest.fixture(name="rds")
def _rds() -> FakeRDS:
    return FakeRDS()


def _deleter(session, clock: FakeClock, max_wait: float = 900, lines: List[str] = None) -> ResourceDeleter:
    return ResourceDeleter(
        session, max_wait, (lines if lines is not None else []).append, sleeper=clock.sleep, clock=clock
    )


def test_resource_for_arn_gives_the_checked_classes(rds) -> None:
    """An instance and a cluster come as the classes that check deletion protection and tell a deletion."""
    assert isinstance(resource_for_arn(INSTANCE_ARN, session=rds.session()), RDSInstanceWithProtectionCheck)
    assert isinstance(resource_for_arn(CLUSTER_ARN, session=rds.session()), RDSClusterWithProtectionCheck)


def test_available_instance_is_deleted_without_final_snapshot(session, clock, rds) -> None:
    """The issue's instance (available, deletion protection off) is deleted, without a final snapshot."""
    rds.add_instance(INSTANCE_ID)
    targets = [target(INSTANCE_ARN, resource_for_arn(INSTANCE_ARN, region=REGION, session=rds.session()))]

    _deleter(session, clock).delete(targets)

    assert targets[0].state is DeletionState.DELETED
    rds.client.delete_db_instance.assert_called_once_with(DBInstanceIdentifier=INSTANCE_ID, SkipFinalSnapshot=True)


def test_instance_being_deleted_is_in_progress(session, clock, rds) -> None:
    """An instance already ``deleting`` isn't deleted again, nor retried."""
    rds.add_instance(INSTANCE_ID, status="deleting")
    targets = [target(INSTANCE_ARN, resource_for_arn(INSTANCE_ARN, region=REGION, session=rds.session()))]
    lines: List[str] = []

    _deleter(session, clock, lines=lines).delete(targets)

    assert targets[0].state is DeletionState.IN_PROGRESS
    assert "  Deletion already in progress.\n" in lines
    rds.client.delete_db_instance.assert_not_called()
    assert clock.sleeps == []


def test_security_group_waits_for_the_instance_being_deleted(session, clock, rds) -> None:
    """
    The issue's case: the RDS instance's network interface holds its security group until the instance is gone.
    The instance is deleted in pass 1, and is in progress on a rerun; the group is retried until it goes.
    """
    rds.add_instance(INSTANCE_ID)

    def _delete_group():
        if INSTANCE_ID in rds.instances:
            raise client_error("DependencyViolation", "in use by eni-0e47c89313a5b922f", "DeleteSecurityGroup")

    def _sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if len(clock.sleeps) == 2:
            rds.settle()

    group = resource(delete_effect=_delete_group)
    targets = [
        target(INSTANCE_ARN, resource_for_arn(INSTANCE_ARN, region=REGION, session=rds.session())),
        target(SG_ARN, group),
    ]

    ResourceDeleter(session, 900, [].append, sleeper=_sleep, clock=clock).delete(targets)

    assert [t.state for t in targets] == [DeletionState.DELETED, DeletionState.DELETED]
    assert group.delete.call_count == 3
    assert clock.sleeps == [15, 30]


def test_rerun_while_instance_is_deleting_waits_for_it(session, clock, rds) -> None:
    """On a rerun, the instance is in progress, and its security group is still retried until the instance goes."""
    rds.add_instance(INSTANCE_ID, status="deleting")

    def _delete_group():
        if INSTANCE_ID in rds.instances:
            raise client_error("DependencyViolation", "in use by eni-0e47c89313a5b922f", "DeleteSecurityGroup")

    def _sleep(seconds: float) -> None:
        clock.sleep(seconds)
        rds.settle()

    group = resource(delete_effect=_delete_group)
    targets = [
        target(INSTANCE_ARN, resource_for_arn(INSTANCE_ARN, region=REGION, session=rds.session())),
        target(SG_ARN, group),
    ]

    ResourceDeleter(session, 900, [].append, sleeper=_sleep, clock=clock).delete(targets)

    assert [t.state for t in targets] == [DeletionState.IN_PROGRESS, DeletionState.DELETED]
    assert group.delete.call_count == 2


def test_protected_instance_fails_and_is_left_as_it_is(session, clock, rds) -> None:
    """An instance with deletion protection on fails with a clear message; the protection isn't turned off."""
    rds.add_instance(INSTANCE_ID, protected=True)
    targets = [target(INSTANCE_ARN, resource_for_arn(INSTANCE_ARN, region=REGION, session=rds.session()))]

    _deleter(session, clock, max_wait=0).delete(targets)

    assert targets[0].state is DeletionState.FAILED
    assert targets[0].last_error == (
        f"RDS DB instance {INSTANCE_ID} has deletion protection on: turn it off to delete it.  "
        "ih-aws resources delete doesn't change it."
    )
    rds.client.delete_db_instance.assert_not_called()
    rds.client.modify_db_instance.assert_not_called()


def test_instance_gone_counts_as_gone(session, clock, rds) -> None:
    """An instance RDS no longer knows is already gone."""
    targets = [target(INSTANCE_ARN, resource_for_arn(INSTANCE_ARN, region=REGION, session=rds.session()))]

    _deleter(session, clock).delete(targets)

    assert targets[0].state is DeletionState.GONE


def test_instance_delete_is_a_no_op_while_deleting(rds) -> None:
    """delete() on an instance already being deleted does nothing: RDS would refuse it."""
    rds.add_instance(INSTANCE_ID, status="deleting")
    instance = resource_for_arn(INSTANCE_ARN, region=REGION, session=rds.session())

    assert instance.deleting
    instance.delete()

    rds.client.delete_db_instance.assert_not_called()


def test_instance_deleting_is_false_when_gone(rds) -> None:
    """An instance that doesn't exist isn't being deleted."""
    assert not resource_for_arn(INSTANCE_ARN, region=REGION, session=rds.session()).deleting


def test_instance_describe_error_is_raised(rds) -> None:
    """An error other than not-found isn't taken for anything."""
    rds.client.describe_db_instances.side_effect = client_error("AccessDenied", "denied", "DescribeDBInstances")
    instance = resource_for_arn(INSTANCE_ARN, region=REGION, session=rds.session())

    with pytest.raises(ClientError):
        _ = instance.deleting
    with pytest.raises(ClientError):
        instance.delete()


def test_cluster_is_deleted_with_its_members(session, clock, rds) -> None:
    """A cluster's delete() deletes its member instances, then the cluster; the members then are in progress."""
    rds.add_cluster(CLUSTER_ID, members=["pmm-aurora-1", "pmm-aurora-2"])
    member_arn = f"arn:aws:rds:{REGION}:{ACCOUNT}:db:pmm-aurora-1"
    targets = [
        target(CLUSTER_ARN, resource_for_arn(CLUSTER_ARN, region=REGION, session=rds.session())),
        target(member_arn, resource_for_arn(member_arn, region=REGION, session=rds.session())),
    ]

    _deleter(session, clock).delete(targets)

    assert [t.state for t in targets] == [DeletionState.DELETED, DeletionState.IN_PROGRESS]
    assert rds.client.delete_db_instance.call_count == 2
    rds.client.delete_db_cluster.assert_called_once_with(DBClusterIdentifier=CLUSTER_ID, SkipFinalSnapshot=True)


def test_cluster_being_deleted_is_in_progress(session, clock, rds) -> None:
    """A cluster already ``deleting`` isn't deleted again, nor are its members."""
    rds.add_cluster(CLUSTER_ID, members=["pmm-aurora-1"], status="deleting")
    targets = [target(CLUSTER_ARN, resource_for_arn(CLUSTER_ARN, region=REGION, session=rds.session()))]

    _deleter(session, clock).delete(targets)

    assert targets[0].state is DeletionState.IN_PROGRESS
    rds.client.delete_db_instance.assert_not_called()
    rds.client.delete_db_cluster.assert_not_called()


def test_protected_cluster_fails_and_its_members_are_kept(session, clock, rds) -> None:
    """A cluster with deletion protection on fails; neither it nor its member instances are deleted."""
    rds.add_cluster(CLUSTER_ID, members=["pmm-aurora-1"], protected=True)
    cluster = resource_for_arn(CLUSTER_ARN, region=REGION, session=rds.session())
    targets = [target(CLUSTER_ARN, cluster)]

    _deleter(session, clock, max_wait=0).delete(targets)

    assert targets[0].state is DeletionState.FAILED
    assert targets[0].last_error.startswith(f"RDS DB cluster {CLUSTER_ID} has deletion protection on")
    rds.client.delete_db_instance.assert_not_called()
    rds.client.delete_db_cluster.assert_not_called()
    with pytest.raises(IHDeletionProtected):
        cluster.delete()


def test_cluster_gone_counts_as_gone(session, clock, rds) -> None:
    """A cluster RDS no longer knows is already gone, and its delete() is a no-op."""
    cluster = resource_for_arn(CLUSTER_ARN, region=REGION, session=rds.session())
    targets = [target(CLUSTER_ARN, cluster)]

    _deleter(session, clock).delete(targets)

    assert targets[0].state is DeletionState.GONE
    assert not cluster.deleting
    cluster.delete()
    rds.client.delete_db_cluster.assert_not_called()
