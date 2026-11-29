"""
Fixtures for the runner registration tests.

Every value that looks like a credential here is fake.
"""

import logging
import signal
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Iterator, List
from unittest import mock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from infrahouse_core.registration_token_delivery import (
    DeliveryProtocol,
    RegistrationTokenReceiver,
)
from infrahouse_core.registration_token_delivery.protocol import (
    CIPHERTEXT_FILE,
    KEY_FILE,
    MARKER_FILE,
)

from infrahouse_toolkit.github_runner.registration import TOKEN_VARIABLE

#: A fake registration token. Long and unique, so that a substring search for it can't match by accident.
FAKE_REGISTRATION_TOKEN = "FAKEREGISTRATIONTOKEN0123456789ABCDEFGHIJ"
#: A fake GitHub token.
FAKE_GITHUB_TOKEN = "fake-github-token-for-tests-0123456789"
#: The environment ``config.sh`` gets, apart from the token.
CONFIG_ENVIRONMENT = {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "RUNNER_ALLOW_RUNASROOT": "microsoft_sux",
}


class TokenLeakCheck:  # pylint: disable=too-few-public-methods
    """
    Check that a secret value reached ``config.sh`` only in its environment, and is nowhere else.

    :param secret_value: The value.
    """

    def __init__(self, secret_value: str):
        self._secret_value = secret_value

    def assert_only_in_environment(self, run: mock.Mock, records: List[logging.LogRecord], output: str = "") -> None:
        """
        Assert that ``config.sh`` ran once, with the value in :data:`TOKEN_VARIABLE` and in none of its argv; and
        that the value is in no log record and not in the command's output.

        :param run: The mocked ``subprocess.run``.
        :param records: The log records (``caplog.records``).
        :param output: The command's output.
        """
        run.assert_called_once()
        argv = run.call_args.args[0]
        assert all(self._secret_value not in argument for argument in argv), argv
        env = run.call_args.kwargs["env"]
        assert env == {**CONFIG_ENVIRONMENT, TOKEN_VARIABLE: self._secret_value}
        other_kwargs = {key: value for key, value in run.call_args.kwargs.items() if key != "env"}
        assert self._secret_value not in repr(other_kwargs)
        assert run.call_args.kwargs["check"] is True
        self.assert_not_in(records, output)

    def assert_not_in(self, records: List[logging.LogRecord], output: str = "") -> None:
        """
        Assert that the value is in no log record, its arguments or its traceback, and not in the output.

        :param records: The log records (``caplog.records``).
        :param output: The command's output.
        """
        assert records, "No log records were captured: is the log level DEBUG?"
        for record in records:
            assert self._secret_value not in record.getMessage(), record.getMessage()
            assert self._secret_value not in repr(record.args)
            assert self._secret_value not in (record.exc_text or "")
        assert self._secret_value not in output


class FakeReceiver:
    """
    A stand-in for :class:`RegistrationTokenReceiver`: yields a token, or raises on entering, and records how the
    block ended.

    :param token: The token to yield.
    :param error: The exception to raise instead of yielding.
    """

    def __init__(self, token: str = FAKE_REGISTRATION_TOKEN, error: Exception = None):
        self._token = token
        self._error = error
        self.entered = False
        self.exit_error = None
        self.completed = False

    @contextmanager
    def registration_token(self) -> Iterator[str]:
        """
        Yield the token, or raise the error.
        """
        if self._error:
            raise self._error
        self.entered = True
        try:
            yield self._token
            self.completed = True
        except BaseException as err:
            self.exit_error = err
            raise


@pytest.fixture(name="caplog_debug")
def _caplog_debug(caplog):
    """``caplog``, capturing DEBUG and up."""
    caplog.set_level(logging.DEBUG)
    return caplog


@pytest.fixture(name="config_sh")
def _config_sh():
    """``subprocess.run``, mocked: ``config.sh`` doesn't run."""
    with mock.patch("infrahouse_toolkit.github_runner.registration.subprocess.run") as run:
        yield run


@pytest.fixture(name="sigterm_sentinel")
def _sigterm_sentinel():
    """
    A SIGTERM handler that records the signal, installed for the test, so that a SIGTERM the code under test fails
    to catch can't kill pytest. Restores the handler pytest had.
    """
    calls = []
    previous = signal.signal(signal.SIGTERM, lambda signum, frame: calls.append(signum))
    try:
        yield SimpleNamespace(calls=calls, handler=signal.getsignal(signal.SIGTERM))
    finally:
        signal.signal(signal.SIGTERM, previous)


@pytest.fixture(name="delivery")
def _delivery(tmp_path):
    """
    A real :class:`RegistrationTokenReceiver` with a delivery in a temporary directory: an instance key, and the fake
    token encrypted to it. The mount table says the directory is a ramfs, and the receiver believes it runs as root.
    """
    delivery_dir = tmp_path / "gha-registration"
    delivery_dir.mkdir(mode=0o700)
    mounts = tmp_path / "mounts"
    mounts.write_text(f"ramfs {delivery_dir} ramfs rw,relatime,mode=700 0 0\n", encoding="utf-8")

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    (delivery_dir / KEY_FILE).write_bytes(
        private_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    (delivery_dir / CIPHERTEXT_FILE).write_bytes(
        private_key.public_key().encrypt(FAKE_REGISTRATION_TOKEN.encode("ascii"), DeliveryProtocol.oaep_padding())
    )

    receiver = RegistrationTokenReceiver(
        wait_seconds=0,
        poll_seconds=1,
        delivery_dir=str(delivery_dir),
        lock_file=str(tmp_path / "gha-registration.lock"),
        mounts_file=str(mounts),
    )
    with mock.patch("infrahouse_core.registration_token_delivery.receiver.os.geteuid", return_value=0):
        yield SimpleNamespace(
            receiver=receiver,
            key=delivery_dir / KEY_FILE,
            ciphertext=delivery_dir / CIPHERTEXT_FILE,
            marker=delivery_dir / MARKER_FILE,
        )


@pytest.fixture(name="no_github_api", autouse=True)
def _no_github_api():
    """No test reaches the GitHub API: a test that needs it patches ``post`` itself."""
    with mock.patch(
        "infrahouse_toolkit.github_runner.registration.post", side_effect=AssertionError("Unexpected GitHub API call")
    ):
        yield
