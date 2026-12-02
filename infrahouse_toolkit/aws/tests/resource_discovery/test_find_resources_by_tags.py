"""Tests for :func:`infrahouse_toolkit.aws.resource_discovery.find_resources_by_tags`."""

from typing import Dict, List
from unittest.mock import MagicMock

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
    assert {"arn": ASG_ARN, "tags": TAGS, "exists": True} in resources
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

    assert resources == [{"arn": LISTENER_RULE_ARN, "tags": TAGS, "exists": True}]
