"""Fixtures for the Session Manager tests: an SSM client that never reaches AWS, and a fake plugin on ``PATH``."""

from typing import Callable, Iterator

import boto3
import pytest
from botocore.client import BaseClient
from botocore.stub import Stubber

from infrahouse_toolkit.aws.tests.ssm_session.fake_plugin import FakePlugin

REGION = "us-west-1"
INSTANCE_ID = "i-0123456789abcdef0"
SESSION_ID = "session-0123456789abcdef0"
START_SESSION_RESPONSE = {
    "SessionId": SESSION_ID,
    "TokenValue": "token-value",
    "StreamUrl": f"wss://ssmmessages.{REGION}.amazonaws.com/v1/data-channel/{SESSION_ID}?role=publish_subscribe",
}


@pytest.fixture(name="ssm_client")
def _ssm_client() -> BaseClient:
    """An SSM client with placeholder credentials. Stub it before calling it."""
    return boto3.client("ssm", region_name=REGION, aws_access_key_id="testing", aws_secret_access_key="testing")


@pytest.fixture(name="ssm_stubber")
def _ssm_stubber(ssm_client: BaseClient) -> Iterator[Stubber]:
    """
    A stubber on ``ssm_client``: every call must be one a test queued, with the parameters it expects, or it fails.
    Every queued response must have been used by the end of the test.

    :param ssm_client: The client to stub.
    """
    with Stubber(ssm_client) as stubber:
        yield stubber
        stubber.assert_no_pending_responses()


@pytest.fixture(name="make_plugin")
def _make_plugin(tmp_path, monkeypatch) -> Callable[..., FakePlugin]:
    """
    A factory of fake plugins. ``PATH`` is the plugin's directory only, so it is the one ``session-manager-plugin``
    found, even where a real one is installed.

    :return: A function that takes ``FakePlugin``'s keyword arguments and returns the plugin.
    """

    def make(**kwargs) -> FakePlugin:
        directory = tmp_path / "plugin"
        directory.mkdir()
        plugin = FakePlugin(directory, **kwargs)
        monkeypatch.setenv("PATH", plugin.directory)
        return plugin

    return make


@pytest.fixture(name="no_plugin")
def _no_plugin(tmp_path, monkeypatch) -> None:
    """
    ``PATH`` is an empty directory, so there is no ``session-manager-plugin`` on it, even where one is installed.
    """
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
