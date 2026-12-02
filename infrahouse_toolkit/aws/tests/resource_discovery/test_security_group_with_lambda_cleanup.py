"""Tests for :class:`infrahouse_toolkit.aws.resource_discovery.SecurityGroupWithLambdaCleanup`."""

from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError
from infrahouse_core.aws.exceptions import IHSecurityGroupInUse

from infrahouse_toolkit.aws.resource_discovery import SecurityGroupWithLambdaCleanup

GROUP_ID = "sg-0abcdef1234567890"
LAMBDA_ENI = {
    "NetworkInterfaceId": "eni-0aaaaaaaaaaaaaaaa",
    "Status": "available",
    "InterfaceType": "lambda",
    "Description": "AWS Lambda VPC ENI-my-function",
}
INSTANCE_ENI = {
    "NetworkInterfaceId": "eni-0bbbbbbbbbbbbbbbb",
    "Status": "in-use",
    "InterfaceType": "interface",
    "Description": "",
    "Attachment": {"AttachmentId": "eni-attach-0123456789abcdef0", "InstanceId": "i-0123456789abcdef0"},
}


def _dependency_violation() -> ClientError:
    # EC2 doesn't model its errors in botocore; the code is from the EC2 API reference.
    return ClientError(
        {"Error": {"Code": "DependencyViolation", "Message": f"resource {GROUP_ID} has a dependent object"}},
        "DeleteSecurityGroup",
    )


def _security_group(client: MagicMock) -> SecurityGroupWithLambdaCleanup:
    session = MagicMock()
    session.client.return_value = client
    return SecurityGroupWithLambdaCleanup(GROUP_ID, region="us-east-1", session=session)


def _ec2_client(interfaces: list) -> MagicMock:
    client = MagicMock()

    def _paginate(**kwargs):
        if kwargs["Filters"][0]["Name"] == "group-id":
            return [{"NetworkInterfaces": interfaces}]
        return [{"SecurityGroups": []}]

    client.get_paginator.return_value.paginate.side_effect = _paginate
    return client


def test_delete_removes_orphaned_lambda_interfaces_and_tries_again() -> None:
    """A plain delete() removes the interfaces a deleted Lambda left behind, then deletes the group."""
    client = _ec2_client([LAMBDA_ENI])
    client.delete_security_group.side_effect = [_dependency_violation(), {}]

    _security_group(client).delete()

    client.delete_network_interface.assert_called_once_with(NetworkInterfaceId="eni-0aaaaaaaaaaaaaaaa")
    assert client.delete_security_group.call_count == 2


def test_delete_in_use_names_the_interfaces() -> None:
    """An interface of a live instance is left alone, and the error message names it."""
    client = _ec2_client([INSTANCE_ENI])
    client.delete_security_group.side_effect = _dependency_violation()

    with pytest.raises(IHSecurityGroupInUse) as exc_info:
        _security_group(client).delete()

    client.delete_network_interface.assert_not_called()
    message = exc_info.value.response["Error"]["Message"]
    assert "eni-0bbbbbbbbbbbbbbbb" in message
    assert "instance i-0123456789abcdef0" in message


def test_delete_cleanup_can_be_turned_off() -> None:
    """remove_orphaned_lambda_enis=False keeps infrahouse-core's behaviour: no interface is deleted."""
    client = _ec2_client([LAMBDA_ENI])
    client.delete_security_group.side_effect = _dependency_violation()

    with pytest.raises(IHSecurityGroupInUse):
        _security_group(client).delete(remove_orphaned_lambda_enis=False)

    client.delete_network_interface.assert_not_called()
