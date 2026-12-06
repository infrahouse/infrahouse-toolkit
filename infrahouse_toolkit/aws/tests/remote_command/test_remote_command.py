"""
Tests for ``RemoteCommand``: a command run with infrahouse-core's ``EC2Instance.execute_command()``.

Most tests run core's real ``execute_command()`` against a stubbed SSM client: ``SendCommand`` must ask for
``AWS-RunShellScript`` with the command, and ``GetCommandInvocation`` returns what the test queued. The stubber
checks the parameters against botocore's model of the SSM API too.
"""

import logging
from typing import Iterator, List
from unittest import mock

import boto3
import botocore.session
import pytest
from botocore.client import BaseClient
from botocore.exceptions import ClientError, EndpointConnectionError
from botocore.stub import Stubber
from infrahouse_core.aws.ec2_instance import EC2Instance

from infrahouse_toolkit.aws.exceptions import (
    IHRemoteCommandError,
    IHRemoteCommandNoExitCode,
    IHRemoteCommandNoResult,
    IHRemoteCommandTimeout,
)
from infrahouse_toolkit.aws.remote_command import CommandResult, RemoteCommand

INSTANCE_ID = "i-0123456789abcdef0"
COMMAND_ID = "01234567-89ab-cdef-0123-456789abcdef"
CORE_LOGGER = logging.getLogger(EC2Instance.__module__)
# What core's _wait_for_command() raises when --timeout 60 runs out (infrahouse-core 1.11).
CORE_TIMEOUT_MESSAGE = f"Command {COMMAND_ID} on {INSTANCE_ID} did not finish in 60 seconds (last status: InProgress)."
# What core logs, at WARNING, each time SSM has no invocation yet (infrahouse-core 1.11).
CORE_INVOCATION_RETRY_MESSAGE = "Invocation not yet available. Retrying."
# Markers that appear nowhere but in the command's output.
STDOUT = "stdout-marker-6b1c\n"
STDERR = "stderr-marker-90fe\n"


@pytest.fixture(name="ssm_client")
def _ssm_client() -> BaseClient:
    """An SSM client with placeholder credentials. Stub it before calling it."""
    return boto3.client("ssm", region_name="us-west-1", aws_access_key_id="testing", aws_secret_access_key="testing")


@pytest.fixture(name="ssm_stubber")
def _ssm_stubber(ssm_client: BaseClient) -> Iterator[Stubber]:
    """A stubber on ``ssm_client``. Every queued response must have been used by the end of the test."""
    with Stubber(ssm_client) as stubber:
        yield stubber
        stubber.assert_no_pending_responses()


@pytest.fixture(name="ec2_client")
def _ec2_client() -> BaseClient:
    """An EC2 client with placeholder credentials. Stub it before calling it."""
    return boto3.client("ec2", region_name="us-west-1", aws_access_key_id="testing", aws_secret_access_key="testing")


@pytest.fixture(name="instance")
def _instance(ssm_client: BaseClient, ec2_client: BaseClient) -> EC2Instance:
    """
    Core's ``EC2Instance``, built from a session (as ``ih-ec2 exec`` builds it) whose SSM and EC2 clients are
    ``ssm_client`` and ``ec2_client``.
    """
    session = mock.Mock(spec=boto3.Session)
    session.client.side_effect = lambda service, **kwargs: {"ssm": ssm_client, "ec2": ec2_client}[service]
    return EC2Instance(instance_id=INSTANCE_ID, session=session)


def _queue(stubber: Stubber, command: str, status: str, response_code: int, stdout: str = "", stderr: str = ""):
    """
    Queue a ``SendCommand`` of ``command`` with ``AWS-RunShellScript``, and an invocation that ended.

    :param stubber: The SSM client's stubber.
    :param command: The command.
    :param status: The invocation's ``Status``.
    :param response_code: The invocation's ``ResponseCode``.
    :param stdout: Its ``StandardOutputContent``.
    :param stderr: Its ``StandardErrorContent``.
    """
    stubber.add_response(
        "send_command",
        {"Command": {"CommandId": COMMAND_ID}},
        {"InstanceIds": [INSTANCE_ID], "DocumentName": "AWS-RunShellScript", "Parameters": {"commands": [command]}},
    )
    stubber.add_response(
        "get_command_invocation",
        {
            "CommandId": COMMAND_ID,
            "InstanceId": INSTANCE_ID,
            "Status": status,
            "ResponseCode": response_code,
            "StandardOutputContent": stdout,
            "StandardErrorContent": stderr,
        },
        {"CommandId": COMMAND_ID, "InstanceId": INSTANCE_ID},
    )


