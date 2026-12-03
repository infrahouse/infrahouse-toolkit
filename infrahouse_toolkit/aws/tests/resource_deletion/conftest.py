"""
Fixtures for the resource deletion tests: a clock that only sleeps move, a session of mocked clients, and a fake RDS
API.
"""

from typing import Dict, List, Optional, Sequence
from unittest.mock import MagicMock

import botocore.session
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
    """
    The session's clients, by service.  No instance is left to terminate, no network interface is found, no group
    is being deleted, and there is no RDS DB instance.
    """
    ec2 = MagicMock()
    ec2.get_paginator.return_value.paginate.return_value = [{"Reservations": []}]
    ec2.describe_network_interfaces.return_value = {"NetworkInterfaces": []}
    autoscaling = MagicMock()
    autoscaling.describe_auto_scaling_groups.return_value = {"AutoScalingGroups": []}
    cloudfront = MagicMock()
    cloudfront.get_distribution.return_value = {"Distribution": {"Status": "Deployed"}}
    rds = MagicMock()
    rds.get_paginator.return_value.paginate.return_value = [{"DBInstances": []}]
    return {"ec2": ec2, "autoscaling": autoscaling, "cloudfront": cloudfront, "rds": rds}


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


def ecs_error(shape: str, message: str, operation: str) -> ClientError:
    """A ``ClientError`` with the code botocore's ECS model gives the error *shape*."""
    model = botocore.session.get_session().get_service_model("ecs").shape_for(shape)
    code = model.metadata.get("error", {}).get("code", model.name)
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


def rds_error(shape: str, message: str, operation: str) -> ClientError:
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
        self.client.get_paginator.side_effect = self._get_paginator

    def add_cluster(self, cluster_id: str, members: List[str], status: str = "available", protected: bool = False):
        """Add a cluster and its member instances."""
        self.clusters[cluster_id] = {"Status": status, "DeletionProtection": protected, "Members": members}
        for member in members:
            self.add_instance(member, cluster_id=cluster_id)

    def add_instance(  # pylint: disable=too-many-arguments
        self,
        instance_id: str,
        status: str = "available",
        protected: bool = False,
        cluster_id: Optional[str] = None,
        security_groups: Sequence[str] = (),
    ):
        """Add an instance, in the VPC security groups *security_groups*."""
        self.instances[instance_id] = {
            "DBInstanceStatus": status,
            "DeletionProtection": protected,
            "VpcSecurityGroups": [{"VpcSecurityGroupId": group, "Status": "active"} for group in security_groups],
        }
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
            raise rds_error("InvalidDBInstanceStateFault", "Instance is already being deleted.", "DeleteDBInstance")
        if instance["DBInstanceStatus"] != "available":
            raise rds_error(
                "InvalidDBInstanceStateFault",
                f"Instance {DBInstanceIdentifier} is not in available state.",
                "DeleteDBInstance",
            )
        instance["DBInstanceStatus"] = "deleting"

    def _get_paginator(self, operation: str) -> MagicMock:
        """DescribeDBInstances' paginator: one page with every instance, as FailureTriage reads it."""
        assert operation == "describe_db_instances"
        paginator = MagicMock()
        paginator.paginate.side_effect = lambda: [
            {"DBInstances": [{"DBInstanceIdentifier": k, **v} for k, v in self.instances.items()]}
        ]
        return paginator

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
            raise rds_error("DBClusterNotFoundFault", f"DBCluster {cluster_id} not found.", operation)
        return self.clusters[cluster_id]

    def _instance(self, instance_id: str, operation: str) -> dict:
        if instance_id not in self.instances:
            raise rds_error("DBInstanceNotFoundFault", f"DBInstance {instance_id} not found.", operation)
        return self.instances[instance_id]
