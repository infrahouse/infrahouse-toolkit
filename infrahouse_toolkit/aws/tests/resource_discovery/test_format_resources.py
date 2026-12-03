"""Tests for the ``ih-aws resources list`` formatters in :mod:`infrahouse_toolkit.aws.resource_listing`."""

import json
from typing import Dict, List

from infrahouse_toolkit.aws.resource_listing import (
    NOT_CHECKED_NOTE,
    format_resources_arns,
    format_resources_json,
    format_resources_table,
)

INSTANCE_ARN = "arn:aws:ec2:us-east-1:123456789012:instance/i-0abcdef1234567890"
GONE_ARN = "arn:aws:ec2:us-east-1:123456789012:instance/i-0fedcba9876543210"
REDSHIFT_ARN = "arn:aws:redshift:us-east-1:123456789012:cluster:my-cluster"
TAGS = {"created_by": "infrahouse/terraform-aws-registry"}


def _resources() -> List[Dict]:
    return [
        {"arn": REDSHIFT_ARN, "tags": TAGS, "exists": True, "has_resource_class": False},
        {"arn": INSTANCE_ARN, "tags": TAGS, "exists": True, "has_resource_class": True},
        {"arn": GONE_ARN, "tags": TAGS, "exists": False, "has_resource_class": True},
    ]


def test_table_lists_resources_without_class_under_their_own_heading() -> None:
    """Resources no class can check come after the others, under a heading that says they may already be gone."""
    output = format_resources_table(_resources(), show_tags=False)

    checked, _, not_checked = output.partition("\n\nNot checked (1): no resource class to check whether they exist.\n")
    assert INSTANCE_ARN in checked
    assert REDSHIFT_ARN not in checked
    assert not_checked.startswith(f"{NOT_CHECKED_NOTE}\n")
    assert REDSHIFT_ARN in not_checked
    assert INSTANCE_ARN not in not_checked
    assert GONE_ARN not in output


def test_table_with_only_resources_without_class() -> None:
    """With nothing else to list, the output is the heading and the resources no class can check."""
    output = format_resources_table(_resources()[:1], show_tags=True)

    assert output.startswith(f"Not checked (1): no resource class to check whether they exist.\n{NOT_CHECKED_NOTE}\n")
    assert REDSHIFT_ARN in output
    assert '"created_by": "infrahouse/terraform-aws-registry"' in output


def test_table_without_resources_without_class_has_no_heading() -> None:
    """Without resources no class can check, the table is as before: no heading."""
    output = format_resources_table(_resources()[1:], show_tags=False)

    assert INSTANCE_ARN in output
    assert "Not checked" not in output


def test_table_without_resources() -> None:
    """Nothing that exists: say so."""
    assert format_resources_table(_resources()[2:]) == "No resources found."


def test_table_treats_a_resource_without_the_mark_as_checked() -> None:
    """A resource dict without ``has_resource_class``, from another finder, is listed with the checked ones."""
    output = format_resources_table([{"arn": INSTANCE_ARN, "tags": TAGS, "exists": True}], show_tags=False)

    assert INSTANCE_ARN in output
    assert "Not checked" not in output


def test_json_marks_resources_without_class() -> None:
    """JSON keeps every resource that may exist, each with whether a class checked it."""
    assert json.loads(format_resources_json(_resources())) == _resources()[:2]


def test_arns_lists_every_resource_that_may_exist() -> None:
    """The bare ARN list, for scripts, has the resources no class can check too: they may exist."""
    assert format_resources_arns(_resources()).splitlines() == [REDSHIFT_ARN, INSTANCE_ARN]
