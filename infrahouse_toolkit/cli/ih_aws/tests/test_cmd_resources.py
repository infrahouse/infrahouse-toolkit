"""
Tests for ``ih-aws resources list`` and ``ih-aws resources delete``.

Discovery runs against moto. Deletion tests stand in for the resource classes, to give the errors AWS gives.
"""

import importlib
from unittest import mock

import boto3
from botocore.exceptions import ClientError
from click.testing import CliRunner
from infrahouse_core.aws.exceptions import (
    IHEFSMountTargetsTimeout,
    IHSecurityGroupInUse,
)

from infrahouse_toolkit.cli.ih_aws import ih_aws
from infrahouse_toolkit.cli.ih_aws.tests.moto_asg import REGION, MotoASG

CREATED_BY = "infrahouse/terraform-aws-pmm-ecs"
SG_ARN = "arn:aws:ec2:us-east-1:123456789012:security-group/sg-0abcdef1234567890"
EFS_ARN = "arn:aws:elasticfilesystem:us-east-1:123456789012:file-system/fs-0123456789abcdef0"
ALARM_ARN = "arn:aws:cloudwatch:us-east-1:123456789012:alarm:my-alarm"


def _tag_group(name: str, tags: dict) -> None:
    boto3.client("autoscaling", region_name=REGION).create_or_update_tags(
        Tags=[
            {
                "ResourceId": name,
                "ResourceType": "auto-scaling-group",
                "Key": key,
                "Value": value,
                "PropagateAtLaunch": True,
            }
            for key, value in tags.items()
        ]
    )


def _group_arn(name: str) -> str:
    groups = boto3.client("autoscaling", region_name=REGION).describe_auto_scaling_groups(AutoScalingGroupNames=[name])
    return groups["AutoScalingGroups"][0]["AutoScalingGroupARN"]


def test_list_shows_auto_scaling_group(image_id) -> None:
    """``resources list -t created_by=...`` shows the auto scaling group that carries the tag, and not others."""
    MotoASG(image_id, name="percona-pmm-test", size=1)
    _tag_group("percona-pmm-test", {"created_by": CREATED_BY, "cluster_id": "pmm-test"})
    MotoASG(image_id, name="other", size=1)
    _tag_group("other", {"created_by": "infrahouse/terraform-aws-other"})

    result = CliRunner().invoke(ih_aws, ["resources", "list", "-t", f"created_by={CREATED_BY}", "-o", "arns"])

    assert result.exit_code == 0, result.output
    assert _group_arn("percona-pmm-test") in result.output.splitlines()
    assert _group_arn("other") not in result.output


def test_list_key_only_and_value_filters_are_anded(image_id) -> None:
    """A group is listed only if it matches every filter, key-only filters included."""
    MotoASG(image_id, name="both", size=1)
    _tag_group("both", {"created_by": CREATED_BY, "cluster_id": "pmm-test"})
    MotoASG(image_id, name="one", size=1)
    _tag_group("one", {"created_by": CREATED_BY})

    result = CliRunner().invoke(
        ih_aws, ["resources", "list", "-t", f"created_by={CREATED_BY}", "-t", "cluster_id", "-o", "arns"]
    )

    assert result.exit_code == 0, result.output
    assert _group_arn("both") in result.output.splitlines()
    assert _group_arn("one") not in result.output


def test_delete_security_group_in_use_prints_what_holds_it() -> None:
    """The message of IHSecurityGroupInUse, which names the network interfaces, is what the output shows."""
    message = (
        "Security group sg-0abcdef1234567890 is in use by 1 network interface: "
        "eni-0bbbbbbbbbbbbbbbb (in-use, instance i-0123456789abcdef0)."
    )
    in_use = IHSecurityGroupInUse(
        message,
        ClientError({"Error": {"Code": "DependencyViolation", "Message": "has a dependent object"}}, "DeleteSG"),
        group_id="sg-0abcdef1234567890",
    )
    security_group = mock.MagicMock()
    security_group.delete.side_effect = in_use

    result = _delete([SG_ARN], {SG_ARN: security_group})

    assert result.exit_code == 0, result.output
    assert f"FAILED: {message}" in result.output
    assert "has a dependent object" not in result.output
    assert "Deleted 0, failed 1, skipped 0." in result.output


def test_delete_efs_mount_targets_timeout_is_a_failure_and_the_run_goes_on() -> None:
    """An EFS file system whose mount targets don't go is reported as failed; the next resource is still deleted."""
    file_system = mock.MagicMock()
    file_system.delete.side_effect = IHEFSMountTargetsTimeout("Mount targets of fs-0123456789abcdef0 still there")
    alarm = mock.MagicMock()

    result = _delete([EFS_ARN, ALARM_ARN], {EFS_ARN: file_system, ALARM_ARN: alarm})

    assert result.exit_code == 0, result.output
    assert "FAILED: Mount targets of fs-0123456789abcdef0 still there" in result.output
    alarm.delete.assert_called_once_with()
    assert "Deleted 1, failed 1, skipped 0." in result.output


def _delete(arns: list, resources: dict):
    """Run ``resources delete -y`` over *arns*, with ``resource_for_arn`` returning *resources* by ARN."""
    found = [{"arn": arn, "tags": {"created_by": CREATED_BY}, "exists": True} for arn in arns]
    # Patched on the module object: by dotted path, Python 3.10's mock resolves ih_aws.cmd_resources to the click
    # group of that name, not to the package.
    module = importlib.import_module("infrahouse_toolkit.cli.ih_aws.cmd_resources.cmd_delete")
    with mock.patch.object(module, "find_resources_by_tags", return_value=found), mock.patch.object(
        module, "resource_for_arn", side_effect=lambda arn, **_: resources[arn]
    ), mock.patch("infrahouse_toolkit.cli.ih_aws.setup_logging"), mock.patch(
        "infrahouse_toolkit.cli.ih_aws.get_aws_session"
    ):
        return CliRunner().invoke(ih_aws, ["resources", "delete", "-t", f"created_by={CREATED_BY}", "-y"])
