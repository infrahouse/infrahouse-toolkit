"""
Tests for ``ih-ec2 exec``: the command through the ``ih-ec2`` group against moto, with core's
``EC2Instance.execute_command()`` mocked, or with its SSM client stubbed where core's own logging matters.

The commands configure logging for real (``real_logging``), so stdout and stderr are what a user sees.
"""

import re
from importlib import import_module
from typing import Iterator
from unittest import mock

import boto3
import pytest
from botocore.client import BaseClient
from botocore.exceptions import ClientError, EndpointConnectionError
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


@pytest.fixture(name="moto_instance_id")
def _moto_instance_id(moto) -> str:  # pylint: disable=unused-argument
    """
    :return: The ID of a running instance in moto, so that core's ``EC2Instance.state`` can describe it.
    """
    ec2 = boto3.client("ec2", region_name=REGION)
    image_id = ec2.describe_images(Owners=["amazon"])["Images"][0]["ImageId"]
    return ec2.run_instances(ImageId=image_id, InstanceType="t3.micro", MinCount=1, MaxCount=1)["Instances"][0][
        "InstanceId"
    ]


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
    When --timeout runs out, exec exits 255 with an error that names the instance and the timeout, says the
    command may still be running, and gives core's message with the command ID, to check on it or cancel it.
    """
    execute_command.side_effect = TimeoutError(
        f"Command {COMMAND_ID} on {INSTANCE_ID} did not finish in 30 seconds (last status: InProgress)."
    )

    result = _exec(runner, "exec", INSTANCE_ID, "--timeout", "30", "--", "sleep 120")

    assert result.exit_code == 255
    assert result.stdout == ""
    assert INSTANCE_ID in result.stderr
    assert "within 30 seconds" in result.stderr
    assert "doesn't stop it" in result.stderr
    assert f"Command {COMMAND_ID} on {INSTANCE_ID} did not finish in 30 seconds (last status: InProgress)." in (
        result.stderr
    )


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
    # One line, and words that Click's wrapping split at a hyphen joined again.
    help_text = re.sub(r"-\s+", "-", " ".join(result.stdout.split()))
    assert f"first {RemoteCommand.MAX_STDOUT:,} characters of stdout" in help_text
    assert f"first {RemoteCommand.MAX_STDERR:,} of stderr" in help_text
    assert f"1<=x<={RemoteCommand.EXECUTION_TIMEOUT}" in help_text
    assert "doesn't need session-manager-plugin" in help_text
    assert "the instance is terminated or shutting down" in help_text
    assert "Warnings and errors go to stderr" in help_text


def _send_command_request(command: str, instance_id: str = INSTANCE_ID) -> dict:
    """
    :param command: The command.
    :param instance_id: The instance.
    :return: The ``SendCommand`` request core makes for ``command``.
    """
    return {"InstanceIds": [instance_id], "DocumentName": "AWS-RunShellScript", "Parameters": {"commands": [command]}}


def _queue(stubber: Stubber, command: str, response_code: int, status: str, instance_id: str = INSTANCE_ID) -> None:
    """
    Queue core's ``SendCommand`` and an ended invocation with ``STDOUT`` and ``STDERR``.

    :param stubber: The stubber.
    :param command: The command.
    :param response_code: The invocation's ``ResponseCode``.
    :param status: The invocation's ``Status``.
    :param instance_id: The instance.
    """
    stubber.add_response(
        "send_command", {"Command": {"CommandId": COMMAND_ID}}, _send_command_request(command, instance_id)
    )
    stubber.add_response(
        "get_command_invocation",
        {
            "Status": status,
            "ResponseCode": response_code,
            "StandardOutputContent": STDOUT,
            "StandardErrorContent": STDERR,
        },
        {"CommandId": COMMAND_ID, "InstanceId": instance_id},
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


def test_terminated_instance(runner, stubbed_ssm, moto_instance_id):
    """
    exec on a terminated instance: SSM refuses the command, core finds the instance terminated and raises a
    RuntimeError. exec exits 255 with one line that names the instance, and no traceback.
    """
    boto3.client("ec2", region_name=REGION).terminate_instances(InstanceIds=[moto_instance_id])
    stubbed_ssm.add_client_error(
        "send_command", "InvalidInstanceId", expected_params=_send_command_request("uname -r", moto_instance_id)
    )

    result = _exec(runner, "exec", moto_instance_id, "--", "uname -r")

    assert result.exit_code == 255
    assert result.stdout == ""
    errors = [line for line in result.stderr.splitlines() if "ERROR" in line]
    assert len(errors) == 1, result.stderr
    assert f"No result from {moto_instance_id}: Instance {moto_instance_id} is " in errors[0]
    assert "Traceback" not in result.stderr


def test_aws_unreachable(runner, execute_command):
    """A botocore error that isn't a ClientError, such as an endpoint that can't be reached, exits 255 too."""
    execute_command.side_effect = EndpointConnectionError(endpoint_url="https://ssm.us-east-1.amazonaws.com/")

    result = _exec(runner, "exec", INSTANCE_ID, "--", "uname -r")

    assert result.exit_code == 255
    assert f"No result from {INSTANCE_ID}: Could not connect to the endpoint URL" in result.stderr
    assert "Traceback" not in result.stderr


def test_retry_warning_without_debug(runner, stubbed_ssm, moto_instance_id):
    """
    Without --debug, core's warnings reach stderr: while SSM refuses the command because the instance's agent isn't
    connected (InvalidInstanceId), core retries and says so, so exec isn't silent for up to 600 seconds. Core's INFO
    still stays off stdout, which holds the command's stdout alone.
    """
    stubbed_ssm.add_client_error(
        "send_command", "InvalidInstanceId", expected_params=_send_command_request("./check.sh", moto_instance_id)
    )
    _queue(stubbed_ssm, "./check.sh", 0, "Success", instance_id=moto_instance_id)

    with mock.patch("infrahouse_core.aws.ec2_instance.sleep"):
        result = _exec(runner, "exec", moto_instance_id, "--", "./check.sh")

    assert result.exit_code == 0, result.stderr
    assert result.stdout == STDOUT
    assert "WARNING" in result.stderr
    assert "Instance is not ready yet. Retrying in 3.0 seconds." in result.stderr
    assert COMMAND_ID not in result.stdout + result.stderr


def test_invocation_not_yet_available_without_debug(runner, stubbed_ssm):
    """
    Right after SendCommand, SSM often has no invocation yet (InvocationDoesNotExist), and core warns
    ``Invocation not yet available. Retrying.``. That is expected, with nothing for the user to do: without --debug,
    a successful exec leaves stderr empty, and stdout is the command's stdout.
    """
    stubbed_ssm.add_response("send_command", {"Command": {"CommandId": COMMAND_ID}}, _send_command_request("uname -r"))
    stubbed_ssm.add_client_error(
        "get_command_invocation",
        "InvocationDoesNotExist",
        expected_params={"CommandId": COMMAND_ID, "InstanceId": INSTANCE_ID},
    )
    stubbed_ssm.add_response(
        "get_command_invocation",
        {"Status": "Success", "ResponseCode": 0, "StandardOutputContent": "6.1.0\n", "StandardErrorContent": ""},
        {"CommandId": COMMAND_ID, "InstanceId": INSTANCE_ID},
    )

    with mock.patch("infrahouse_core.aws.ec2_instance.sleep"):
        result = _exec(runner, "exec", INSTANCE_ID, "--", "uname -r")

    assert result.exit_code == 0
    assert result.stdout == "6.1.0\n"
    assert result.stderr == ""
