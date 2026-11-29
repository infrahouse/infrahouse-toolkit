"""
Register a self-hosted GitHub Actions runner with ``config.sh``.

:class:`RunnerRegistration` gets a registration token in one of three ways and runs ``config.sh`` with it:

* :meth:`RunnerRegistration.register_with_delivery`: the token the pool's registration Lambda delivered over SSM,
  encrypted to a key the instance made for the delivery
  (:class:`~infrahouse_core.registration_token_delivery.RegistrationTokenReceiver`);
* :meth:`RunnerRegistration.register_with_secret`: the token in a Secrets Manager secret, which is deleted after a
  successful registration;
* :meth:`RunnerRegistration.register_with_github`: a token the GitHub API issues for a GitHub token.

On every path the token reaches ``config.sh`` only in the environment variable ``ACTIONS_RUNNER_INPUT_TOKEN``, which
the runner reads and removes from its environment. It is never in argv, which every local user can read in
``/proc``, never logged and never in an exception message.

``config.sh`` can run as another user than the command (``runner_user``): on the SSM path the command runs as root,
because only root can read the delivery key, and ``config.sh`` runs as the user the runner service runs as, so that
the runner's files are that user's. The token is decrypted in the root process and passed to ``config.sh`` the same
way, in its environment.

While a registration runs, SIGTERM raises :class:`SystemExit`, so that context managers unwind: on the SSM path the
receiver deletes the key and the ciphertext. Python's default SIGTERM handling ends the process without unwinding.
"""

import os
import pwd
import signal
import subprocess
from contextlib import contextmanager
from logging import getLogger
from os import path as osp
from types import FrameType
from typing import Iterator, List, Optional, Sequence

from botocore.exceptions import BotoCoreError, ClientError
from infrahouse_core.aws.exceptions import IHSecretNotFound
from infrahouse_core.aws.secretsmanager import Secret
from infrahouse_core.registration_token_delivery import RegistrationTokenReceiver
from requests import post

from infrahouse_toolkit.github_runner.exceptions import IHRunnerRegistrationError

LOG = getLogger(__name__)

#: The environment variable ``config.sh`` reads the registration token from (``--token`` otherwise).
TOKEN_VARIABLE = "ACTIONS_RUNNER_INPUT_TOKEN"
#: ``config.sh`` refuses to run as root unless this variable is set.
RUN_AS_ROOT_VARIABLE = "RUNNER_ALLOW_RUNASROOT"
#: The ``PATH`` ``config.sh`` runs with.
CONFIG_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
#: The GitHub API endpoint that issues an organization's registration tokens.
GITHUB_REGISTRATION_TOKEN_URL = "https://api.github.com/orgs/{org}/actions/runners/registration-token"
#: How long a GitHub API call may take, in seconds.
GITHUB_TIMEOUT = 30
#: The umask ``config.sh`` runs with as ``runner_user``: the runner's files readable, writable only by their owner.
RUNNER_UMASK = 0o022


