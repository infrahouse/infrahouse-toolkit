"""
Tests for ``ih-ec2 list``: the CLI against moto.
"""

from typing import Tuple

import boto3
import pytest
from click.testing import CliRunner

from infrahouse_toolkit.cli.ih_aws.tests.moto_asg import REGION
from infrahouse_toolkit.cli.ih_ec2 import ih_ec2

INSTANCE_NAME = "named"


@pytest.fixture(name="instance_ids")
def _instance_ids(aws: None) -> Tuple[str, str]:  # pylint: disable=unused-argument
    """
    Two running instances in moto: one without a ``Name`` tag, and one named ``INSTANCE_NAME``.

    :param aws: The ``aws`` fixture: moto is active while it lasts.
    :return: The unnamed instance's id, then the named instance's id.
    """
    ec2 = boto3.client("ec2", region_name=REGION)
    image_id = ec2.describe_images(Owners=["amazon"])["Images"][0]["ImageId"]
    unnamed = ec2.run_instances(ImageId=image_id, InstanceType="t3.micro", MinCount=1, MaxCount=1)
    named = ec2.run_instances(
        ImageId=image_id,
        InstanceType="t3.micro",
        MinCount=1,
        MaxCount=1,
        TagSpecifications=[{"ResourceType": "instance", "Tags": [{"Key": "Name", "Value": INSTANCE_NAME}]}],
    )
    return unnamed["Instances"][0]["InstanceId"], named["Instances"][0]["InstanceId"]


def test_named_and_unnamed_instances(instance_ids: Tuple[str, str]) -> None:
    """
    A region with a named and an unnamed instance lists both. The unnamed instance's Name cell is empty, and its row
    comes first.

    ``catch_exceptions=False``, so that a crash fails the test with its own exception, not with the exit code.

    :param instance_ids: The unnamed instance's id, then the named instance's id.
    """
    unnamed, named = instance_ids

    cli = CliRunner().invoke(ih_ec2, ["list"], catch_exceptions=False)

    assert cli.exit_code == 0, cli.output
    assert unnamed in cli.stdout
    assert named in cli.stdout
    # The table's rows, the header included, as lists of cells. Borders start with "+", rows with "|".
    header, *rows = [
        [cell.strip() for cell in line.split("|")[1:-1]] for line in cli.stdout.splitlines() if line.startswith("|")
    ]
    names = {row[header.index("InstanceId")]: row[header.index("Name")] for row in rows}
    assert names == {unnamed: "", named: INSTANCE_NAME}
    assert list(names) == [unnamed, named]
