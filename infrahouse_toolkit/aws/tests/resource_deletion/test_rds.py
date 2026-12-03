"""
Tests for deleting RDS DB instances and clusters with :class:`~infrahouse_toolkit.aws.resource_deletion.ResourceDeleter`.

The instance and the cluster are the toolkit's ``RDSInstanceWithProtectionCheck`` and
``RDSClusterWithProtectionCheck``, as ``resource_for_arn()`` builds them, over the fake RDS API of ``conftest``: a
delete puts the instance or cluster in ``deleting``, and ``FakeRDS.settle()`` finishes it, as time between passes
does.
"""

from typing import List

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
    FakeRDS,
    client_error,
    resource,
    target,
)

INSTANCE_ID = "pytest-postgres-942b4991"
INSTANCE_ARN = f"arn:aws:rds:{REGION}:{ACCOUNT}:db:{INSTANCE_ID}"
CLUSTER_ID = "pmm-aurora"
CLUSTER_ARN = f"arn:aws:rds:{REGION}:{ACCOUNT}:cluster:{CLUSTER_ID}"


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


def test_members_of_a_protected_cluster_are_kept(session, clock, rds) -> None:
    """
    An Aurora cluster with deletion protection on and its tagged member are both in the run.  AWS would delete the
    member (Aurora's protection is the cluster's): both fail for good, and no instance is deleted.
    """
    rds.add_cluster(CLUSTER_ID, members=["pmm-aurora-1"], protected=True)
    member_arn = f"arn:aws:rds:{REGION}:{ACCOUNT}:db:pmm-aurora-1"
    targets = [
        target(CLUSTER_ARN, resource_for_arn(CLUSTER_ARN, region=REGION, session=rds.session())),
        target(member_arn, resource_for_arn(member_arn, region=REGION, session=rds.session())),
    ]

    _deleter(session, clock).delete(targets)

    assert [t.state for t in targets] == [DeletionState.FAILED, DeletionState.FAILED]
    assert all(t.permanent_reason for t in targets)
    assert targets[1].last_error == (
        f"RDS DB instance pmm-aurora-1 is in RDS DB cluster {CLUSTER_ID}, which has deletion protection on: turn it "
        "off to delete it.  ih-aws resources delete doesn't change it."
    )
    rds.client.delete_db_instance.assert_not_called()
    rds.client.delete_db_cluster.assert_not_called()
    assert clock.sleeps == []


def test_member_of_an_unprotected_cluster_is_deleted(session, clock, rds) -> None:
    """An Aurora instance whose cluster has deletion protection off is deleted."""
    rds.add_cluster(CLUSTER_ID, members=["pmm-aurora-1"])
    member_arn = f"arn:aws:rds:{REGION}:{ACCOUNT}:db:pmm-aurora-1"
    targets = [target(member_arn, resource_for_arn(member_arn, region=REGION, session=rds.session()))]

    _deleter(session, clock).delete(targets)

    assert targets[0].state is DeletionState.DELETED
    rds.client.delete_db_instance.assert_called_once_with(DBInstanceIdentifier="pmm-aurora-1", SkipFinalSnapshot=True)


def test_member_whose_cluster_cant_be_described_isnt_deleted(rds) -> None:
    """If the cluster can't be described, whether it is protected isn't known: the error is raised."""
    rds.add_cluster(CLUSTER_ID, members=["pmm-aurora-1"])
    rds.client.describe_db_clusters.side_effect = client_error("AccessDenied", "denied", "DescribeDBClusters")
    member = resource_for_arn(f"arn:aws:rds:{REGION}:{ACCOUNT}:db:pmm-aurora-1", region=REGION, session=rds.session())

    with pytest.raises(ClientError):
        member.delete()
    rds.client.delete_db_instance.assert_not_called()


def test_cluster_gone_counts_as_gone(session, clock, rds) -> None:
    """A cluster RDS no longer knows is already gone, and its delete() is a no-op."""
    cluster = resource_for_arn(CLUSTER_ARN, region=REGION, session=rds.session())
    targets = [target(CLUSTER_ARN, cluster)]

    _deleter(session, clock).delete(targets)

    assert targets[0].state is DeletionState.GONE
    assert not cluster.deleting
    cluster.delete()
    rds.client.delete_db_cluster.assert_not_called()