def test_success(instance, ssm_stubber):
    """A command that exits 0 gives exit code 0, its stdout and its stderr."""
    _queue(ssm_stubber, "uname -r", "Success", 0, stdout="6.1.0-1017-aws\n")

    result = RemoteCommand(instance, timeout=60).run("uname -r")

    assert result == CommandResult(INSTANCE_ID, 0, "6.1.0-1017-aws\n", "")
    assert result.exit_code == 0


def test_failure(instance, ssm_stubber):
    """A command that exits non-zero gives its exit code and its output; that isn't an error of run()."""
    _queue(ssm_stubber, "false", "Failed", 3, stdout=STDOUT, stderr=STDERR)

    result = RemoteCommand(instance, timeout=60).run("false")

    assert result.exit_code == 3
    assert (result.stdout, result.stderr) == (STDOUT, STDERR)


@pytest.mark.parametrize("status", ["TimedOut", "Cancelled", "Failed"])
def test_no_exit_code(instance, ssm_stubber, status):
    """
    An invocation with ResponseCode -1 (timed out or cancelled on the instance, or never started) gives its output,
    and reading its exit code raises an error that names the instance and says why there is none.
    """
    _queue(ssm_stubber, "sleep 7200", status, -1, stdout=STDOUT, stderr=STDERR)

    result = RemoteCommand(instance, timeout=60).run("sleep 7200")

    assert (result.stdout, result.stderr) == (STDOUT, STDERR)
    with pytest.raises(IHRemoteCommandNoExitCode) as err:
        _ = result.exit_code
    assert err.value.instance_id == INSTANCE_ID
    assert INSTANCE_ID in str(err.value)
    assert "-1" in str(err.value)
    assert "timed out or was cancelled" in str(err.value)


def test_timeouts_passed_to_core():
    """--timeout is core's execution_timeout; the send timeout is core's default, passed explicitly."""
    instance = mock.Mock(spec=EC2Instance, instance_id=INSTANCE_ID)
    instance.execute_command.return_value = (0, "", "")

    RemoteCommand(instance, timeout=600).run("dnf upgrade -y kernel")

    instance.execute_command.assert_called_once_with("dnf upgrade -y kernel", send_timeout=600, execution_timeout=600)


def test_timeout():
    """
    Core's TimeoutError becomes an error that names the instance and the timeout, and doesn't claim the command
    was stopped: it says the command may still be running, and until when. It ends with core's message, which
    says which wait ran out and names the command, so the user can check on it or cancel it.
    """
    instance = mock.Mock(spec=EC2Instance, instance_id=INSTANCE_ID)
    instance.execute_command.side_effect = TimeoutError(CORE_TIMEOUT_MESSAGE)

    with pytest.raises(IHRemoteCommandTimeout) as err:
        RemoteCommand(instance, timeout=60).run("sleep 120")

    message = str(err.value)
    assert INSTANCE_ID in message
    assert "60 seconds" in message
    assert "600 seconds" in message
    assert "doesn't stop it" in message
    assert "keeps running" in message
    assert "3600 seconds" in message
    assert message.endswith(f"3600 seconds. {CORE_TIMEOUT_MESSAGE}")
    assert COMMAND_ID in message
    assert err.value.reason == CORE_TIMEOUT_MESSAGE
    assert isinstance(err.value.__cause__, TimeoutError)


def test_timeout_without_message():
    """A TimeoutError without a message leaves the error's own text, with nothing after it."""
    instance = mock.Mock(spec=EC2Instance, instance_id=INSTANCE_ID)
    instance.execute_command.side_effect = TimeoutError()

    with pytest.raises(IHRemoteCommandTimeout) as err:
        RemoteCommand(instance, timeout=60).run("sleep 120")

    assert str(err.value).endswith("executionTimeout of 3600 seconds.")


class FakeClock:
    """
    Time for core's waits, which keep a deadline on ``time.monotonic()``: ``sleep()`` moves the clock on at once.
    """

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: List[float] = []

    def monotonic(self) -> float:
        """:return: The current time."""
        return self.now

    def sleep(self, seconds: float) -> None:
        """
        :param seconds: How long to sleep: the clock moves on by as much.
        """
        self.sleeps.append(seconds)
        self.now += seconds


