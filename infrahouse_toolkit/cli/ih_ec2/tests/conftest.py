"""Fixtures for ``ih-ec2`` tests."""

import inspect
import logging
from contextlib import ExitStack
from importlib import import_module
from typing import Iterator
from unittest import mock

import boto3
import pytest
from botocore.client import BaseClient
from botocore.stub import Stubber
from click.testing import CliRunner
from moto import mock_aws

# The fake session-manager-plugin's fixtures: make_plugin and no_plugin.
from infrahouse_toolkit.aws.tests.ssm_session.conftest import (  # noqa: F401
    _make_plugin,
    _no_plugin,
)
from infrahouse_toolkit.cli.ih_aws.tests.moto_asg import REGION, MotoASG

# The ih-ec2 commands whose modules call setup_logging().
COMMAND_MODULES = ("cmd_exec", "cmd_list", "cmd_ssm", "cmd_tags", "cmd_tunnel")


@pytest.fixture(name="moto")
def _moto(monkeypatch) -> Iterator[None]:
    """Moto, with the region from the environment rather than from ``--aws-region``, as on an instance."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    with mock_aws():
        yield


@pytest.fixture(name="aws")
def _aws(moto) -> Iterator[None]:  # pylint: disable=unused-argument
    """
    Moto, as ``moto``, with ``setup_logging()`` patched out of the group and the commands, because it would replace
    pytest's log handlers. ``ih_ec2`` imports the commands over their modules' names, so the modules come from
    ``import_module()``.
    """
    with ExitStack() as patches:
        for name in (
            "infrahouse_toolkit.cli.ih_ec2",
            *(f"infrahouse_toolkit.cli.ih_ec2.{name}" for name in COMMAND_MODULES),
        ):
            patches.enter_context(mock.patch.object(import_module(name), "setup_logging"))
        yield


@pytest.fixture(name="real_logging")
def _real_logging() -> Iterator[None]:
    """
    Let the commands configure logging with the real ``setup_logging()``, as they do for a user, so that a test sees
    the log lines on stdout and stderr where a user sees them. The root logger's handlers and level, and botocore's
    level, are restored afterwards: ``setup_logging()`` replaces pytest's handlers.
    """
    root = logging.getLogger()
    botocore_logger = logging.getLogger("botocore")
    handlers, level, botocore_level = list(root.handlers), root.level, botocore_logger.level
    try:
        yield
    finally:
        root.handlers = handlers
        root.setLevel(level)
        botocore_logger.setLevel(botocore_level)


@pytest.fixture(name="runner")
def _runner() -> CliRunner:
    """
    A ``CliRunner`` that keeps stderr apart from stdout. Click 8.1 mixes them unless ``mix_stderr=False``; click 8.2
    removed the argument and always keeps them apart.
    """
    if "mix_stderr" in inspect.signature(CliRunner.__init__).parameters:
        return CliRunner(mix_stderr=False)
    return CliRunner()


@pytest.fixture(name="ssm_client")
def _ssm_client() -> BaseClient:
    """An SSM client with placeholder credentials. Stub it before calling it."""
    return boto3.client("ssm", region_name=REGION, aws_access_key_id="testing", aws_secret_access_key="testing")


@pytest.fixture(name="ssm_stubber")
def _ssm_stubber(ssm_client: BaseClient) -> Iterator[Stubber]:
    """A stubber on ``ssm_client``. Every queued response must have been used by the end of the test."""
    with Stubber(ssm_client) as stubber:
        yield stubber
        stubber.assert_no_pending_responses()


@pytest.fixture(name="ctx_obj")
def _ctx_obj(ssm_client: BaseClient, real_logging) -> dict:  # pylint: disable=unused-argument
    """
    The ``ctx.obj`` the ``ih-ec2`` group gives its commands, for invoking a command on its own: a session whose SSM
    client is ``ssm_client``, and no profile. The command configures logging for real (``real_logging``).
    """
    session = mock.Mock(spec=boto3.Session)
    session.client.return_value = ssm_client
    return {"debug": False, "aws_session": session, "aws_profile": None}


@pytest.fixture(name="asg")
def _asg(aws) -> MotoASG:  # pylint: disable=unused-argument
    """An autoscaling group of two instances, as the GitHub runners' heartbeater runs on."""
    image_id = boto3.client("ec2", region_name=REGION).describe_images(Owners=["amazon"])["Images"][0]["ImageId"]
    return MotoASG(image_id)
