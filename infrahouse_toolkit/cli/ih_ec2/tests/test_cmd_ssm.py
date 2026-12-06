"""
Tests for ``ih-ec2 ssm`` and ``ih-ec2 tunnel``: the commands, run with a stubbed SSM client and a fake
``session-manager-plugin``, and through the ``ih-ec2`` group, whose session they use.

``SSMSession``'s own tests cover what the plugin gets in detail; these check what the commands pass to it, their
exit codes and their errors.
"""

import json
from importlib import import_module
from unittest import mock

import pytest
from click.testing import Result

from infrahouse_toolkit.aws.ssm_session import SessionManagerPlugin
from infrahouse_toolkit.cli.ih_ec2 import ih_ec2
from infrahouse_toolkit.cli.ih_ec2.cmd_ssm import cmd_ssm
from infrahouse_toolkit.cli.ih_ec2.cmd_tunnel import cmd_tunnel

INSTANCE_ID = "i-0123456789abcdef0"
SESSION_ID = "session-0123456789abcdef0"
START_SESSION_RESPONSE = {
    "SessionId": SESSION_ID,
    "TokenValue": "token-value",
    "StreamUrl": f"wss://ssmmessages.us-east-1.amazonaws.com/v1/data-channel/{SESSION_ID}?role=publish_subscribe",
}
COMMANDS = {"ssm": cmd_ssm, "tunnel": cmd_tunnel}


def _port_forwarding(remote_port: str, local_port: str) -> dict:
    """
    :param remote_port: The instance's port.
    :param local_port: The local port.
    :return: The StartSession request of ``tunnel``.
    """
    return {
        "Target": INSTANCE_ID,
        "DocumentName": "AWS-StartPortForwardingSession",
        "Parameters": {"portNumber": [remote_port], "localPortNumber": [local_port]},
    }


def test_ssm(runner, ctx_obj, ssm_client, ssm_stubber, make_plugin):
    """``ssm`` starts a session with the target only, the default shell session, and exits with the plugin's code."""
    plugin = make_plugin(exit_code=0)
    ssm_stubber.add_response("start_session", START_SESSION_RESPONSE, {"Target": INSTANCE_ID})

    result = runner.invoke(cmd_ssm, [INSTANCE_ID], obj=ctx_obj, catch_exceptions=False)

    assert result.exit_code == 0, result.output
    assert plugin.record["argv"][1:] == [
        ssm_client.meta.region_name,
        "StartSession",
        "",
        json.dumps({"Target": INSTANCE_ID}),
        ssm_client.meta.endpoint_url,
    ]
    ctx_obj["aws_session"].client.assert_called_once_with("ssm")


def test_tunnel_defaults(runner, ctx_obj, ssm_stubber, make_plugin):
    """``tunnel`` forwards local port 2222 to the instance's port 22 by default."""
    plugin = make_plugin()
    ssm_stubber.add_response("start_session", START_SESSION_RESPONSE, _port_forwarding("22", "2222"))

    result = runner.invoke(cmd_tunnel, [INSTANCE_ID], obj=ctx_obj, catch_exceptions=False)

    assert result.exit_code == 0, result.output
    assert json.loads(plugin.record["argv"][4]) == _port_forwarding("22", "2222")


