"""
Tests for ``ih-ec2 exec``: the command through the ``ih-ec2`` group against moto, with core's
``EC2Instance.execute_command()`` mocked, or with its SSM client stubbed where core's own logging matters.

The commands configure logging for real (``real_logging``), so stdout and stderr are what a user sees.
"""

from importlib import import_module
from typing import Iterator
from unittest import mock

import boto3
import pytest
from botocore.client import BaseClient
from botocore.exceptions import ClientError
from botocore.stub import Stubber
from click.testing import Result
from infrahouse_core.aws.ec2_instance import EC2Instance

from infrahouse_toolkit.aws.remote_command import RemoteCommand
from infrahouse_toolkit.cli.ih_aws.tests.moto_asg import REGION
from infrahouse_toolkit.cli.ih_ec2 import ih_ec2
from infrahouse_toolkit.cli.ih_ec2.cmd_exec import cmd_exec

INSTANCE_ID = "i-0123456789abcdef0"
COMMAND_ID = "01234567-89ab-cdef-0123-456789abcdef"
# Markers that appear nowhere but in the command's output.
STDOUT = "stdout-marker-6b1c\n"
STDERR = "stderr-marker-90fe\n"


@pytest.fixture(name="execute_command")
def _execute_command(moto, real_logging) -> Iterator[mock.Mock]:  # pylint: disable=unused-argument
    """Core's ``EC2Instance.execute_command()``, mocked. By default, the command exits 0 with no output."""
    with mock.patch.object(EC2Instance, "execute_command", return_value=(0, "", "")) as execute_command:
        yield execute_command


@pytest.fixture(name="stubbed_ssm")
def _stubbed_ssm(moto, real_logging) -> Iterator[Stubber]:  # pylint: disable=unused-argument
    """Core's real ``execute_command()``, with the SSM client of every ``EC2Instance`` stubbed."""
    ssm_client: BaseClient = boto3.client(
        "ssm", region_name=REGION, aws_access_key_id="testing", aws_secret_access_key="testing"
    )
    with mock.patch.object(EC2Instance, "ssm_client", new_callable=mock.PropertyMock, return_value=ssm_client):
        with Stubber(ssm_client) as stubber:
            yield stubber
            stubber.assert_no_pending_responses()


def _exec(runner, *args: str) -> Result:
    """
    Run ``ih-ec2 [args]``.

    :param runner: The CLI runner.
    :param args: The arguments, ``exec`` and the group's options included.
    :return: The result.
    """
    return runner.invoke(ih_ec2, list(args), catch_exceptions=False)


def test_success(runner, execute_command):
    """stdout is the command's stdout, and nothing else; exit code 0. --timeout is 60 by default."""
    execute_command.return_value = (0, "6.1.0-1017-aws\n", "")

    result = _exec(runner, "exec", INSTANCE_ID, "--", "uname -r")

    assert result.exit_code == 0, result.stderr
    assert result.stdout == "6.1.0-1017-aws\n"
    assert result.stderr == ""
    execute_command.assert_called_once_with("uname -r", send_timeout=600, execution_timeout=60)


def test_failure(runner, execute_command):
    """A command that exits non-zero: exec exits with the same code, its stdout on stdout, its stderr on stderr."""
    execute_command.return_value = (3, STDOUT, STDERR)

    result = _exec(runner, "exec", INSTANCE_ID, "--", "./check.sh")

    assert result.exit_code == 3
    assert result.stdout == STDOUT
    assert result.stderr == STDERR


def test_timeout_option(runner, execute_command):
    """--timeout is how long exec waits for the command to finish: core's execution_timeout."""
    _exec(runner, "exec", INSTANCE_ID, "--timeout", "600", "--", "dnf upgrade -y kernel")

    execute_command.assert_called_once_with("dnf upgrade -y kernel", send_timeout=600, execution_timeout=600)


def test_timeout_runs_out(runner, execute_command):
    """
    When --timeout runs out, exec exits 255 with an error that names the instance and the timeout, and says the
    command may still be running.
    """
    execute_command.side_effect = TimeoutError("Executing timed out after 30 seconds")

    result = _exec(runner, "exec", INSTANCE_ID, "--timeout", "30", "--", "sleep 120")

    assert result.exit_code == 255
    assert result.stdout == ""
    assert INSTANCE_ID in result.stderr
    assert "within 30 seconds" in result.stderr
    assert "doesn't stop it" in result.stderr


@pytest.mark.parametrize("stdout, stderr", [("partial\n", ""), ("", "")])
def test_no_exit_code(runner, execute_command, stdout, stderr):
    """
    An invocation with no exit code (ResponseCode -1) prints the output there is, and exits 255 with an error that
    says there is no exit code and why, not -1 turned into 255 without a word.
    """
    execute_command.return_value = (-1, stdout, stderr)

    result = _exec(runner, "exec", INSTANCE_ID, "--", "sleep 7200")

    assert result.exit_code == 255
    assert result.stdout == stdout
    assert "ended without an exit code" in result.stderr
    assert INSTANCE_ID in result.stderr


def test_aws_error(runner, execute_command):
    """When AWS refuses the request, exec exits 255 with AWS's error."""
    execute_command.side_effect = ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "not authorized to perform: ssm:SendCommand"}},
        "SendCommand",
    )

    result = _exec(runner, "exec", INSTANCE_ID, "--", "uname -r")

    assert result.exit_code == 255
    assert "AccessDeniedException" in result.stderr