def test_timeout_with_core(instance, ssm_client):
    """
    With core's real wait, a deadline on ``time.monotonic()`` since infrahouse-core 1.11, a command still in progress
    after --timeout seconds raises the timeout error. It ends with core's own message, which names the command and
    its last status, and core's TimeoutError is its cause. The clock is fake, so the test knows every poll: core
    sleeps 1, 2, 4, 8, 16 seconds, then the 29 left, and gives up at the next poll, after 60 seconds exactly.
    """
    clock = FakeClock()
    with Stubber(ssm_client) as stubber:
        stubber.add_response("send_command", {"Command": {"CommandId": COMMAND_ID}})
        for _ in range(7):
            stubber.add_response(
                "get_command_invocation",
                {"CommandId": COMMAND_ID, "InstanceId": INSTANCE_ID, "Status": "InProgress", "ResponseCode": -1},
                {"CommandId": COMMAND_ID, "InstanceId": INSTANCE_ID},
            )
        with (
            mock.patch("infrahouse_core.aws.ec2_instance.monotonic", side_effect=clock.monotonic),
            mock.patch("infrahouse_core.aws.ec2_instance.sleep", side_effect=clock.sleep),
        ):
            with pytest.raises(IHRemoteCommandTimeout) as err:
                RemoteCommand(instance, timeout=60).run("sleep 120")
        stubber.assert_no_pending_responses()

    assert clock.sleeps == [1, 2, 4, 8, 16, 29]
    assert clock.now == 60
    assert str(err.value).startswith(
        f"Timed out waiting for the command on {INSTANCE_ID}: it didn't finish within 60 seconds, or wasn't"
        " delivered within 600 seconds. That doesn't stop it:"
    )
    assert type(err.value.__cause__) is TimeoutError  # pylint: disable=unidiomatic-typecheck
    assert str(err.value.__cause__) == CORE_TIMEOUT_MESSAGE
    assert COMMAND_ID in str(err.value)
    assert str(err.value).endswith(f" {CORE_TIMEOUT_MESSAGE}")


def test_send_timeout_with_core():
    """
    When SSM keeps refusing the command (InvalidInstanceId: the instance's agent isn't connected), core's real
    delivery wait gives up after 600 seconds. The error ends with core's message, which says the command was never
    delivered; there is no command ID to give. The SSM and EC2 clients are mocks: SendCommand always fails, and the
    instance is running, so core retries until its deadline.
    """
    ssm_client = mock.Mock()
    ssm_client.send_command.side_effect = ClientError(
        {"Error": {"Code": "InvalidInstanceId", "Message": "Instances not in a valid state"}}, "SendCommand"
    )
    ec2_client = mock.Mock()
    ec2_client.describe_instances.return_value = {
        "Reservations": [{"Instances": [{"InstanceId": INSTANCE_ID, "State": {"Name": "running", "Code": 16}}]}]
    }
    session = mock.Mock(spec=boto3.Session)
    session.client.side_effect = lambda service, **kwargs: {"ssm": ssm_client, "ec2": ec2_client}[service]
    clock = FakeClock()

    with (
        mock.patch("infrahouse_core.aws.ec2_instance.monotonic", side_effect=clock.monotonic),
        mock.patch("infrahouse_core.aws.ec2_instance.sleep", side_effect=clock.sleep),
    ):
        with pytest.raises(IHRemoteCommandTimeout) as err:
            RemoteCommand(EC2Instance(instance_id=INSTANCE_ID, session=session), timeout=60).run("uname -r")

    assert clock.now == 600
    assert ssm_client.get_command_invocation.call_count == 0
    assert str(err.value).endswith(
        f" SSM could not send a command to {INSTANCE_ID} in 600 seconds: it still answers InvalidInstanceId"
        " (the instance or its SSM agent is not ready)."
    )


@pytest.mark.parametrize("state", ["terminated", "shutting-down"])
def test_terminated_instance(instance, ssm_stubber, ec2_client, state):
    """
    SSM refuses a command for a terminated instance (InvalidInstanceId), and core, finding the instance terminated
    or shutting down, raises a RuntimeError instead of retrying. That becomes an error naming the instance, chained.
    """
    ssm_stubber.add_client_error(
        "send_command",
        "InvalidInstanceId",
        expected_params={
            "InstanceIds": [INSTANCE_ID],
            "DocumentName": "AWS-RunShellScript",
            "Parameters": {"commands": ["uname -r"]},
        },
    )
    with Stubber(ec2_client) as ec2_stubber:
        ec2_stubber.add_response(
            "describe_instances",
            {"Reservations": [{"Instances": [{"InstanceId": INSTANCE_ID, "State": {"Name": state, "Code": 48}}]}]},
            {"InstanceIds": [INSTANCE_ID]},
        )
        with pytest.raises(IHRemoteCommandNoResult) as err:
            RemoteCommand(instance, timeout=60).run("uname -r")
        ec2_stubber.assert_no_pending_responses()

    assert str(err.value).startswith(f"No result from {INSTANCE_ID}: ")
    assert state in str(err.value)
    assert "\n" not in str(err.value)
    assert type(err.value.__cause__) is RuntimeError  # pylint: disable=unidiomatic-typecheck


