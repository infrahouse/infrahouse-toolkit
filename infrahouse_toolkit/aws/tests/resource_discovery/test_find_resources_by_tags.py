"""Tests for :func:`infrahouse_toolkit.aws.resource_discovery.find_resources_by_tags`."""

from typing import Dict, List
from unittest.mock import MagicMock

import botocore.session
import pytest
from botocore.exceptions import ClientError

from infrahouse_toolkit.aws.resource_discovery import find_resources_by_tags

ASG_ARN = (
    "arn:aws:autoscaling:us-east-1:123456789012:autoScalingGroup:"
    "11111111-2222-3333-4444-555555555555:autoScalingGroupName/my-asg"
)
INSTANCE_ARN = "arn:aws:ec2:us-east-1:123456789012:instance/i-0abcdef1234567890"
LISTENER_RULE_ARN = (
    "arn:aws:elasticloadbalancing:us-east-1:123456789012:"
    "listener-rule/app/my-lb/50dc6c495c0c9188/f2f7dc8efc522ab2/9683b2d02a6cabee"
)
USER_POOL_ARN = "arn:aws:cognito-idp:us-east-1:123456789012:userpool/us-east-1_CWbduwxZL"
REDSHIFT_ARN = "arn:aws:redshift:us-east-1:123456789012:cluster:my-cluster"
TAGS = {"created_by": "infrahouse/terraform-aws-pmm-ecs"}
TAG_FILTERS = [{"key": "created_by", "value": "infrahouse/terraform-aws-pmm-ecs"}]


class FakeSession:
    """A boto3 session with a mock client per service; the Tagging API and the Auto Scaling API return given ARNs."""

    region_name = "us-east-1"

    def __init__(self, tagging_arns: List[str], asg_arns: List[str]):
        self.clients: Dict[str, MagicMock] = {}
        self._client("iam").get_paginator.return_value.paginate.return_value = [{"Roles": []}]
        self._client("autoscaling").get_paginator.return_value.paginate.return_value = [
            {
                "AutoScalingGroups": [
                    {
                        "AutoScalingGroupARN": arn,
                        "Tags": [{"Key": key, "Value": value} for key, value in TAGS.items()],
                    }
                    for arn in asg_arns
                ]
            }
        ]
        self._client("resourcegroupstaggingapi").get_paginator.return_value.paginate.return_value = [
            {
                "ResourceTagMappingList": [
                    {"ResourceARN": arn, "Tags": [{"Key": key, "Value": value} for key, value in TAGS.items()]}
                    for arn in tagging_arns
                ]
            }
        ]
        self._client("ec2").describe_instances.return_value = {
            "Reservations": [{"Instances": [{"InstanceId": "i-0abcdef1234567890", "State": {"Name": "running"}}]}]
        }

    def client(self, service_name: str, **_kwargs) -> MagicMock:
        """Return the service's mock client."""
        return self._client(service_name)

    def _client(self, service_name: str) -> MagicMock:
        return self.clients.setdefault(service_name, MagicMock())


def _arns(resources: List[Dict]) -> List[str]:
    return [resource["arn"] for resource in resources]


def test_auto_scaling_group_found_although_tagging_api_misses_it() -> None:
    """The Tagging API doesn't return auto scaling groups; the group is found through the Auto Scaling API."""
    session = FakeSession(tagging_arns=[INSTANCE_ARN], asg_arns=[ASG_ARN])

    resources = find_resources_by_tags(session, TAG_FILTERS, verify=False)

    assert sorted(_arns(resources)) == sorted([ASG_ARN, INSTANCE_ARN])
    assert {"arn": ASG_ARN, "tags": TAGS, "exists": True, "has_resource_class": True} in resources
    session.clients["autoscaling"].get_paginator.return_value.paginate.assert_called_once_with(
        Filters=[{"Name": "tag:created_by", "Values": ["infrahouse/terraform-aws-pmm-ecs"]}]
    )


def test_auto_scaling_group_listed_once() -> None:
    """A group both APIs return is listed once."""
    session = FakeSession(tagging_arns=[ASG_ARN, INSTANCE_ARN], asg_arns=[ASG_ARN])

    resources = find_resources_by_tags(session, TAG_FILTERS, verify=False)

    assert sorted(_arns(resources)) == sorted([ASG_ARN, INSTANCE_ARN])


