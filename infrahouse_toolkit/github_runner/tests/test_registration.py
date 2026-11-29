"""
Tests for :class:`RunnerRegistration`: the three ways to get a registration token, and SIGTERM.

``subprocess.run`` is mocked, so ``config.sh`` never runs. The SSM delivery tests use a real
:class:`~infrahouse_core.registration_token_delivery.RegistrationTokenReceiver` over a temporary directory, so that
the key, the ciphertext and the marker are real files.
"""

import os
import signal
from subprocess import CalledProcessError
from unittest import mock

import pytest
from botocore.exceptions import ClientError
from infrahouse_core.aws.exceptions import IHSecretNotFound
from infrahouse_core.registration_token_delivery import (
    IHAlreadyRegistered,
    IHTokenDeliveryTimeout,
)

from infrahouse_toolkit.github_runner.exceptions import IHRunnerRegistrationError
from infrahouse_toolkit.github_runner.registration import RunnerRegistration
from infrahouse_toolkit.github_runner.tests.conftest import (
    FAKE_GITHUB_TOKEN,
    FAKE_REGISTRATION_TOKEN,
    RUNNER_GID,
    RUNNER_GROUPS,
    RUNNER_UID,
    RUNNER_USER,
    FakeReceiver,
    TokenLeakCheck,
)

URL = "https://github.com/infrahouse"


@pytest.fixture(name="registration")
def _registration() -> RunnerRegistration:
    """A registration with two labels."""
    return RunnerRegistration("/opt/actions-runner", URL, ["noble", "instance_id:i-0123456789abcdef0"])


@pytest.fixture(name="make_secret")
def _make_secret():
    """Make a mocked :class:`Secret` with a given value."""

    def _make(value=FAKE_REGISTRATION_TOKEN) -> mock.Mock:
        secret = mock.Mock()
        secret.name = "GH-reg-token-fake-i-0123456789abcdef0"
        secret.value = value
        return secret

    return _make


def test_config_command(registration):
    """The command line is today's, without --token."""
    assert registration.config_command == [
        "/opt/actions-runner/config.sh",
        "--url",
        URL,
        "--unattended",
        "--disableupdate",
        "--labels",
        "noble,instance_id:i-0123456789abcdef0",
    ]


def test_config_command_no_labels():
    """Without labels there is no --labels."""
    assert RunnerRegistration("/opt/actions-runner", URL).config_command == [
        "/opt/actions-runner/config.sh",
        "--url",
        URL,
        "--unattended",
        "--disableupdate",
    ]


# --- The user config.sh runs as ---


def test_no_runner_user(make_secret, registration, config_sh, caplog_debug):
    """Without runner_user, config.sh runs as the command does, as today: no user, group or umask options."""
    registration.register_with_secret(make_secret())

    TokenLeakCheck(FAKE_REGISTRATION_TOKEN).assert_only_in_environment(config_sh, caplog_debug.records)
    assert set(config_sh.call_args.kwargs) == {"check", "env"}


def test_no_runner_user_as_root(make_secret, registration, config_sh, caplog_debug, euid):
    """Without runner_user, as root: config.sh runs as root, so RUNNER_ALLOW_RUNASROOT is set."""
    euid.return_value = 0

    registration.register_with_secret(make_secret())

    TokenLeakCheck(FAKE_REGISTRATION_TOKEN).assert_only_in_environment(config_sh, caplog_debug.records, as_root=True)
    assert set(config_sh.call_args.kwargs) == {"check", "env"}


def test_runner_user_as_root(config_sh, caplog_debug, delivery, euid, runner_user):
    """
    As root, on the SSM path: config.sh runs as the runner user, with its groups and umask 022, and without
    RUNNER_ALLOW_RUNASROOT. The token is still only in its environment, and the delivery is cleaned up.
    """
    euid.return_value = 0

    RunnerRegistration("/opt/actions-runner", URL, runner_user=runner_user).register_with_delivery(delivery.receiver)

    TokenLeakCheck(FAKE_REGISTRATION_TOKEN).assert_only_in_environment(config_sh, caplog_debug.records, as_root=False)
    kwargs = config_sh.call_args.kwargs
    assert kwargs["user"] == RUNNER_UID
    assert kwargs["group"] == RUNNER_GID
    assert kwargs["extra_groups"] == RUNNER_GROUPS
    assert kwargs["umask"] == 0o022
    assert not delivery.key.exists() and not delivery.ciphertext.exists() and delivery.marker.exists()


def test_runner_user_root(make_secret, config_sh, caplog_debug, euid, runner_user):
    """runner_user root: config.sh runs as root, so RUNNER_ALLOW_RUNASROOT is set."""
    euid.return_value = 0

    RunnerRegistration("/opt/actions-runner", URL, runner_user="root").register_with_secret(make_secret())

    TokenLeakCheck(FAKE_REGISTRATION_TOKEN).assert_only_in_environment(config_sh, caplog_debug.records, as_root=True)
    assert config_sh.call_args.kwargs["user"] == 0