@pytest.mark.parametrize(
    "error",
    [
        EndpointConnectionError(endpoint_url="https://ssm.us-west-1.amazonaws.com/"),
        ClientError({"Error": {"Code": "AccessDeniedException", "Message": "not authorized"}}, "SendCommand"),
    ],
)
def test_aws_errors(error):
    """
    botocore's errors, a ClientError (AWS refused) or another (AWS unreachable, credentials that can't be refreshed),
    become an error that names the instance and keeps AWS's message, chained.
    """
    instance = mock.Mock(spec=EC2Instance, instance_id=INSTANCE_ID)
    instance.execute_command.side_effect = error

    with pytest.raises(IHRemoteCommandNoResult) as err:
        RemoteCommand(instance, timeout=60).run("uname -r")

    assert str(err.value) == f"No result from {INSTANCE_ID}: {error}"
    assert err.value.__cause__ is error
    assert isinstance(err.value, IHRemoteCommandError)


@pytest.mark.parametrize("error", [NotImplementedError("bug"), RecursionError("bug")])
def test_runtime_error_subclasses_propagate(error):
    """Only core's plain RuntimeError becomes an error of the command: its subclasses are bugs, raised as they are."""
    instance = mock.Mock(spec=EC2Instance, instance_id=INSTANCE_ID)
    instance.execute_command.side_effect = error

    with pytest.raises(type(error)):
        RemoteCommand(instance, timeout=60).run("uname -r")


@pytest.mark.parametrize("timeout", [0, -1, 3601])
def test_timeout_out_of_range(timeout):
    """
    A timeout under 1 second is refused: it gives the command no time, core's deadline passes at its first poll. So
    is one over AWS-RunShellScript's executionTimeout (3600 seconds), which stops the command first.
    """
    with pytest.raises(ValueError):
        RemoteCommand(mock.Mock(spec=EC2Instance), timeout=timeout)


def test_output_not_logged(instance, ssm_stubber, caplog):
    """
    Core logs a failed command's stdout and stderr (and a successful one's at DEBUG). ``ih-ec2 exec`` prints them
    itself, so those records are dropped while it runs, and the output appears once. Core's other records stay.
    """
    _queue(ssm_stubber, "false", "Failed", 2, stdout=STDOUT, stderr=STDERR)

    with caplog.at_level(logging.DEBUG):
        RemoteCommand(instance, timeout=60).run("false")

    assert STDOUT.strip() not in caplog.text
    assert STDERR.strip() not in caplog.text
    assert "Command failed with exit code 2" in caplog.text


def _queue_invocation_not_yet_available(stubber: Stubber, command: str) -> None:
    """
    Queue a ``SendCommand`` of ``command``, one ``InvocationDoesNotExist``, then a successful invocation: SSM often
    has no invocation yet right after ``SendCommand``.

    :param stubber: The SSM client's stubber.
    :param command: The command.
    """
    stubber.add_response(
        "send_command",
        {"Command": {"CommandId": COMMAND_ID}},
        {"InstanceIds": [INSTANCE_ID], "DocumentName": "AWS-RunShellScript", "Parameters": {"commands": [command]}},
    )
    stubber.add_client_error(
        "get_command_invocation",
        "InvocationDoesNotExist",
        expected_params={"CommandId": COMMAND_ID, "InstanceId": INSTANCE_ID},
    )
    stubber.add_response(
        "get_command_invocation",
        {"Status": "Success", "ResponseCode": 0, "StandardOutputContent": "6.1.0\n", "StandardErrorContent": ""},
        {"CommandId": COMMAND_ID, "InstanceId": INSTANCE_ID},
    )


