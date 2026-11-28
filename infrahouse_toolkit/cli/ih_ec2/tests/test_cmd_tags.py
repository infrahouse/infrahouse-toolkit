"""
Contract tests for ``ih-ec2 tags``: the CLI, through infrahouse-core, against moto.

The GitHub runners' lifecycle heartbeater finds its autoscaling group with
``ih-ec2 tags | jq -r '."aws:autoscaling:groupName"'``, so stdout must be the instance's tags as one JSON object,
and nothing else.
"""

import json
from typing import Dict
from unittest import mock

import boto3
from click.testing import CliRunner, Result

from infrahouse_toolkit.cli.ih_aws.tests.moto_asg import REGION
from infrahouse_toolkit.cli.ih_ec2 import ih_ec2

# Well-formed, but no such instance exists in moto.
UNKNOWN_INSTANCE_ID = "i-0123456789abcdef0"


def test_local_instance(asg):
    """Without an instance id, stdout is the local instance's tags, with its autoscaling group's name."""
    local, other = asg.instance_ids
    _tag(local, "Name", "local")
    _tag(other, "Name", "other")

    with mock.patch("infrahouse_core.aws.ec2_instance.ec2_metadata") as metadata:
        metadata.instance_id = local
        cli = _tags()

    assert cli.exit_code == 0, cli.output
    tags = json.loads(cli.stdout)
    assert tags == _moto_tags(local)
    assert tags["Name"] == "local"
    assert tags["aws:autoscaling:groupName"] == asg.name


def test_explicit_instance(asg):
    """With an instance id, stdout is that instance's tags, not the local instance's."""
    local, other = asg.instance_ids
    _tag(local, "Name", "local")
    _tag(other, "Name", "other")

    with mock.patch("infrahouse_core.aws.ec2_instance.ec2_metadata") as metadata:
        metadata.instance_id = local
        cli = _tags(other)

    assert cli.exit_code == 0, cli.output
    tags = json.loads(cli.stdout)
    assert tags == _moto_tags(other)
    assert tags["Name"] == "other"
    assert tags["aws:autoscaling:groupName"] == asg.name


def test_unknown_instance(asg):  # pylint: disable=unused-argument
    """An instance that doesn't exist exits non-zero with the AWS error, and prints nothing to stdout."""
    cli = _tags(UNKNOWN_INSTANCE_ID)

    assert cli.exit_code != 0
    assert "InvalidInstanceID.NotFound" in str(cli.exception)
    assert cli.stdout == ""


def _moto_tags(instance_id: str) -> Dict[str, str]:
    """
    :param instance_id: Instance id.
    :return: The instance's tags, as moto records them.
    """
    reservations = boto3.client("ec2", region_name=REGION).describe_instances(InstanceIds=[instance_id])
    return {tag["Key"]: tag["Value"] for tag in reservations["Reservations"][0]["Instances"][0]["Tags"]}


def _tag(instance_id: str, key: str, value: str) -> None:
    """
    Tag an instance in moto.

    :param instance_id: Instance id.
    :param key: Tag key.
    :param value: Tag value.
    """
    boto3.client("ec2", region_name=REGION).create_tags(Resources=[instance_id], Tags=[{"Key": key, "Value": value}])


def _tags(*args: str) -> Result:
    """
    Run ``ih-ec2 tags [args]``.

    :param args: Arguments of ``tags``.
    :return: The CLI result.
    """
    return CliRunner().invoke(ih_ec2, ["tags", *args])
