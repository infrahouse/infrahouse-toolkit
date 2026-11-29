"""
Tests for ``ih-github runner register``: how the delivery is chosen, and what each outcome exits with.

``RegistrationTokenReceiver``, ``Secret``, ``requests.post`` and ``subprocess.run`` are mocked.
"""

from importlib import import_module
from subprocess import CalledProcessError
from unittest import mock

import pytest
from click.testing import CliRunner
from infrahouse_core.aws.exceptions import IHSecretNotFound
from infrahouse_core.registration_token_delivery import (
    IHAlreadyRegistered,
    IHTokenDeliveryFailed,
    IHTokenDeliveryTimeout,
    IHUnsafeDeliveryStorage,
)
from infrahouse_core.registration_token_delivery.receiver import DEFAULT_WAIT_SECONDS
from requests import HTTPError

from infrahouse_toolkit.cli.ih_github import ih_github
from infrahouse_toolkit.github_runner.tests.conftest import (
    FAKE_GITHUB_TOKEN,
    FAKE_REGISTRATION_TOKEN,
    RUNNER_UID,
    RUNNER_USER,
    FakeReceiver,
    TokenLeakCheck,
)

# The command's module. mock.patch() can't find it by name on Python 3.10: ih_github's attribute cmd_runner is the
# click group, not the cmd_runner package.
CMD = import_module("infrahouse_toolkit.cli.ih_github.cmd_runner.cmd_register")
URL = "https://github.com/infrahouse"
SECRET_NAME = "GH-reg-token-fake-i-0123456789abcdef0"


@pytest.fixture(name="cli")
def _cli(monkeypatch):
    """
    Run ``ih-github --debug runner <group options> register <options> URL``.

    ``setup_logging()`` is patched out, because it would replace pytest's log handlers. ``GITHUB_TOKEN`` is unset,
    so that only ``--github-token`` sets the GitHub token.
    """
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    def _run(group_options=(), register_options=()):
        with mock.patch("infrahouse_toolkit.cli.ih_github.setup_logging"):
            return CliRunner().invoke(
                ih_github,
                [
                    "--debug",
                    "runner",
                    *group_options,
                    "register",
                    "--actions-runner-code-path",
                    "/opt/actions-runner",
                    "--label",
                    "noble",
                    *register_options,
                    URL,
                ],
            )

    return _run


@pytest.fixture(name="receiver_class")
def _receiver_class():
    """``RegistrationTokenReceiver`` in the command, mocked: it makes a :class:`FakeReceiver`."""
    with mock.patch.object(CMD, "RegistrationTokenReceiver", return_value=FakeReceiver()) as receiver_class:
        yield receiver_class


@pytest.fixture(name="secret_class")
def _secret_class():
    """``Secret`` in the command, mocked: its secret holds the fake token."""
    with mock.patch.object(CMD, "Secret") as secret_class:
        secret_class.return_value.name = SECRET_NAME
        secret_class.return_value.value = FAKE_REGISTRATION_TOKEN
        yield secret_class


@pytest.fixture(name="github_api")
def _github_api():
    """``requests.post`` in the registration, mocked: GitHub issues the fake token."""
    with mock.patch("infrahouse_toolkit.github_runner.registration.post") as post:
        post.return_value.json.return_value = {"token": FAKE_REGISTRATION_TOKEN}
        yield post


# --- How the delivery is chosen ---


def test_default_github(cli, config_sh, caplog_debug, github_api, receiver_class, secret_class):
    """Today's invocation without --registration-token-secret: GitHub's API, with --github-token and --org."""
    result = cli(["--github-token", FAKE_GITHUB_TOKEN, "--org", "infrahouse"])

    assert result.exit_code == 0, result.output
    assert github_api.call_args.args[0] == "https://api.github.com/orgs/infrahouse/actions/runners/registration-token"
    receiver_class.assert_not_called()
    secret_class.assert_not_called()
    TokenLeakCheck(FAKE_REGISTRATION_TOKEN).assert_only_in_environment(config_sh, caplog_debug.records, result.output)
    TokenLeakCheck(FAKE_GITHUB_TOKEN).assert_not_in(caplog_debug.records, result.output)


def test_default_secret(cli, config_sh, caplog_debug, receiver_class, secret_class):
    """Today's invocation with --registration-token-secret, as Puppet runs it: the secret, deleted after."""
    result = cli(["--registration-token-secret", SECRET_NAME, "--org", "infrahouse"])

    assert result.exit_code == 0, result.output
    secret_class.assert_called_once_with(SECRET_NAME)
    secret_class.return_value.delete.assert_called_once_with(force=True)
    receiver_class.assert_not_called()
    TokenLeakCheck(FAKE_REGISTRATION_TOKEN).assert_only_in_environment(config_sh, caplog_debug.records, result.output)


