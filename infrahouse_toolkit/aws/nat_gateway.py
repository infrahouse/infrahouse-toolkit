"""EC2 NAT gateway wrapper for ``ih-aws resources delete``."""

from botocore.exceptions import ClientError
from infrahouse_core.aws.nat_gateway import NATGateway


class NATGatewayWithState(NATGateway):
    """
    A NAT gateway whose :attr:`exists` stays ``True`` while its state is ``deleting``.

    infrahouse-core's :class:`~infrahouse_core.aws.NATGateway` treats ``deleting`` as gone, which makes discovery
    report a gateway still being deleted as already gone and leaves its dependents (elastic IP, internet gateway,
    subnet, route table, VPC) to fail without waiting for it.
    """

    @property
    def exists(self) -> bool:
        """Return ``True`` while the NAT gateway is not ``deleted`` (including ``deleting``)."""
        try:
            response = self._client.describe_nat_gateways(NatGatewayIds=[self._resource_id])
            gateways = response.get("NatGateways", [])
            if not gateways:
                return False
            return gateways[0].get("State", "") != "deleted"
        except ClientError as err:
            if err.response["Error"]["Code"] == "NatGatewayNotFound":
                return False
            raise
