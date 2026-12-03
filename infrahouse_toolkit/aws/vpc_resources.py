"""
A VPC's resources, as ``ih-aws resources`` finds and deletes them.

:data:`VPC_RESOURCE_CLASSES` gives the infrahouse-core class of each EC2 type of a VPC, and :class:`VPCDefaults` tells
apart what is left to the VPC itself: its default security group, main route table and default network ACL.
"""

from logging import getLogger
from typing import Any, Callable, Dict, Optional

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from infrahouse_core.aws import (
    VPC,
    ElasticIP,
    InternetGateway,
    RouteTable,
    Subnet,
    VPCEndpoint,
    VPCFlowLog,
)

from infrahouse_toolkit.aws.client_config import AWSClientConfig

LOG = getLogger(__name__)

# The class of each EC2 resource type of a VPC, as parse_arn() gives the type.  Each takes the ID in the ARN: an
# elastic IP's is its allocation ID (eipalloc-...).  InternetGateway.delete() detaches the gateway from its VPC first.
# A VPC's default security group, main route table and default network ACL go with the VPC: see VPCDefaults.
VPC_RESOURCE_CLASSES: Dict[str, type] = {
    "vpc": VPC,
    "subnet": Subnet,
    "route-table": RouteTable,
    "internet-gateway": InternetGateway,
    "elastic-ip": ElasticIP,
    "vpc-endpoint": VPCEndpoint,
    "vpc-flow-log": VPCFlowLog,
}


class VPCDefaults:  # pylint: disable=too-few-public-methods
    """
    Tell a VPC's defaults apart: its default security group, its main route table and its default network ACL.

    EC2 doesn't delete them on their own: they go with their VPC.  Deleting the default security group fails with
    ``CannotDelete``, and the main route table with ``DependencyViolation``, however long one waits.  They are told
    apart by EC2's own markers, never by their names or tags: the security group's ``GroupName`` is ``default``
    (EC2 reserves that name for a VPC's default group), the route table has the main association
    (``Associations[].Main``), the network ACL has ``IsDefault``.

    :param session: Authenticated boto3 session.
    """

    def __init__(self, session: boto3.Session):
        self._session = session
        self._clients: Dict[Optional[str], Any] = {}

    def reason(self, arn: str) -> Optional[str]:
        """
        Why a resource is left to its VPC, if it is one of a VPC's defaults.

        :param arn: Amazon Resource Name.
        :return: The reason, e.g. ``a VPC's default security group is deleted with its VPC``.  ``None`` for any
            other resource, and for one that can't be described: as with other checks of discovery, a resource that
            can't be checked is kept.
        """
        # An EC2 ARN: arn:<partition>:ec2:<region>:<account>:<type>/<id>.
        parts = arn.split(":", 5)
        if len(parts) != 6 or parts[0] != "arn" or parts[2] != "ec2":
            return None
        region = parts[3]
        resource_type, _, resource_id = parts[5].partition("/")
        checks: Dict[str, Callable[[Any, str], bool]] = {
            "security-group": self._is_default_security_group,
            "route-table": self._is_main_route_table,
            "network-acl": self._is_default_network_acl,
        }
        names = {
            "security-group": "default security group",
            "route-table": "main route table",
            "network-acl": "default network ACL",
        }
        check = checks.get(resource_type)
        if check is None:
            return None
        try:
            is_default = check(self._client(region or None), resource_id)
        except (ClientError, BotoCoreError) as exc:
            LOG.debug("Error checking whether %s is one of a VPC's defaults: %s", arn, exc)
            return None
        if not is_default:
            return None
        return f"a VPC's {names[resource_type]} is deleted with its VPC"

    def _client(self, region: Optional[str]) -> Any:
        """The EC2 client of *region*, created once."""
        if region not in self._clients:
            self._clients[region] = AWSClientConfig.client("ec2", self._session, region)
        return self._clients[region]

    @staticmethod
    def _is_default_network_acl(client: Any, network_acl_id: str) -> bool:
        """Whether the network ACL is its VPC's default one: ``IsDefault``."""
        acls = client.describe_network_acls(NetworkAclIds=[network_acl_id]).get("NetworkAcls", [])
        return any(acl.get("IsDefault") for acl in acls)

    @staticmethod
    def _is_default_security_group(client: Any, group_id: str) -> bool:
        """Whether the security group is its VPC's default one: EC2 names only that one ``default``."""
        groups = client.describe_security_groups(GroupIds=[group_id]).get("SecurityGroups", [])
        return any(group.get("GroupName") == "default" for group in groups)

    @staticmethod
    def _is_main_route_table(client: Any, route_table_id: str) -> bool:
        """Whether the route table is its VPC's main one: it has the main association."""
        tables = client.describe_route_tables(RouteTableIds=[route_table_id]).get("RouteTables", [])
        return any(association.get("Main") for table in tables for association in table.get("Associations", []))