def test_runner_user_is_current_user(make_secret, config_sh, caplog_debug, euid, runner_user):
    """Not root, runner_user is the command's own user: config.sh runs as it, without changing groups."""
    euid.return_value = RUNNER_UID

    RunnerRegistration("/opt/actions-runner", URL, runner_user=runner_user).register_with_secret(make_secret())

    TokenLeakCheck(FAKE_REGISTRATION_TOKEN).assert_only_in_environment(config_sh, caplog_debug.records)
    kwargs = config_sh.call_args.kwargs
    assert kwargs["user"] == RUNNER_UID and kwargs["umask"] == 0o022
    assert "group" not in kwargs and "extra_groups" not in kwargs


@pytest.mark.parametrize("user", [RUNNER_USER, "nobody-such-user"])
def test_runner_user_unusable(config_sh, runner_user, user):
    """
    Another user without root, or a user that doesn't exist: an error before the token is taken, so the delivery
    stays for the next run.
    """
    receiver = FakeReceiver()

    with pytest.raises(IHRunnerRegistrationError):
        RunnerRegistration("/opt/actions-runner", URL, runner_user=user).register_with_delivery(receiver)

    assert not receiver.entered
    config_sh.assert_not_called()


def test_config_sh_missing(registration, config_sh, caplog_debug, delivery):
    """config.sh can't be started: a clean error, the delivery is cleaned up and no marker is left."""
    config_sh.side_effect = FileNotFoundError(2, "No such file or directory", "/opt/actions-runner/config.sh")

    with pytest.raises(IHRunnerRegistrationError) as err:
        registration.register_with_delivery(delivery.receiver)

    assert str(err.value) == "Can't run /opt/actions-runner/config.sh: No such file or directory."
    assert err.value.__cause__ is None
    assert not delivery.key.exists() and not delivery.ciphertext.exists() and not delivery.marker.exists()
    TokenLeakCheck(FAKE_REGISTRATION_TOKEN).assert_not_in(caplog_debug.records)


# --- SSM delivery ---


def test_delivery(registration, config_sh, caplog_debug, delivery):
    """The delivered token reaches config.sh only in its environment; the key and ciphertext go, the marker stays."""
    registration.register_with_delivery(delivery.receiver)

    TokenLeakCheck(FAKE_REGISTRATION_TOKEN).assert_only_in_environment(config_sh, caplog_debug.records)
    assert not delivery.key.exists()
    assert not delivery.ciphertext.exists()
    assert delivery.marker.exists()


def test_delivery_registration_fails(registration, config_sh, caplog_debug, delivery):
    """config.sh fails: the key and ciphertext go, and no marker is left."""
    config_sh.side_effect = CalledProcessError(1, ["/opt/actions-runner/config.sh"])

    with pytest.raises(CalledProcessError) as err:
        registration.register_with_delivery(delivery.receiver)

    assert FAKE_REGISTRATION_TOKEN not in str(err.value)
    TokenLeakCheck(FAKE_REGISTRATION_TOKEN).assert_not_in(caplog_debug.records)
    assert not delivery.key.exists()
    assert not delivery.ciphertext.exists()
    assert not delivery.marker.exists()


def test_delivery_already_registered(registration, config_sh, delivery):
    """With the marker, the receiver refuses and config.sh doesn't run."""
    delivery.marker.touch()

    with pytest.raises(IHAlreadyRegistered):
        registration.register_with_delivery(delivery.receiver)

    config_sh.assert_not_called()


def test_delivery_timeout(registration, config_sh, delivery):
    """No ciphertext in time: a timeout, config.sh doesn't run, the key goes."""
    delivery.ciphertext.unlink()

    with pytest.raises(IHTokenDeliveryTimeout):
        registration.register_with_delivery(delivery.receiver)

    config_sh.assert_not_called()
    assert not delivery.key.exists()


def test_delivery_sigterm(registration, config_sh, caplog_debug, delivery, sigterm_sentinel):
    """
    SIGTERM while config.sh runs exits through SystemExit: the receiver deletes the key and the ciphertext and leaves
    no marker, and the previous SIGTERM handler is back afterwards.
    """
    handlers = []

    def _terminated(*_args, **_kwargs):
        handlers.append(signal.getsignal(signal.SIGTERM))
        os.kill(os.getpid(), signal.SIGTERM)

    config_sh.side_effect = _terminated

    with pytest.raises(SystemExit) as err:
        registration.register_with_delivery(delivery.receiver)

    assert err.value.code == 128 + signal.SIGTERM
    assert handlers and handlers[0] is not sigterm_sentinel.handler
    assert sigterm_sentinel.calls == [], "The SIGTERM reached the previous handler, not RunnerRegistration's."
    assert signal.getsignal(signal.SIGTERM) is sigterm_sentinel.handler
    assert not delivery.key.exists()
    assert not delivery.ciphertext.exists()
    assert not delivery.marker.exists()
    TokenLeakCheck(FAKE_REGISTRATION_TOKEN).assert_not_in(caplog_debug.records)


def test_sigterm_handler_restored_after_success(registration, config_sh, sigterm_sentinel):
    """After a registration, SIGTERM goes to the previous handler again."""
    registration.register_with_delivery(FakeReceiver())

    config_sh.assert_called_once()
    assert signal.getsignal(signal.SIGTERM) is sigterm_sentinel.handler


