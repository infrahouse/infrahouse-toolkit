"""
Session Manager sessions: an interactive shell on an instance, or a port forwarded to it.

:class:`SSMSession` calls ``StartSession`` and hands the response to AWS's ``session-manager-plugin``, which carries
the session. It runs the plugin as the AWS CLI does in ``awscli/customizations/sessionmanager.py``, so the toolkit
doesn't need the AWS CLI:

- the same arguments, in the same order: the ``StartSession`` response, the region, the operation
  (``StartSession``), the profile (empty without one), the request, the SSM endpoint URL;
- a plugin newer than 1.2.497.0 gets the response in the ``AWS_SSM_START_SESSION_RESPONSE`` environment variable,
  and the variable's name as its first argument, so the session token isn't on its command line;
- this process ignores ``SIGINT``, ``SIGQUIT`` and ``SIGTSTP`` while the plugin runs, so Ctrl-C reaches the plugin,
  and through it the remote shell, instead of ending ``ih-ec2``;
- ``TerminateSession`` ends the session when the plugin can't be started, so it doesn't stay open on the instance.

Unlike the AWS CLI, the plugin is looked up, and its version read, before ``StartSession``: without a usable plugin,
no session is started at all.

The plugin makes AWS calls of its own (it signs the data channel request, resumes the session after a reconnect,
terminates it at the end, and asks KMS for a data key when session encryption is on). It reads the credentials for
them itself, with the AWS SDK for Go, from the profile it is given, or from the SDK's default chain without one.
For an SSO profile, that is the token in ``~/.aws/sso/cache``, where the AWS CLI and botocore keep it. No credentials
pass through ``ih-ec2``.
"""

import json
import os
import re
import shutil
import signal
import subprocess
from contextlib import contextmanager
from logging import getLogger
from typing import Iterator, Optional, Tuple

from botocore.client import BaseClient
from botocore.exceptions import ClientError

from infrahouse_toolkit.aws.exceptions import (
    IHSessionManagerPluginError,
    IHSessionManagerPluginNotFound,
)

LOG = getLogger(__name__)


class SessionManagerPlugin:
    """
    AWS's ``session-manager-plugin``, found on ``PATH``.
    """

    EXECUTABLE = "session-manager-plugin"
    INSTALL_URL = (
        "https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html"
    )
    # The AWS CLI passes the response in an environment variable to plugins newer than this.
    LAST_VERSION_WITHOUT_RESPONSE_VARIABLE = (1, 2, 497, 0)
    # The AWS CLI warns about plugins older than this.
    RECOMMENDED_MINIMUM_VERSION = (1, 2, 764, 0)
    RESPONSE_VARIABLE = "AWS_SSM_START_SESSION_RESPONSE"
    OPERATION = "StartSession"
    # The signals a terminal sends for Ctrl-C, Ctrl-\ and Ctrl-Z. Windows has only SIGINT, as in the AWS CLI.
    USER_SIGNALS = tuple(getattr(signal, name) for name in ("SIGINT", "SIGQUIT", "SIGTSTP") if hasattr(signal, name))

    _VERSION_PATTERN = re.compile(r"^\d+(\.\d+){0,3}$")
    _VERSION_PARTS = 4

    def __init__(self) -> None:
        self._path: Optional[str] = None
        self._version: Optional[str] = None

    # --- Public properties ---

    @property
    def path(self) -> str:
        """
        :return: The plugin's executable, as found on ``PATH``.
        :raise IHSessionManagerPluginNotFound: when it isn't on ``PATH``.
        """
        if self._path is None:
            path = shutil.which(self.EXECUTABLE)
            if path is None:
                raise IHSessionManagerPluginNotFound(self.EXECUTABLE, self.INSTALL_URL)
            self._path = path
        return self._path

    @property
    def version(self) -> str:
        """
        :return: What ``session-manager-plugin --version`` prints, stripped.
        :raise IHSessionManagerPluginNotFound: when the plugin isn't on ``PATH``.
        :raise IHSessionManagerPluginError: when ``--version`` can't be run or fails.
        """
        if self._version is None:
            try:
                self._version = subprocess.check_output([self.path, "--version"], text=True).strip()
            except (OSError, subprocess.CalledProcessError) as err:
                raise IHSessionManagerPluginError(
                    f"{self.path} --version failed: {err}. Reinstall the Session Manager plugin: {self.INSTALL_URL}"
                ) from err
        return self._version

    # --- Public methods ---

    def check(self) -> None:
        """
        Find the plugin and read its version, before a session is started. Warn, as the AWS CLI does, when it is
        older than the version AWS recommends.

        :raise IHSessionManagerPluginNotFound: when the plugin isn't on ``PATH``.
        :raise IHSessionManagerPluginError: when ``--version`` can't be run or fails.
        """
        version = self._parse_version(self.version)
        LOG.debug("Using %s, version %s.", self.path, self.version)
        if version is not None and version < self.RECOMMENDED_MINIMUM_VERSION:
            LOG.warning(
                "%s %s is older than %s, the oldest version AWS recommends. Upgrade it: %s",
                self.EXECUTABLE,
                self.version,
                ".".join(str(part) for part in self.RECOMMENDED_MINIMUM_VERSION),
                self.INSTALL_URL,
            )

    def run(  # pylint: disable=too-many-arguments
        self, response: dict, region: str, profile: Optional[str], parameters: dict, endpoint_url: str
    ) -> int:
        """
        Run the plugin for a started session and wait for it to end.

        :param response: The ``StartSession`` response.
        :param region: The region of the SSM client that started the session.
        :param profile: The AWS profile the plugin reads credentials from, or None for the default chain.
        :param parameters: The ``StartSession`` request.
        :param endpoint_url: The SSM endpoint URL of the client that started the session.
        :return: The plugin's exit code, or 128 + the signal's number when a signal killed it.
        :raise OSError: when the plugin can't be started.
        """
        start_session_response = json.dumps(
            {
                "SessionId": response["SessionId"],
                "TokenValue": response["TokenValue"],
                "StreamUrl": response["StreamUrl"],
            }
        )
        env = os.environ.copy()
        version = self._parse_version(self.version)
        if version is not None and version > self.LAST_VERSION_WITHOUT_RESPONSE_VARIABLE:
            env[self.RESPONSE_VARIABLE] = start_session_response
            start_session_response = self.RESPONSE_VARIABLE

        with self._user_signals_ignored():
            returncode = subprocess.call(
                [
                    self.path,
                    start_session_response,
                    region,
                    self.OPERATION,
                    profile or "",
                    json.dumps(parameters),
                    endpoint_url,
                ],
                env=env,
            )
        return returncode if returncode >= 0 else 128 - returncode

    # --- Private methods ---

    @classmethod
    def _parse_version(cls, version: str) -> Optional[Tuple[int, ...]]:
        """
        Read a plugin version as the AWS CLI does: whitespace removed, one to four dot-separated numbers.

        :param version: What ``--version`` printed.
        :return: The version as four numbers, missing ones as 0, or None if it can't be read.
        """
        version = re.sub(r"\s+", "", version)
        if not cls._VERSION_PATTERN.match(version):
            return None
        parts = [int(part) for part in version.split(".")]
        return tuple(parts + [0] * (cls._VERSION_PARTS - len(parts)))

    @classmethod
    @contextmanager
    def _user_signals_ignored(cls) -> Iterator[None]:
        """
        Ignore ``USER_SIGNALS`` in this process for the duration, then restore the previous handlers.

        The terminal sends them to the whole foreground process group. The plugin handles them: in a shell session it
        passes Ctrl-C to the remote shell. This process must not die of them meanwhile.
        """
        previous = {sig: signal.signal(sig, signal.SIG_IGN) for sig in cls.USER_SIGNALS}
        try:
            yield
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)


