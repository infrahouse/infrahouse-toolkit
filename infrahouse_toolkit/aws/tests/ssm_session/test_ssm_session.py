"""
Tests for ``SSMSession``: the ``StartSession`` request of a shell and of a port forwarding session, what the plugin
gets, and what happens when the plugin is missing or can't be started.

The SSM client is stubbed: a call that isn't queued, or that has other parameters, fails the test. The stubber checks
the parameters against botocore's model of the SSM API too.
"""

import json
import logging
import subprocess
from unittest import mock

import pytest
from botocore.exceptions import ClientError

from infrahouse_toolkit.aws.exceptions import (
    IHSessionManagerPluginError,
    IHSessionManagerPluginNotFound,
)
from infrahouse_toolkit.aws.ssm_session import SessionManagerPlugin, SSMSession
from infrahouse_toolkit.aws.tests.ssm_session.conftest import (
    INSTANCE_ID,
    REGION,
    SESSION_ID,
    START_SESSION_RESPONSE,
)
from infrahouse_toolkit.aws.tests.ssm_session.fake_plugin import RESPONSE_VARIABLE

SHELL_REQUEST = {"Target": INSTANCE_ID}


def _port_forwarding_request(remote_port: str, local_port: str) -> dict:
    """
    :param remote_port: The instance's port.
    :param local_port: The local port.
    :return: The StartSession request of a port forwarding session.
    """
    return {
        "Target": INSTANCE_ID,
        "DocumentName": "AWS-StartPortForwardingSession",
        "Parameters": {"portNumber": [remote_port], "localPortNumber": [local_port]},
    }


def test_shell(ssm_client, ssm_stubber, make_plugin):
    """
    A shell session is StartSession with the target only, the default shell session, as
    ``aws ssm start-session --target`` starts it. The plugin gets the response, region, operation, an empty profile
    without one, the request and the client's endpoint.
    """
    plugin = make_plugin()
    ssm_stubber.add_response("start_session", START_SESSION_RESPONSE, SHELL_REQUEST)

    assert SSMSession(ssm_client).shell(INSTANCE_ID) == 0

    assert plugin.record["argv"] == [
        RESPONSE_VARIABLE,
        REGION,
        "StartSession",
        "",
        json.dumps(SHELL_REQUEST),
        ssm_client.meta.endpoint_url,
    ]
    assert json.loads(plugin.record["response_variable"])["SessionId"] == SESSION_ID


@pytest.mark.parametrize(
    "remote_port, local_port",
    [(22, 2222), (5432, 15432)],
)
def test_forward_port(ssm_client, ssm_stubber, make_plugin, remote_port, local_port):
    """
    A port forwarding session is StartSession with AWS-StartPortForwardingSession, portNumber the instance's port
    and localPortNumber the local one, as strings. The plugin gets the same request.
    """
    plugin = make_plugin()
    request = _port_forwarding_request(str(remote_port), str(local_port))
    ssm_stubber.add_response("start_session", START_SESSION_RESPONSE, request)

    assert SSMSession(ssm_client).forward_port(INSTANCE_ID, remote_port=remote_port, local_port=local_port) == 0

    assert json.loads(plugin.record["argv"][4]) == request


def test_profile(ssm_client, ssm_stubber, make_plugin):
    """The profile goes to the plugin, which reads the same profile's credentials for its own AWS calls."""
    plugin = make_plugin()
    ssm_stubber.add_response("start_session", START_SESSION_RESPONSE, SHELL_REQUEST)

    SSMSession(ssm_client, profile="example-sso-profile").shell(INSTANCE_ID)

    assert plugin.record["argv"][3] == "example-sso-profile"


def test_plugin_exit_code(ssm_client, ssm_stubber, make_plugin):
    """The session returns the plugin's exit code."""
    make_plugin(exit_code=3)
    ssm_stubber.add_response("start_session", START_SESSION_RESPONSE, SHELL_REQUEST)

    assert SSMSession(ssm_client).shell(INSTANCE_ID) == 3


def test_no_plugin(ssm_client, ssm_stubber, no_plugin):  # pylint: disable=unused-argument
    """Without the plugin, no session is started: the error comes before StartSession, so there is none to end."""
    with pytest.raises(IHSessionManagerPluginNotFound):
        SSMSession(ssm_client).shell(INSTANCE_ID)


def test_broken_plugin(ssm_client, ssm_stubber, make_plugin):  # pylint: disable=unused-argument
    """A plugin whose --version fails fails before StartSession too."""
    make_plugin(version_exit_code=1)

    with pytest.raises(IHSessionManagerPluginError):
        SSMSession(ssm_client).forward_port(INSTANCE_ID, remote_port=22, local_port=2222)


def test_plugin_cannot_start(ssm_client, ssm_stubber, make_plugin):
    """
    When the session is started but the plugin can't be, the session is terminated, as the AWS CLI does, so it
    doesn't stay open on the instance until it times out. The error names the plugin and is chained to the OSError.
    """
    make_plugin()
    ssm_stubber.add_response("start_session", START_SESSION_RESPONSE, SHELL_REQUEST)
    ssm_stubber.add_response("terminate_session", {"SessionId": SESSION_ID}, {"SessionId": SESSION_ID})

    with mock.patch.object(subprocess, "call", side_effect=PermissionError(13, "Permission denied")):
        with pytest.raises(IHSessionManagerPluginError) as err:
            SSMSession(ssm_client).shell(INSTANCE_ID)

    assert "session-manager-plugin" in str(err.value)
    assert SessionManagerPlugin.INSTALL_URL in str(err.value)
    assert isinstance(err.value.__cause__, PermissionError)


def test_terminate_fails(ssm_client, ssm_stubber, make_plugin, caplog):
    """
    If TerminateSession fails too, that is logged as a warning naming the session, and the plugin's error is raised,
    not TerminateSession's.
    """
    make_plugin()
    ssm_stubber.add_response("start_session", START_SESSION_RESPONSE, SHELL_REQUEST)
    ssm_stubber.add_client_error("terminate_session", "InternalServerError", expected_params={"SessionId": SESSION_ID})

    with mock.patch.object(subprocess, "call", side_effect=FileNotFoundError(2, "No such file or directory")):
        with caplog.at_level(logging.WARNING):
            with pytest.raises(IHSessionManagerPluginError):
                SSMSession(ssm_client).shell(INSTANCE_ID)

    assert SESSION_ID in caplog.text
    assert "InternalServerError" in caplog.text


def test_start_session_fails(ssm_client, ssm_stubber, make_plugin):
    """When SSM refuses the session, e.g. the instance's agent isn't connected, its error is raised; no plugin runs."""
    plugin = make_plugin()
    ssm_stubber.add_client_error("start_session", "TargetNotConnected", expected_params=SHELL_REQUEST)

    with pytest.raises(ClientError) as err:
        SSMSession(ssm_client).shell(INSTANCE_ID)

    assert err.value.response["Error"]["Code"] == "TargetNotConnected"
    assert plugin.record is None