@pytest.mark.parametrize("timeout", ["0", "3601", "-5", "1m"])
def test_timeout_out_of_range(runner, execute_command, timeout):
    """--timeout is from 1 to 3600 seconds, AWS-RunShellScript's executionTimeout; anything else is a usage error."""
    result = _exec(runner, "exec", INSTANCE_ID, "--timeout", timeout, "--", "uname -r")

    assert result.exit_code == 2
    assert "--timeout" in result.stderr
    execute_command.assert_not_called()


@pytest.mark.parametrize("instance_id", ["web", "i-xyz", ""])
def test_bad_instance_id(runner, execute_command, instance_id):
    """An argument that isn't an EC2 instance ID is a usage error."""
    result = _exec(runner, "exec", instance_id, "--", "uname -r")

    assert result.exit_code == 2
    assert "INSTANCE_ID" in result.stderr
    execute_command.assert_not_called()


@pytest.mark.parametrize("command", ["", "   "])
def test_empty_command(runner, execute_command, command):
    """An empty command is a usage error."""
    result = _exec(runner, "exec", INSTANCE_ID, "--", command)

    assert result.exit_code == 2
    assert "COMMAND" in result.stderr
    execute_command.assert_not_called()


def test_command_is_one_argument(runner, execute_command):
    """COMMAND is one argument: an unquoted command line is a usage error, not a command cut at its first word."""
    result = _exec(runner, "exec", INSTANCE_ID, "--", "uname", "-r")

    assert result.exit_code == 2
    execute_command.assert_not_called()


def test_session_from_group(runner, moto, real_logging):  # pylint: disable=unused-argument
    """``exec`` builds core's EC2Instance from the group's session, so --aws-profile and --aws-region apply."""
    module = import_module("infrahouse_toolkit.cli.ih_ec2.cmd_exec")
    with mock.patch.object(module, "EC2Instance") as instance_class:
        instance_class.return_value.instance_id = INSTANCE_ID
        instance_class.return_value.execute_command.return_value = (0, "", "")
        result = _exec(runner, "--aws-region", "us-east-2", "exec", INSTANCE_ID, "--", "uname -r")

    assert result.exit_code == 0, result.stderr
    kwargs = instance_class.call_args.kwargs
    assert kwargs["instance_id"] == INSTANCE_ID
    assert isinstance(kwargs["session"], boto3.Session)
    assert kwargs["session"].region_name == "us-east-2"


def test_help(runner):
    """--help says how much output SSM returns, the --timeout range, and that exec needs no plugin."""
    result = runner.invoke(cmd_exec, ["--help"], catch_exceptions=False)

    assert result.exit_code == 0
    help_text = " ".join(result.stdout.split())
    assert f"first {RemoteCommand.MAX_STDOUT:,} characters of stdout" in help_text
    assert f"first {RemoteCommand.MAX_STDERR:,} of stderr" in help_text
    assert f"1<=x<={RemoteCommand.EXECUTION_TIMEOUT}" in help_text
    assert "doesn't need session-manager-plugin" in help_text


def _queue(stubber: Stubber, command: str, response_code: int, status: str) -> None:
    """
    Queue core's ``SendCommand`` and an ended invocation with ``STDOUT`` and ``STDERR``.

    :param stubber: The stubber.
    :param command: The command.
    :param response_code: The invocation's ``ResponseCode``.
    :param status: The invocation's ``Status``.
    """
    stubber.add_response(
        "send_command",
        {"Command": {"CommandId": COMMAND_ID}},
        {"InstanceIds": [INSTANCE_ID], "DocumentName": "AWS-RunShellScript", "Parameters": {"commands": [command]}},
    )
    stubber.add_response(
        "get_command_invocation",
        {
            "Status": status,
            "ResponseCode": response_code,
            "StandardOutputContent": STDOUT,
            "StandardErrorContent": STDERR,
        },
        {"CommandId": COMMAND_ID, "InstanceId": INSTANCE_ID},
    )


@pytest.mark.parametrize("response_code, status", [(2, "Failed"), (0, "Success")])
def test_output_once_with_debug(runner, stubbed_ssm, response_code, status):
    """
    With --debug, core's own logs show (the command ID, the status), but the command's stdout and stderr, which
    core logs too (at ERROR for a failure, at DEBUG otherwise), appear once on the terminal, not twice.
    """
    _queue(stubbed_ssm, "./check.sh", response_code, status)

    result = _exec(runner, "--debug", "exec", INSTANCE_ID, "--", "./check.sh")

    assert result.exit_code == response_code
    terminal = result.stdout + result.stderr
    assert terminal.count(STDOUT.strip()) == 1
    assert terminal.count(STDERR.strip()) == 1
    assert COMMAND_ID in terminal


def test_only_output_without_debug(runner, stubbed_ssm):
    """Without --debug, core's progress logs don't reach stdout: stdout is the command's stdout only."""
    _queue(stubbed_ssm, "./check.sh", 2, "Failed")

    result = _exec(runner, "exec", INSTANCE_ID, "--", "./check.sh")

    assert result.exit_code == 2
    assert result.stdout == STDOUT
    assert result.stderr.count(STDERR.strip()) == 1
    assert COMMAND_ID not in result.stdout + result.stderr