@pytest.mark.parametrize("is_default", [True, False])
def test_default_listener_rule_left_out(is_default: bool) -> None:
    """
    A listener's default rule is deleted with its listener, not on its own, so it isn't listed; other rules are.
    """
    session = FakeSession(tagging_arns=[LISTENER_RULE_ARN], asg_arns=[])
    session.clients["elbv2"] = MagicMock()
    session.clients["elbv2"].describe_rules.return_value = {
        "Rules": [{"RuleArn": LISTENER_RULE_ARN, "IsDefault": is_default}]
    }

    resources = find_resources_by_tags(session, TAG_FILTERS, verify=True)

    assert _arns(resources) == ([] if is_default else [LISTENER_RULE_ARN])


def test_default_listener_rule_listed_without_verify() -> None:
    """--no-verify makes no per-resource calls, so a default rule can't be told apart and is listed."""
    session = FakeSession(tagging_arns=[LISTENER_RULE_ARN], asg_arns=[])

    resources = find_resources_by_tags(session, TAG_FILTERS, verify=False)

    assert _arns(resources) == [LISTENER_RULE_ARN]
    assert "elbv2" not in session.clients


def test_listener_rule_that_cannot_be_described_is_kept() -> None:
    """If describing the rule fails, it's listed: as for other resources, an unverifiable one is assumed to exist."""
    session = FakeSession(tagging_arns=[LISTENER_RULE_ARN], asg_arns=[])
    session.clients["elbv2"] = MagicMock()
    session.clients["elbv2"].describe_rules.side_effect = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "not authorized"}}, "DescribeRules"
    )

    resources = find_resources_by_tags(session, TAG_FILTERS, verify=True)

    assert resources == [{"arn": LISTENER_RULE_ARN, "tags": TAGS, "exists": True, "has_resource_class": True}]


DEFAULT_SG_ARN = "arn:aws:ec2:us-east-1:123456789012:security-group/sg-018c0b27a7691925a"
MAIN_ROUTE_TABLE_ARN = "arn:aws:ec2:us-east-1:123456789012:route-table/rtb-0df112dead1400b10"
DEFAULT_ACL_ARN = "arn:aws:ec2:us-east-1:123456789012:network-acl/acl-0abcdef1234567890"
VPC_ARN = "arn:aws:ec2:us-east-1:123456789012:vpc/vpc-026855e1f21157f1b"


def _vpc_session(group_name: str = "default", main: bool = True, acl_default: bool = True) -> FakeSession:
    """
    A session whose Tagging API returns a VPC, a security group, a route table and a network ACL, as the issue's
    run found them: the group named *group_name*, the route table with or without the main association, the network
    ACL default or not.
    """
    session = FakeSession(tagging_arns=[VPC_ARN, DEFAULT_SG_ARN, MAIN_ROUTE_TABLE_ARN, DEFAULT_ACL_ARN], asg_arns=[])
    ec2 = session.clients["ec2"]
    ec2.describe_security_groups.return_value = {
        "SecurityGroups": [{"GroupId": "sg-018c0b27a7691925a", "GroupName": group_name}]
    }
    associations = [{"SubnetId": "subnet-01948c4b743456cdb", "Main": False}]
    if main:
        associations.append({"Main": True, "RouteTableAssociationId": "rtbassoc-0abcdef1234567890"})
    ec2.describe_route_tables.return_value = {
        "RouteTables": [{"RouteTableId": "rtb-0df112dead1400b10", "Associations": associations}]
    }
    ec2.describe_network_acls.return_value = {
        "NetworkAcls": [{"NetworkAclId": "acl-0abcdef1234567890", "IsDefault": acl_default}]
    }
    return session


def test_vpc_defaults_left_out() -> None:
    """
    The issue's case: a VPC's default security group, its main route table (tagged too) and its default network
    ACL go with the VPC, so they aren't listed, nor attempted on their own.  The VPC is.
    """
    session = _vpc_session()

    resources = find_resources_by_tags(session, TAG_FILTERS, verify=True)

    assert _arns(resources) == [VPC_ARN]
    ec2 = session.clients["ec2"]
    ec2.describe_route_tables.assert_called_with(RouteTableIds=["rtb-0df112dead1400b10"])
    ec2.describe_network_acls.assert_called_with(NetworkAclIds=["acl-0abcdef1234567890"])


