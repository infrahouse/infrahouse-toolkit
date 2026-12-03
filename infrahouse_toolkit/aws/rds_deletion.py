"""
The RDS DB instances and clusters ``ih-aws resources delete`` deletes.

infrahouse-core's :class:`~infrahouse_core.aws.RDSInstance` and :class:`~infrahouse_core.aws.RDSCluster` delete
without a final snapshot.  Their subclasses here add what the deleter needs:

- ``deleting``: RDS takes minutes to delete an instance or a cluster, and its network interfaces hold its security
  groups until it's gone.  While its status is ``deleting``, its deletion is in progress, not to be asked for again.
- ``delete()`` refuses a resource with deletion protection on, with
  :class:`~infrahouse_toolkit.aws.exceptions.IHDeletionProtected`, without changing it.  For an Aurora instance the
  protection is the cluster's: AWS deletes the instances of a protected cluster, the last one included, so an
  instance in a protected cluster is refused too.
"""

from logging import getLogger
from typing import Dict, Optional

from botocore.exceptions import ClientError
from infrahouse_core.aws import RDSCluster, RDSDBSubnetGroup, RDSInstance

from infrahouse_toolkit.aws.exceptions import IHDeletionProtected

LOG = getLogger(__name__)

# The status of an RDS DB instance or cluster that is being deleted.
DELETING_STATUS = "deleting"


class RDSInstanceWithProtectionCheck(RDSInstance):
    """
    An RDS DB instance that tells whether it is being deleted, and that ``delete()`` doesn't delete while its
    deletion protection is on, or, for an instance in a DB cluster (Aurora), while the cluster's is.

    :param db_instance_id: DB instance identifier, the part after ``db:`` in its ARN.
    :param region: AWS region.
    :param role_arn: IAM role ARN for cross-account access.
    :param session: Pre-configured ``boto3.Session``.
    """

    # --- Public properties ---

    @property
    def deleting(self) -> bool:
        """
        Whether RDS is deleting the instance: its ``DBInstanceStatus`` is ``deleting``.  ``False`` if it doesn't
        exist.

        :raises ClientError: If the instance can't be described.
        """
        description = self._description()
        return description is not None and description.get("DBInstanceStatus") == DELETING_STATUS

    # --- Public methods ---

    def delete(self) -> None:
        """
        Delete the instance without a final snapshot, unless its deletion protection is on, or its DB cluster's.

        Does nothing if the instance doesn't exist or is already being deleted.

        :raises IHDeletionProtected: If deletion protection is on, the instance's or its cluster's.  It is left on.
        :raises ClientError: On AWS API errors, the cluster's lookup included.
        """
        description = self._description()
        if description is None:
            LOG.info("RDS instance %s does not exist.", self.db_instance_id)
            return
        if description.get("DBInstanceStatus") == DELETING_STATUS:
            LOG.info("RDS instance %s is already being deleted.", self.db_instance_id)
            return
        if description.get("DeletionProtection"):
            raise IHDeletionProtected("RDS DB instance", self.db_instance_id)
        cluster_id = description.get("DBClusterIdentifier")
        if cluster_id and self._cluster_protected(cluster_id):
            raise IHDeletionProtected(
                "RDS DB instance", self.db_instance_id, protected_by=f"RDS DB cluster {cluster_id}"
            )
        super().delete()

    # --- Private methods ---

    def _cluster_protected(self, cluster_id: str) -> bool:
        """Whether the DB cluster has deletion protection on; ``False`` if it doesn't exist."""
        try:
            clusters = self._client.describe_db_clusters(DBClusterIdentifier=cluster_id).get("DBClusters", [])
        except ClientError as err:
            if err.response["Error"]["Code"] == "DBClusterNotFoundFault":
                return False
            raise
        return any(cluster.get("DeletionProtection") for cluster in clusters)

    def _description(self) -> Optional[dict]:
        """The instance as ``DescribeDBInstances`` gives it; ``None`` if it doesn't exist."""
        try:
            instances = self._client.describe_db_instances(DBInstanceIdentifier=self.db_instance_id).get(
                "DBInstances", []
            )
        except ClientError as err:
            if err.response["Error"]["Code"] == "DBInstanceNotFound":
                return None
            raise
        return instances[0] if instances else None


class RDSClusterWithProtectionCheck(RDSCluster):
    """
    An RDS DB cluster that tells whether it is being deleted, and that ``delete()`` doesn't delete, nor delete the
    member instances of, while its deletion protection is on.

    :param db_cluster_id: DB cluster identifier, the part after ``cluster:`` in its ARN.
    :param region: AWS region.
    :param role_arn: IAM role ARN for cross-account access.
    :param session: Pre-configured ``boto3.Session``.
    """

    # --- Public properties ---

    @property
    def deleting(self) -> bool:
        """
        Whether RDS is deleting the cluster: its ``Status`` is ``deleting``.  ``False`` if it doesn't exist.

        :raises ClientError: If the cluster can't be described.
        """
        description = self._description()
        return description is not None and description.get("Status") == DELETING_STATUS

    # --- Public methods ---

    def delete(self) -> None:
        """
        Delete the cluster's member instances, then the cluster, without final snapshots, unless the cluster's
        deletion protection is on: then nothing is deleted.

        Does nothing if the cluster doesn't exist or is already being deleted.

        :raises IHDeletionProtected: If deletion protection is on.  It is left on.
        :raises ClientError: On AWS API errors.
        """
        description = self._description()
        if description is None:
            LOG.info("RDS cluster %s does not exist.", self.db_cluster_id)
            return
        if description.get("Status") == DELETING_STATUS:
            LOG.info("RDS cluster %s is already being deleted.", self.db_cluster_id)
            return
        if description.get("DeletionProtection"):
            raise IHDeletionProtected("RDS DB cluster", self.db_cluster_id)
        super().delete()

    # --- Private methods ---

    def _description(self) -> Optional[dict]:
        """The cluster as ``DescribeDBClusters`` gives it; ``None`` if it doesn't exist."""
        try:
            clusters = self._client.describe_db_clusters(DBClusterIdentifier=self.db_cluster_id).get("DBClusters", [])
        except ClientError as err:
            if err.response["Error"]["Code"] == "DBClusterNotFoundFault":
                return None
            raise
        return clusters[0] if clusters else None


# The class of each RDS resource type, as parse_arn() gives it from ``...:db:<id>``, ``...:cluster:<id>`` and
# ``...:subgrp:<name>``.  Each takes the identifier or the name after the type.
RDS_RESOURCE_CLASSES: Dict[str, type] = {
    "db": RDSInstanceWithProtectionCheck,
    "cluster": RDSClusterWithProtectionCheck,
    "subgrp": RDSDBSubnetGroup,
}
