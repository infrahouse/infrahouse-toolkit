"""Tests for :class:`infrahouse_toolkit.aws.resource_discovery.AutoScalingGroupFinder`."""

from typing import Dict, List
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from infrahouse_toolkit.aws.resource_discovery import AutoScalingGroupFinder

ARN_PREFIX = "arn:aws:autoscaling:us-east-1:123456789012:autoScalingGroup:11111111-2222-3333-4444-555555555555"


def _group(name: str, tags: Dict[str, str]) -> Dict:
    return {
        "AutoScalingGroupName": name,
        "AutoScalingGroupARN": f"{ARN_PREFIX}:autoScalingGroupName/{name}",
        "Tags": [
            {
                "ResourceId": name,
                "ResourceType": "auto-scaling-group",
                "Key": key,
                "Value": value,
                "PropagateAtLaunch": True,
            }
            for key, value in tags.items()
        ],
    }


def _finder(pages: List[List[Dict]]) -> (AutoScalingGroupFinder, MagicMock):
    """A finder whose autoscaling client returns *pages* of groups, and the paginator's ``paginate`` mock."""
    session = MagicMock()
    paginate = session.client.return_value.get_paginator.return_value.paginate
    paginate.return_value = [{"AutoScalingGroups": groups} for groups in pages]
    return AutoScalingGroupFinder(session), paginate


def test_find_returns_matching_group() -> None:
    """A group carrying the tag is returned in the shape of the other finders: arn, tags, exists."""
    finder, _ = _finder([[_group("pmm", {"created_by": "infrahouse/terraform-aws-pmm-ecs", "Name": "pmm"})]])

    assert finder.find([{"key": "created_by", "value": "infrahouse/terraform-aws-pmm-ecs"}]) == [
        {
            "arn": f"{ARN_PREFIX}:autoScalingGroupName/pmm",
            "tags": {"created_by": "infrahouse/terraform-aws-pmm-ecs", "Name": "pmm"},
            "exists": True,
        }
    ]


@pytest.mark.parametrize(
    "tag_filters, expected_filters",
    [
        # key=value filters become tag:<key> filters.
        (
            [{"key": "created_by", "value": "a"}, {"key": "environment", "value": "dev"}],
            [{"Name": "tag:created_by", "Values": ["a"]}, {"Name": "tag:environment", "Values": ["dev"]}],
        ),
        # Key-only filters become one tag-key filter.
        (
            [{"key": "created_by"}, {"key": "environment"}],
            [{"Name": "tag-key", "Values": ["created_by", "environment"]}],
        ),
        # Mixed.
        (
            [{"key": "created_by", "value": "a"}, {"key": "environment"}],
            [{"Name": "tag:created_by", "Values": ["a"]}, {"Name": "tag-key", "Values": ["environment"]}],
        ),
        # The same key twice: one filter with both values, never the same filter name twice.
        (
            [{"key": "created_by", "value": "a"}, {"key": "created_by", "value": "b"}],
            [{"Name": "tag:created_by", "Values": ["a", "b"]}],
        ),
    ],
)
def test_find_filters_server_side(tag_filters: List[Dict], expected_filters: List[Dict]) -> None:
    """The tag filters are sent to describe_auto_scaling_groups, one filter per name."""
    finder, paginate = _finder([[]])

    finder.find(tag_filters)

    paginate.assert_called_once_with(Filters=expected_filters)


def test_find_ands_all_filters() -> None:
    """
    Values of one server-side filter are ORed, so all filters are checked again on the results: a group must carry
    every key of a key-only filter, and match every key=value filter.
    """
    finder, _ = _finder(
        [
            [
                _group("both-keys", {"created_by": "x", "environment": "dev"}),
                _group("one-key", {"created_by": "x"}),
                _group("other-value", {"created_by": "y", "environment": "dev"}),
            ]
        ]
    )

    found = finder.find([{"key": "created_by", "value": "x"}, {"key": "environment"}])

    assert [group["arn"] for group in found] == [f"{ARN_PREFIX}:autoScalingGroupName/both-keys"]


def test_find_same_key_two_values_matches_nothing() -> None:
    """Two values for one key can't both match, although the server-side filter returns groups with either."""
    finder, _ = _finder([[_group("a", {"created_by": "a"}), _group("b", {"created_by": "b"})]])

    assert not finder.find([{"key": "created_by", "value": "a"}, {"key": "created_by", "value": "b"}])


def test_find_reads_all_pages() -> None:
    """Groups on every page are returned."""
    finder, _ = _finder([[_group("first", {"team": "x"})], [_group("second", {"team": "x"})]])

    found = finder.find([{"key": "team", "value": "x"}])

    assert [group["arn"] for group in found] == [
        f"{ARN_PREFIX}:autoScalingGroupName/first",
        f"{ARN_PREFIX}:autoScalingGroupName/second",
    ]


def test_find_without_filters_sends_none() -> None:
    """With no tag filters no Filters are sent, and every group matches."""
    finder, paginate = _finder([[_group("any", {})]])

    assert len(finder.find([])) == 1
    paginate.assert_called_once_with()


def test_find_raises_aws_errors() -> None:
    """An AWS error, e.g. missing permissions, is raised, not hidden as "no groups"."""
    session = MagicMock()
    session.client.return_value.get_paginator.return_value.paginate.side_effect = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "not authorized"}}, "DescribeAutoScalingGroups"
    )

    with pytest.raises(ClientError):
        AutoScalingGroupFinder(session).find([{"key": "team", "value": "x"}])