@pytest.mark.parametrize(
    "register_options, wait_seconds",
    [
        (["--registration-token-delivery", "ssm", "--runner-user", RUNNER_USER], DEFAULT_WAIT_SECONDS),
        (["--registration-token-delivery", "ssm", "--runner-user", RUNNER_USER, "--registration-token-wait", "42"], 42),
        (["--registration-token-delivery", "ssm", "--runner-user", RUNNER_USER, "--registration-token-wait", "0"], 0),
    ],
)
def test_ssm(
    cli, config_sh, caplog_debug, receiver_class, secret_class, euid, runner_user, register_options, wait_seconds
):
    """
    SSM, as root: the receiver waits the given budget, the receiver's own by default; config.sh runs inside its block,
    as --runner-user, without RUNNER_ALLOW_RUNASROOT.
    """
    euid.return_value = 0

    result = cli(register_options=register_options)

    assert result.exit_code == 0, result.output
    receiver_class.assert_called_once_with(wait_seconds=wait_seconds)
    receiver = receiver_class.return_value
    assert receiver.entered and receiver.completed and receiver.exit_error is None
    secret_class.assert_not_called()
    TokenLeakCheck(FAKE_REGISTRATION_TOKEN).assert_only_in_environment(config_sh, caplog_debug.records, result.output)
    assert config_sh.call_args.kwargs["user"] == RUNNER_UID
    assert config_sh.call_args.kwargs["umask"] == 0o022


def test_explicit_secret(cli, config_sh, secret_class):
    """--registration-token-delivery secret with --registration-token-secret."""
    result = cli(["--registration-token-secret", SECRET_NAME], ["--registration-token-delivery", "secret"])

    assert result.exit_code == 0, result.output
    secret_class.assert_called_once_with(SECRET_NAME)
    config_sh.assert_called_once()


def test_explicit_github(cli, config_sh, github_api):
    """--registration-token-delivery github."""
    result = cli(
        ["--github-token", FAKE_GITHUB_TOKEN, "--org", "infrahouse"], ["--registration-token-delivery", "github"]
    )

    assert result.exit_code == 0, result.output
    github_api.assert_called_once()
    config_sh.assert_called_once()


@pytest.mark.parametrize(
    "group_options, register_options, message",
    [
        (
            ["--registration-token-secret", SECRET_NAME],
            ["--registration-token-delivery", "ssm", "--runner-user", RUNNER_USER],
            "contradicts",
        ),
        (["--registration-token-secret", SECRET_NAME], ["--registration-token-delivery", "github"], "contradicts"),
        ([], ["--registration-token-delivery", "secret"], "needs the runner group's --registration-token-secret"),
        ([], ["--registration-token-wait", "10"], "applies only to --registration-token-delivery ssm"),
        (
            ["--registration-token-secret", SECRET_NAME],
            ["--registration-token-wait", "10"],
            "applies only to --registration-token-delivery ssm",
        ),
        ([], ["--registration-token-delivery", "github", "--registration-token-wait", "10"], "applies only"),
        ([], ["--registration-token-delivery", "ssm"], "needs --runner-user"),
        ([], ["--registration-token-delivery", "parameter-store"], "Invalid value"),
        (
            [],
            ["--registration-token-delivery", "ssm", "--runner-user", RUNNER_USER, "--registration-token-wait", "nan"],
            "not a finite number of seconds",
        ),
        (
            [],
            ["--registration-token-delivery", "ssm", "--runner-user", RUNNER_USER, "--registration-token-wait", "inf"],
            "not a finite number of seconds",
        ),
        (
            [],
            ["--registration-token-delivery", "ssm", "--runner-user", RUNNER_USER, "--registration-token-wait", "-1"],
            "Invalid value",
        ),
    ],
)
def test_usage_errors(
    cli, config_sh, github_api, receiver_class, secret_class, group_options, register_options, message
):
    """Contradictory or invalid options are a usage error, and nothing runs."""
    result = cli(group_options, register_options)

    assert result.exit_code == 2, result.output
    assert message in result.output
    config_sh.assert_not_called()
    github_api.assert_not_called()
    receiver_class.assert_not_called()
    secret_class.assert_not_called()


# --- SSM outcomes ---


def test_ssm_already_registered(cli, config_sh, caplog_debug, receiver_class, euid, runner_user):
    """The marker: success, with an info message, and config.sh doesn't run."""
    euid.return_value = 0
    receiver_class.return_value = FakeReceiver(error=IHAlreadyRegistered("/run/gha-registration/registered exists."))

    result = cli(register_options=["--registration-token-delivery", "ssm", "--runner-user", RUNNER_USER])

    assert result.exit_code == 0, result.output
    config_sh.assert_not_called()
    assert any(
        record.levelname == "INFO" and "registered exists" in record.getMessage() for record in caplog_debug.records
    )