class RunnerRegistration:
    """
    Register a self-hosted runner with GitHub by running the actions runner's ``config.sh``.

    :param actions_runner_code_path: The directory with the actions runner code, where ``config.sh`` is.
    :type actions_runner_code_path: str
    :param url: The organization's or the repository's URL the runner registers with.
    :type url: str
    :param labels: The runner's labels.
    :type labels: Sequence[str]
    :param runner_user: The user ``config.sh`` runs as, with that user's groups and the umask
        :data:`RUNNER_UMASK`. Running as another user needs root. If None, ``config.sh`` runs as the command does.
    :type runner_user: str
    """

    def __init__(
        self, actions_runner_code_path: str, url: str, labels: Sequence[str] = (), runner_user: Optional[str] = None
    ):
        self._actions_runner_code_path = actions_runner_code_path
        self._url = url
        self._labels = list(labels)
        self._runner_user = runner_user

    @property
    def config_command(self) -> List[str]:
        """
        :return: The ``config.sh`` command line. It holds no token: the token goes in :data:`TOKEN_VARIABLE`.
        :rtype: list
        """
        command = [
            osp.join(self._actions_runner_code_path, "config.sh"),
            "--url",
            self._url,
            "--unattended",
            "--disableupdate",
        ]
        if self._labels:
            command.extend(["--labels", ",".join(self._labels)])
        return command

    def register_with_delivery(self, receiver: RegistrationTokenReceiver) -> None:
        """
        Register with the token delivered over SSM.

        The receiver waits for the delivery, and the registration runs inside its context manager: the key and the
        ciphertext are deleted whatever happens, SIGTERM included, and the marker is left only after a successful
        registration.

        :param receiver: The receiver of the delivered token.
        :type receiver: RegistrationTokenReceiver
        :raise IHAlreadyRegistered: when the runner registered with a delivered token already (the marker).
        :raise IHTokenDeliveryTimeout: when no token is delivered within the receiver's wait.
        :raise IHUnsafeDeliveryStorage: when the delivery directory isn't a ramfs.
        :raise IHTokenDeliveryFailed: when the delivery can't be read or decrypted, or not running as root.
        :raise IHRunnerRegistrationError: when ``config.sh`` can't run as ``runner_user`` or can't be started.
        :raise subprocess.CalledProcessError: when ``config.sh`` fails.
        """
        run_options = self._run_options()
        with self._sigterm_raises_system_exit():
            with receiver.registration_token() as token:
                self._configure(token, run_options)

    def register_with_github(self, org: str, github_token: str) -> None:
        """
        Register with a registration token the GitHub API issues for the organization.

        :param org: The GitHub organization.
        :type org: str
        :param github_token: A GitHub token that may create the organization's registration tokens.
        :type github_token: str
        :raise requests.RequestException: when the GitHub API call fails.
        :raise IHRunnerRegistrationError: when GitHub's response has no token, or ``config.sh`` can't run as
            ``runner_user`` or can't be started.
        :raise subprocess.CalledProcessError: when ``config.sh`` fails.
        """
        run_options = self._run_options()
        with self._sigterm_raises_system_exit():
            self._configure(self._request_github_token(org, github_token), run_options)

    def register_with_secret(self, secret: Secret) -> None:
        """
        Register with the token in a Secrets Manager secret, then delete the secret.

        A failed registration leaves the secret, so that the next run can retry. A failed delete only logs a warning:
        the runner is registered, and a registration token that is never used expires within an hour.

        :param secret: The secret with the registration token.
        :type secret: Secret
        :raise IHSecretNotFound: when the secret doesn't exist.
        :raise botocore.exceptions.ClientError: when the secret can't be read.
        :raise IHRunnerRegistrationError: when the secret's value isn't a registration token, or ``config.sh`` can't
            run as ``runner_user`` or can't be started.
        :raise subprocess.CalledProcessError: when ``config.sh`` fails.
        """
        run_options = self._run_options()
        with self._sigterm_raises_system_exit():
            self._configure(self._read_secret_token(secret), run_options)
        self._delete_secret(secret)

    def _configure(self, token: str, run_options: dict) -> None:
        """
        Run ``config.sh`` with the token in its environment.

        :param token: The registration token.
        :type token: str
        :param run_options: The user, groups and umask to run ``config.sh`` with, from :meth:`_run_options`.
        :type run_options: dict
        :raise IHRunnerRegistrationError: when ``config.sh`` can't be started: it's missing, not executable, or the
            user can't be switched.
        :raise subprocess.CalledProcessError: when ``config.sh`` fails. Its message has the command line, which
            holds no token.
        """
        command = self.config_command
        as_root = self._runs_as_root(run_options)
        LOG.debug(
            "Executing %s as %s, with the registration token in %s.",
            " ".join(command),
            self._runner_user or "the current user",
            TOKEN_VARIABLE,
        )
        try:
            subprocess.run(command, check=True, env=self._environment(token, as_root), **run_options)
        except OSError as err:
            # Not chained: the message is enough, and no traceback can carry the environment.
            raise IHRunnerRegistrationError(f"Can't run {command[0]}: {err.strerror or err}.") from None
        LOG.info("Registered the runner with %s.", self._url)

    @staticmethod
    def _delete_secret(secret: Secret) -> None:
        """
        Delete the secret, without a recovery window. A failure only logs a warning.

        :param secret: The secret.
        :type secret: Secret
        """
        try:
            secret.delete(force=True)
        except (BotoCoreError, ClientError, IHSecretNotFound) as err:
            LOG.warning(
                "The runner is registered, but the secret %s wasn't deleted (%s). An unused registration token "
                "expires within an hour.",
                secret.name,
                err,
            )

    @staticmethod
    def _effective_uid() -> int:
        """
        :return: The command's effective user id.
        :rtype: int
        """
        return os.geteuid()

    @staticmethod
    def _environment(token: str, as_root: bool) -> dict:
        """
        The environment ``config.sh`` runs with: only ``PATH``, the token and, when it runs as root,
        :data:`RUN_AS_ROOT_VARIABLE`.

        :param token: The registration token.
        :type token: str
        :param as_root: Whether ``config.sh`` runs as root.
        :type as_root: bool
        :return: The environment.
        :rtype: dict
        """
        environment = {"PATH": CONFIG_PATH, TOKEN_VARIABLE: token}
        if as_root:
            environment[RUN_AS_ROOT_VARIABLE] = "microsoft_sux"
        return environment

    @staticmethod
    def _raise_system_exit(signum: int, _frame: Optional[FrameType]) -> None:
        """
        A signal handler that raises :class:`SystemExit` with the shell's exit code for the signal.

        :param signum: The signal.
        :type signum: int
        :param _frame: The interrupted frame.
        :type _frame: FrameType
        :raise SystemExit: always.
        """
        raise SystemExit(128 + signum)

    @staticmethod
    def _read_secret_token(secret: Secret) -> str:
        """
        Read the registration token from the secret.

        :param secret: The secret.
        :type secret: Secret
        :return: The token.
        :rtype: str
        :raise IHRunnerRegistrationError: when the secret's value isn't a registration token. The message never
            holds the value.
        """
        token = secret.value
        if not isinstance(token, str) or not token or not token.isprintable() or any(c.isspace() for c in token):
            raise IHRunnerRegistrationError(f"The secret {secret.name} doesn't hold a registration token.")
        return token

    @staticmethod
    def _request_github_token(org: str, github_token: str) -> str:
        """
        Ask the GitHub API for a registration token for the organization.

        :param org: The GitHub organization.
        :type org: str
        :param github_token: A GitHub token that may create the organization's registration tokens.
        :type github_token: str
        :return: The registration token.
        :rtype: str
        :raise requests.RequestException: when the call fails.
        :raise IHRunnerRegistrationError: when the response has no token.
        """
        response = post(
            GITHUB_REGISTRATION_TOKEN_URL.format(org=org),
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {github_token}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=GITHUB_TIMEOUT,
        )
        response.raise_for_status()
        token = response.json().get("token")
        if not isinstance(token, str) or not token:
            raise IHRunnerRegistrationError(f"GitHub's response for {org} has no registration token.")
        return token

    def _run_options(self) -> dict:
        """
        The ``subprocess.run()`` options that run ``config.sh`` as ``runner_user``.

        As root: the user, its primary group, its supplementary groups and :data:`RUNNER_UMASK`. Not as root, only
        the command's own user can run it, without changing groups, which needs root.

        :return: The options; empty when ``runner_user`` is None.
        :rtype: dict
        :raise IHRunnerRegistrationError: when the user doesn't exist, or it's another user and the command isn't
            running as root.
        """
        if self._runner_user is None:
            return {}
        try:
            entry = pwd.getpwnam(self._runner_user)
        except KeyError:
            raise IHRunnerRegistrationError(f"There is no user {self._runner_user} to run config.sh as.") from None

        if self._effective_uid() == 0:
            return {
                "user": entry.pw_uid,
                "group": entry.pw_gid,
                "extra_groups": os.getgrouplist(entry.pw_name, entry.pw_gid),
                "umask": RUNNER_UMASK,
            }
        if entry.pw_uid == self._effective_uid():
            return {"user": entry.pw_uid, "umask": RUNNER_UMASK}
        raise IHRunnerRegistrationError(f"Running config.sh as {self._runner_user} needs root.")

    def _runs_as_root(self, run_options: dict) -> bool:
        """
        :param run_options: The options from :meth:`_run_options`.
        :type run_options: dict
        :return: Whether ``config.sh`` runs as root with these options.
        :rtype: bool
        """
        return run_options.get("user", self._effective_uid()) == 0

    @classmethod
    @contextmanager
    def _sigterm_raises_system_exit(cls) -> Iterator[None]:
        """
        While the block runs, SIGTERM raises :class:`SystemExit`, so that context managers in it unwind. The
        previous handler is restored afterwards.
        """
        previous = signal.signal(signal.SIGTERM, cls._raise_system_exit)
        try:
            yield
        finally:
            # None: the previous handler wasn't installed from Python. The default is the closest to it.
            signal.signal(signal.SIGTERM, signal.SIG_DFL if previous is None else previous)