def test_vpc_resources_that_arent_defaults_are_listed() -> None:
    """
    A security group not named default, a route table without the main association (one associated with a
    subnet only) and a network ACL that isn't the default are listed.
    """
    session = _vpc_session(group_name="pytest-postgres", main=False, acl_default=False)

    resources = find_resources_by_tags(session, TAG_FILTERS, verify=True)

    assert sorted(_arns(resources)) == sorted([VPC_ARN, DEFAULT_SG_ARN, MAIN_ROUTE_TABLE_ARN, DEFAULT_ACL_ARN])


def test_route_table_without_associations_is_listed() -> None:
    """A route table with no association at all isn't the main one."""
    session = _vpc_session(main=False)
    session.clients["ec2"].describe_route_tables.return_value = {
        "RouteTables": [{"RouteTableId": "rtb-0df112dead1400b10", "Associations": []}]
    }

    resources = find_resources_by_tags(session, TAG_FILTERS, verify=True)

    assert MAIN_ROUTE_TABLE_ARN in _arns(resources)


def test_vpc_default_that_cannot_be_described_is_kept() -> None:
    """If whether a resource is a VPC default can't be told, it's listed, as an unverifiable resource is."""
    session = _vpc_session()
    session.clients["ec2"].describe_network_acls.side_effect = ClientError(
        {"Error": {"Code": "UnauthorizedOperation", "Message": "not authorized"}}, "DescribeNetworkAcls"
    )

    resources = find_resources_by_tags(session, TAG_FILTERS, verify=True)

    assert sorted(_arns(resources)) == sorted([VPC_ARN, DEFAULT_ACL_ARN])


def test_vpc_defaults_listed_without_verify() -> None:
    """--no-verify makes no per-resource calls: VPC defaults are listed."""
    session = _vpc_session()

    resources = find_resources_by_tags(session, TAG_FILTERS, verify=False)

    assert len(resources) == 4
    session.clients["ec2"].describe_security_groups.assert_not_called()
    session.clients["ec2"].describe_route_tables.assert_not_called()
    session.clients["ec2"].describe_network_acls.assert_not_called()


def _cognito_error(shape: str, message: str, operation: str) -> ClientError:
    """A ``ClientError`` with the code botocore's Cognito user pools model gives the error *shape*."""
    model = botocore.session.get_session().get_service_model("cognito-idp").shape_for(shape)
    code = model.metadata.get("error", {}).get("code", model.name)
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


def test_deleted_user_pool_is_found_gone() -> None:
    """
    The issue's case: the Tagging API still returns a user pool that was deleted.  Cognito doesn't know it, so it is
    found gone, not assumed to exist.
    """
    session = FakeSession(tagging_arns=[USER_POOL_ARN], asg_arns=[])
    session.clients["cognito-idp"] = MagicMock()
    session.clients["cognito-idp"].describe_user_pool.side_effect = _cognito_error(
        "ResourceNotFoundException", "User pool us-east-1_CWbduwxZL does not exist.", "DescribeUserPool"
    )

    resources = find_resources_by_tags(session, TAG_FILTERS, verify=True)

    assert resources == [{"arn": USER_POOL_ARN, "tags": TAGS, "exists": False, "has_resource_class": True}]
    session.clients["cognito-idp"].describe_user_pool.assert_called_once_with(UserPoolId="us-east-1_CWbduwxZL")


def test_existing_user_pool_is_found() -> None:
    """A user pool Cognito describes exists."""
    session = FakeSession(tagging_arns=[USER_POOL_ARN], asg_arns=[])
    session.clients["cognito-idp"] = MagicMock()
    session.clients["cognito-idp"].describe_user_pool.return_value = {"UserPool": {"Id": "us-east-1_CWbduwxZL"}}

    resources = find_resources_by_tags(session, TAG_FILTERS, verify=True)

    assert resources == [{"arn": USER_POOL_ARN, "tags": TAGS, "exists": True, "has_resource_class": True}]


@pytest.mark.parametrize("verify", [True, False])
def test_resource_without_class_is_marked(verify: bool) -> None:
    """
    A resource no class can check is kept, as possibly existing, and marked as having no resource class, with or
    without --no-verify; the others are marked as having one.
    """
    session = FakeSession(tagging_arns=[REDSHIFT_ARN, INSTANCE_ARN], asg_arns=[ASG_ARN])

    resources = find_resources_by_tags(session, TAG_FILTERS, verify=verify)

    assert {r["arn"]: (r["exists"], r["has_resource_class"]) for r in resources} == {
        REDSHIFT_ARN: (True, False),
        INSTANCE_ARN: (True, True),
        ASG_ARN: (True, True),
    }