@pytest.mark.parametrize(
    "error",
    [
        IHTokenDeliveryTimeout("No registration token was delivered in 300 seconds."),
        IHUnsafeDeliveryStorage("/run/gha-registration is tmpfs, not ramfs."),
        IHTokenDeliveryFailed("The delivered ciphertext doesn't decrypt to a registration token."),
    ],
)
def test_ssm_delivery_fails(cli, config_sh, caplog_debug, receiver_class, error, euid, runner_user):
    """A timeout, unsafe storage or a failed delivery: a non-zero exit with the reason, and config.sh doesn't run."""
    euid.return_value = 0
    receiver_class.return_value = FakeReceiver(error=error)

    result = cli(register_options=["--registration-token-delivery", "ssm", "--runner-user", RUNNER_USER])

    assert result.exit_code == 1, result.output
    config_sh.assert_not_called()
    assert any(record.levelname == "ERROR" and str(error) in record.getMessage() for record in caplog_debug.records)


def test_ssm_config_fails(cli, config_sh, caplog_debug, receiver_class, euid, runner_user):
    """config.sh fails: a non-zero exit, and the block ended with the error, so the receiver leaves no marker."""
    euid.return_value = 0
    config_sh.side_effect = CalledProcessError(1, ["/opt/actions-runner/config.sh"])

    result = cli(register_options=["--registration-token-delivery", "ssm", "--runner-user", RUNNER_USER])

    assert result.exit_code == 1, result.output
    receiver = receiver_class.return_value
    assert isinstance(receiver.exit_error, CalledProcessError) and not receiver.completed
    TokenLeakCheck(FAKE_REGISTRATION_TOKEN).assert_not_in(caplog_debug.records, result.output)


# --- Secret outcomes ---


def test_secret_config_fails(cli, config_sh, caplog_debug, secret_class):
    """config.sh fails: a non-zero exit, and the secret stays for the next run."""
    config_sh.side_effect = CalledProcessError(1, ["/opt/actions-runner/config.sh"])

    result = cli(["--registration-token-secret", SECRET_NAME])

    assert result.exit_code == 1, result.output
    secret_class.return_value.delete.assert_not_called()
    TokenLeakCheck(FAKE_REGISTRATION_TOKEN).assert_not_in(caplog_debug.records, result.output)


def test_secret_delete_fails(cli, config_sh, caplog_debug, secret_class):
    """A failed delete after a registration warns, and the command succeeds."""
    secret_class.return_value.delete.side_effect = IHSecretNotFound(f"Secret not found: {SECRET_NAME}")

    result = cli(["--registration-token-secret", SECRET_NAME])

    assert result.exit_code == 0, result.output
    config_sh.assert_called_once()
    assert any(record.levelname == "WARNING" for record in caplog_debug.records)
    TokenLeakCheck(FAKE_REGISTRATION_TOKEN).assert_not_in(caplog_debug.records, result.output)


def test_secret_missing(cli, config_sh, secret_class):
    """No secret: a non-zero exit, and config.sh doesn't run."""
    type(secret_class.return_value).value = mock.PropertyMock(side_effect=IHSecretNotFound("Secret not found: x"))

    result = cli(["--registration-token-secret", SECRET_NAME])

    assert result.exit_code == 1, result.output
    config_sh.assert_not_called()


# --- GitHub outcomes ---


def test_github_api_fails(cli, config_sh, caplog_debug, github_api):
    """The GitHub API call fails: a non-zero exit, and config.sh doesn't run."""
    github_api.return_value.raise_for_status.side_effect = HTTPError("401 Client Error: Unauthorized for url: x")

    result = cli(["--github-token", FAKE_GITHUB_TOKEN, "--org", "infrahouse"])

    assert result.exit_code == 1, result.output
    config_sh.assert_not_called()
    TokenLeakCheck(FAKE_GITHUB_TOKEN).assert_not_in(caplog_debug.records, result.output)


def test_secret_runner_user(cli, config_sh, caplog_debug, secret_class, euid, runner_user):
    """The secret path with --runner-user, as root: config.sh runs as that user."""
    euid.return_value = 0

    result = cli(["--registration-token-secret", SECRET_NAME], ["--runner-user", runner_user])

    assert result.exit_code == 0, result.output
    assert config_sh.call_args.kwargs["user"] == RUNNER_UID
    secret_class.return_value.delete.assert_called_once_with(force=True)
    TokenLeakCheck(FAKE_REGISTRATION_TOKEN).assert_only_in_environment(config_sh, caplog_debug.records, result.output)


def test_config_sh_missing(cli, config_sh, caplog_debug, secret_class):
    """config.sh can't be started: a non-zero exit with a clean message, and the secret stays."""
    config_sh.side_effect = FileNotFoundError(2, "No such file or directory", "/opt/actions-runner/config.sh")

    result = cli(["--registration-token-secret", SECRET_NAME])

    assert result.exit_code == 1, result.output
    assert any(
        record.levelname == "ERROR"
        and record.getMessage()
        == "Can't register the runner: Can't run /opt/actions-runner/config.sh: No such file or directory."
        for record in caplog_debug.records
    )
    secret_class.return_value.delete.assert_not_called()
    TokenLeakCheck(FAKE_REGISTRATION_TOKEN).assert_not_in(caplog_debug.records, result.output)