@pytest.mark.parametrize("debug", [False, True])
def test_invocation_retry_warning(instance, ssm_stubber, caplog, debug):
    """
    Core warns ``Invocation not yet available. Retrying.`` when SSM has no invocation yet, which is expected right
    after ``SendCommand``. Without debug the record is dropped while the command runs; with debug it stays. Core's
    other records stay either way.
    """
    _queue_invocation_not_yet_available(ssm_stubber, "uname -r")

    with mock.patch("infrahouse_core.aws.ec2_instance.sleep"), caplog.at_level(logging.DEBUG):
        result = RemoteCommand(instance, timeout=60, debug=debug).run("uname -r")

    assert result.exit_code == 0
    retries = [record for record in caplog.records if record.msg == CORE_INVOCATION_RETRY_MESSAGE]
    assert len(retries) == (1 if debug else 0)
    assert f"Command sent. ID: {COMMAND_ID}" in caplog.text


def test_core_logs_invocation_retry(instance, ssm_stubber, caplog):
    """
    The control for test_invocation_retry_warning: without RemoteCommand, core logs the retry at WARNING, with this
    message. If core changes it, one of the two tests fails.
    """
    _queue_invocation_not_yet_available(ssm_stubber, "uname -r")

    with mock.patch("infrahouse_core.aws.ec2_instance.sleep"), caplog.at_level(logging.DEBUG):
        instance.execute_command("uname -r")

    retries = [record for record in caplog.records if record.msg == CORE_INVOCATION_RETRY_MESSAGE]
    assert [record.levelno for record in retries] == [logging.WARNING]


def test_instance_not_ready_warning_kept(instance, ssm_stubber, ec2_client, caplog):
    """
    Without debug, core's ``Instance is not ready yet. Retrying in N seconds.`` warning stays: it is the one that
    tells the user why exec is waiting, while the instance's SSM agent isn't connected.
    """
    request = {"InstanceIds": [INSTANCE_ID], "DocumentName": "AWS-RunShellScript", "Parameters": {"commands": ["true"]}}
    ssm_stubber.add_client_error("send_command", "InvalidInstanceId", expected_params=request)
    _queue(ssm_stubber, "true", "Success", 0)
    with Stubber(ec2_client) as ec2_stubber:
        ec2_stubber.add_response(
            "describe_instances",
            {"Reservations": [{"Instances": [{"InstanceId": INSTANCE_ID, "State": {"Name": "running", "Code": 16}}]}]},
            {"InstanceIds": [INSTANCE_ID]},
        )
        with mock.patch("infrahouse_core.aws.ec2_instance.sleep"), caplog.at_level(logging.DEBUG):
            RemoteCommand(instance, timeout=60).run("true")

    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert [record.getMessage() for record in warnings] == ["Instance is not ready yet. Retrying in 3.0 seconds."]


def test_core_logs_output(instance, ssm_stubber, caplog):
    """
    The control for test_output_not_logged: without RemoteCommand, core does log the output. If core stops logging
    it, or logs it with other messages, one of these two tests fails.
    """
    _queue(ssm_stubber, "false", "Failed", 2, stdout=STDOUT, stderr=STDERR)

    with caplog.at_level(logging.DEBUG):
        instance.execute_command("false")

    assert STDOUT.strip() in caplog.text
    assert STDERR.strip() in caplog.text


def test_filter_removed(instance, ssm_stubber):
    """Core's logger has the same filters after run() as before, whether run() returned or raised."""
    filters = list(CORE_LOGGER.filters)
    _queue(ssm_stubber, "true", "Success", 0)

    RemoteCommand(instance, timeout=60).run("true")
    assert CORE_LOGGER.filters == filters

    failing = mock.Mock(spec=EC2Instance, instance_id=INSTANCE_ID)
    failing.execute_command.side_effect = TimeoutError(CORE_TIMEOUT_MESSAGE)
    with pytest.raises(IHRemoteCommandTimeout):
        RemoteCommand(failing, timeout=60).run("true")
    assert CORE_LOGGER.filters == filters


def test_output_limits_match_botocore():
    """The output limits RemoteCommand documents are those of botocore's model of GetCommandInvocation."""
    output = (
        botocore.session.get_session()
        .get_service_model("ssm")
        .operation_model("GetCommandInvocation")
        .output_shape.members
    )

    assert output["StandardOutputContent"].metadata["max"] == RemoteCommand.MAX_STDOUT == 24000
    assert output["StandardErrorContent"].metadata["max"] == RemoteCommand.MAX_STDERR == 8000


def test_echo(capsys):
    """echo() writes stdout to stdout and stderr to stderr, as they are: nothing added, nothing stripped."""
    CommandResult(INSTANCE_ID, 0, "line 1\nno newline", "warning\n").echo()

    captured = capsys.readouterr()
    assert captured.out == "line 1\nno newline"
    assert captured.err == "warning\n"