def test_sigterm_handler_restored_after_failure(registration, config_sh, sigterm_sentinel):
    """After a failed registration, SIGTERM goes to the previous handler again."""
    config_sh.side_effect = CalledProcessError(1, ["config.sh"])

    receiver = FakeReceiver()

    with pytest.raises(CalledProcessError):
        registration.register_with_delivery(receiver)

    assert isinstance(receiver.exit_error, CalledProcessError)
    assert not receiver.completed
    assert signal.getsignal(signal.SIGTERM) is sigterm_sentinel.handler


# --- The secret ---


def test_secret(make_secret, registration, config_sh, caplog_debug):
    """The secret's token reaches config.sh only in its environment, and the secret is deleted after."""
    secret = make_secret()
    calls = mock.Mock()
    calls.attach_mock(config_sh, "run")
    calls.attach_mock(secret.delete, "delete")

    registration.register_with_secret(secret)

    TokenLeakCheck(FAKE_REGISTRATION_TOKEN).assert_only_in_environment(config_sh, caplog_debug.records)
    assert [call[0] for call in calls.mock_calls] == ["run", "delete"]
    secret.delete.assert_called_once_with(force=True)


def test_secret_registration_fails(make_secret, registration, config_sh, caplog_debug):
    """config.sh fails: the secret stays, for the next run."""
    config_sh.side_effect = CalledProcessError(1, ["config.sh"])
    secret = make_secret()

    with pytest.raises(CalledProcessError):
        registration.register_with_secret(secret)

    secret.delete.assert_not_called()
    TokenLeakCheck(FAKE_REGISTRATION_TOKEN).assert_not_in(caplog_debug.records)


@pytest.mark.parametrize(
    "error",
    [
        ClientError({"Error": {"Code": "AccessDeniedException", "Message": "denied"}}, "DeleteSecret"),
        IHSecretNotFound("Secret not found: GH-reg-token-fake-i-0123456789abcdef0"),
    ],
)
def test_secret_delete_fails(make_secret, registration, config_sh, caplog_debug, error):
    """A failed delete after a registration only warns."""
    secret = make_secret()
    secret.delete.side_effect = error

    registration.register_with_secret(secret)

    config_sh.assert_called_once()
    warnings = [record for record in caplog_debug.records if record.levelname == "WARNING"]
    assert len(warnings) == 1
    assert secret.name in warnings[0].getMessage()
    TokenLeakCheck(FAKE_REGISTRATION_TOKEN).assert_not_in(caplog_debug.records)


@pytest.mark.parametrize("value", [{"token": FAKE_REGISTRATION_TOKEN}, "", f"{FAKE_REGISTRATION_TOKEN}\n"])
def test_secret_not_a_token(make_secret, registration, config_sh, value):
    """A value that isn't a token: an error that doesn't hold the value; config.sh doesn't run, the secret stays."""
    secret = make_secret(value)

    with pytest.raises(IHRunnerRegistrationError) as err:
        registration.register_with_secret(secret)

    assert FAKE_REGISTRATION_TOKEN not in str(err.value)
    config_sh.assert_not_called()
    secret.delete.assert_not_called()


def test_secret_not_found(registration, config_sh):
    """No secret: the error propagates and config.sh doesn't run."""
    secret = mock.Mock()
    type(secret).value = mock.PropertyMock(side_effect=IHSecretNotFound("Secret not found: fake"))

    with pytest.raises(IHSecretNotFound):
        registration.register_with_secret(secret)

    config_sh.assert_not_called()
    secret.delete.assert_not_called()


# --- GitHub API ---


def test_github(registration, config_sh, caplog_debug):
    """GitHub's token reaches config.sh only in its environment; the GitHub token is in no log either."""
    with mock.patch("infrahouse_toolkit.github_runner.registration.post") as post:
        post.return_value.json.return_value = {"token": FAKE_REGISTRATION_TOKEN, "expires_at": "2026-11-29T00:00:00Z"}
        registration.register_with_github("infrahouse", FAKE_GITHUB_TOKEN)

    post.assert_called_once()
    assert post.call_args.args[0] == "https://api.github.com/orgs/infrahouse/actions/runners/registration-token"
    assert post.call_args.kwargs["headers"]["Authorization"] == f"Bearer {FAKE_GITHUB_TOKEN}"
    TokenLeakCheck(FAKE_REGISTRATION_TOKEN).assert_only_in_environment(config_sh, caplog_debug.records)
    TokenLeakCheck(FAKE_GITHUB_TOKEN).assert_not_in(caplog_debug.records)
    assert FAKE_GITHUB_TOKEN not in repr(config_sh.call_args)


def test_github_no_token(registration, config_sh):
    """GitHub's response has no token: an error, and config.sh doesn't run."""
    with mock.patch("infrahouse_toolkit.github_runner.registration.post") as post:
        post.return_value.json.return_value = {"message": "Not Found"}
        with pytest.raises(IHRunnerRegistrationError):
            registration.register_with_github("infrahouse", FAKE_GITHUB_TOKEN)

    config_sh.assert_not_called()