class SSMSession:
    """
    Session Manager sessions on EC2 instances, carried by ``session-manager-plugin``.

    :param ssm_client: The SSM client that starts the sessions. Its region and endpoint go to the plugin.
    :param profile: The AWS profile of ``ssm_client``'s credentials, for the plugin's own AWS calls. None if the
        credentials didn't come from a named profile: the plugin then uses the AWS SDK's default chain.
    :param plugin: The plugin. By default, the one on ``PATH``.
    """

    PORT_FORWARDING_DOCUMENT = "AWS-StartPortForwardingSession"

    def __init__(
        self, ssm_client: BaseClient, profile: Optional[str] = None, plugin: Optional[SessionManagerPlugin] = None
    ):
        self._ssm_client = ssm_client
        self._profile = profile
        self._plugin = plugin or SessionManagerPlugin()

    # --- Public methods ---

    def forward_port(self, instance_id: str, remote_port: int, local_port: int) -> int:
        """
        Forward a local port to a port on the instance, until the plugin exits (Ctrl-C).

        :param instance_id: The instance.
        :param remote_port: The instance's port, ``portNumber``.
        :param local_port: The local port, ``localPortNumber``.
        :return: The plugin's exit code.
        :raise IHSessionManagerPluginNotFound: when the plugin isn't on ``PATH``. No session is started.
        :raise IHSessionManagerPluginError: when the plugin can't be run.
        :raise ClientError: when SSM refuses to start the session.
        """
        return self._start(
            {
                "Target": instance_id,
                "DocumentName": self.PORT_FORWARDING_DOCUMENT,
                "Parameters": {"portNumber": [str(remote_port)], "localPortNumber": [str(local_port)]},
            }
        )

    def shell(self, instance_id: str) -> int:
        """
        Open an interactive shell on the instance: a session with no document, the default shell session, as
        ``aws ssm start-session --target`` opens it.

        :param instance_id: The instance.
        :return: The plugin's exit code.
        :raise IHSessionManagerPluginNotFound: when the plugin isn't on ``PATH``. No session is started.
        :raise IHSessionManagerPluginError: when the plugin can't be run.
        :raise ClientError: when SSM refuses to start the session.
        """
        return self._start({"Target": instance_id})

    # --- Private methods ---

    def _start(self, parameters: dict) -> int:
        """
        Start a session and run the plugin for it.

        :param parameters: The ``StartSession`` request.
        :return: The plugin's exit code.
        """
        self._plugin.check()
        response = self._ssm_client.start_session(**parameters)
        session_id = response["SessionId"]
        LOG.debug("Started session %s on %s.", session_id, parameters["Target"])
        try:
            return self._plugin.run(
                response,
                self._ssm_client.meta.region_name,
                self._profile,
                parameters,
                self._ssm_client.meta.endpoint_url,
            )
        except OSError as err:
            self._terminate(session_id)
            raise IHSessionManagerPluginError(
                f"Can't start {self._plugin.path}: {err}. Session {session_id} was terminated."
                f" Reinstall the Session Manager plugin: {SessionManagerPlugin.INSTALL_URL}"
            ) from err

    def _terminate(self, session_id: str) -> None:
        """
        Terminate a session the plugin couldn't take over. A failure is logged, not raised: the caller raises the
        plugin's error, which is what the user has to fix.

        :param session_id: The session.
        """
        try:
            self._ssm_client.terminate_session(SessionId=session_id)
        except ClientError as err:
            LOG.warning("Could not terminate session %s: %s", session_id, err)