def test_tunnel_ports(runner, ctx_obj, ssm_stubber, make_plugin):
    """``--local-port`` and ``--remote-port`` change the ports."""
    make_plugin()
    ssm_stubber.add_response("start_session", START_SESSION_RESPONSE, _port_forwarding("5432", "15432"))

    result = runner.invoke(
        cmd_tunnel,
        [INSTANCE_ID, "--local-port", "15432", "--remote-port", "5432"],
        obj=ctx_obj,
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("option", ["--local-port", "--remote-port"])
@pytest.mark.parametrize("port", ["0", "65536", "ssh"])
def test_tunnel_bad_port(runner, ctx_obj, option, port):
    """A port that isn't from 1 to 65535 is a usage error: no session is started (the stub has none queued)."""
    result = runner.invoke(cmd_tunnel, [INSTANCE_ID, option, port], obj=ctx_obj)

    assert result.exit_code == 2
    assert option in result.stderr


@pytest.mark.parametrize("command", COMMANDS)
def test_profile(runner, ctx_obj, ssm_stubber, make_plugin, command):
    """The group's --aws-profile goes to the plugin, which reads that profile's credentials for its own AWS calls."""
    plugin = make_plugin()
    ssm_stubber.add_response("start_session", START_SESSION_RESPONSE)
    ctx_obj["aws_profile"] = "example-sso-profile"

    result = runner.invoke(COMMANDS[command], [INSTANCE_ID], obj=ctx_obj, catch_exceptions=False)

    assert result.exit_code == 0, result.output
    assert plugin.record["argv"][3] == "example-sso-profile"


@pytest.mark.parametrize("command", COMMANDS)
def test_plugin_exit_code(runner, ctx_obj, ssm_stubber, make_plugin, command):
    """Both commands exit with the plugin's exit code."""
    make_plugin(exit_code=130)
    ssm_stubber.add_response("start_session", START_SESSION_RESPONSE)

    result = runner.invoke(COMMANDS[command], [INSTANCE_ID], obj=ctx_obj, catch_exceptions=False)

    assert result.exit_code == 130


@pytest.mark.parametrize("command", COMMANDS)
def test_no_plugin(runner, ctx_obj, ssm_stubber, no_plugin, command):  # pylint: disable=unused-argument
    """
    Without session-manager-plugin on PATH, both commands exit 1 with an error that names the plugin and links AWS's
    install instructions. No session is started: the stub has none queued.
    """
    result = runner.invoke(COMMANDS[command], [INSTANCE_ID], obj=ctx_obj, catch_exceptions=False)

    assert result.exit_code == 1
    assert "session-manager-plugin is not installed" in result.stderr
    assert SessionManagerPlugin.INSTALL_URL in result.stderr


@pytest.mark.parametrize("command", COMMANDS)
def test_target_not_connected(runner, ctx_obj, ssm_stubber, make_plugin, command):
    """When SSM refuses the session, both commands exit 1 with AWS's error, and run no plugin."""
    plugin = make_plugin()
    ssm_stubber.add_client_error("start_session", "TargetNotConnected", f"{INSTANCE_ID} is not connected.")

    result = runner.invoke(COMMANDS[command], [INSTANCE_ID], obj=ctx_obj, catch_exceptions=False)

    assert result.exit_code == 1
    assert "TargetNotConnected" in result.stderr
    assert plugin.record is None


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("instance_id", ["web", "i-xyz", ""])
def test_bad_instance_id(runner, ctx_obj, command, instance_id):
    """An argument that isn't an EC2 instance ID is a usage error, before any AWS call."""
    result = runner.invoke(COMMANDS[command], [instance_id], obj=ctx_obj)

    assert result.exit_code == 2
    assert "INSTANCE_ID" in result.stderr


def test_session_from_group(runner, aws):  # pylint: disable=unused-argument
    """
    Through the group, ``ssm`` gets an SSM client of the group's session, in the --aws-region region, and the
    group's profile (none here); the existing ``ec2_client`` is still there for the other commands.
    """
    module = import_module("infrahouse_toolkit.cli.ih_ec2.cmd_ssm")
    with mock.patch.object(module, "SSMSession") as session_class:
        session_class.return_value.shell.return_value = 0
        result = runner.invoke(ih_ec2, ["--aws-region", "us-east-2", "ssm", INSTANCE_ID], catch_exceptions=False)

    assert result.exit_code == 0, result.output
    (ssm_client,), kwargs = session_class.call_args
    assert ssm_client.meta.service_model.service_name == "ssm"
    assert ssm_client.meta.region_name == "us-east-2"
    assert kwargs == {"profile": None}
    session_class.return_value.shell.assert_called_once_with(INSTANCE_ID)


def test_tunnel_from_group(runner, aws):  # pylint: disable=unused-argument
    """Through the group, ``tunnel`` passes the instance and its default ports to the session."""
    module = import_module("infrahouse_toolkit.cli.ih_ec2.cmd_tunnel")
    with mock.patch.object(module, "SSMSession") as session_class:
        session_class.return_value.forward_port.return_value = 0
        result: Result = runner.invoke(ih_ec2, ["tunnel", INSTANCE_ID], catch_exceptions=False)

    assert result.exit_code == 0, result.output
    session_class.return_value.forward_port.assert_called_once_with(INSTANCE_ID, remote_port=22, local_port=2222)
