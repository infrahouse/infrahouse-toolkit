"""Fixtures for ``ih-ec2`` tests."""

from importlib import import_module
from unittest import mock

import boto3
import pytest
from moto import mock_aws

from infrahouse_toolkit.cli.ih_aws.tests.moto_asg import REGION, MotoASG


@pytest.fixture(name="aws")
def _aws(monkeypatch):
    """
    Moto, with the region from the environment rather than from ``--aws-region``, as on an instance.

    ``setup_logging()`` is patched out, because it would replace pytest's log handlers. ``ih_ec2`` imports the
    commands ``cmd_list`` and ``cmd_tags`` over their modules' names, so the modules come from ``import_module()``.
    """
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    cmd_list_module = import_module("infrahouse_toolkit.cli.ih_ec2.cmd_list")
    cmd_tags_module = import_module("infrahouse_toolkit.cli.ih_ec2.cmd_tags")
    with (
        mock_aws(),
        mock.patch.object(cmd_list_module, "setup_logging"),
        mock.patch.object(cmd_tags_module, "setup_logging"),
    ):
        yield


@pytest.fixture(name="asg")
def _asg(aws) -> MotoASG:  # pylint: disable=unused-argument
    """An autoscaling group of two instances, as the GitHub runners' heartbeater runs on."""
    image_id = boto3.client("ec2", region_name=REGION).describe_images(Owners=["amazon"])["Images"][0]["ImageId"]
    return MotoASG(image_id)
