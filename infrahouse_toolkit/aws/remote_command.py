"""
Shell commands run on an EC2 instance with SSM Run Command, for ``ih-ec2 exec``.

:class:`RemoteCommand` is a thin layer over infrahouse-core's ``EC2Instance.execute_command()``, which sends the
command with the ``AWS-RunShellScript`` document, waits for the invocation to end and returns its ``ResponseCode``,
``StandardOutputContent`` and ``StandardErrorContent``. It adds what a command line tool needs:

- A timeout error that names the instance and the timeout, says that the command may still be running, and ends
  with core's message: which wait ran out, and the command ID once SSM accepted the command. Core's waits are
  client side, deadlines on ``time.monotonic()`` (infrahouse-core 1.11 and later), and it sends no
  ``executionTimeout``, so giving up the wait doesn't stop the command: ``AWS-RunShellScript``'s own
  ``executionTimeout``, 3600 seconds by default, does.
- An error, instead of an exit code of -1, when SSM reports no exit code: ``ResponseCode`` is -1 for a command that
  timed out or was cancelled on the instance, or that never started there.
- One error, naming the instance, for everything else that stops a result from coming back: core's ``RuntimeError``
  for an instance that is terminated or shutting down, and botocore's errors.
- The output once. Core logs a failed command's stdout and stderr itself (at ERROR, and a successful one's at
  DEBUG). ``ih-ec2 exec`` prints them, so those records are dropped while the command runs.
- No warning on a normal run. Without ``debug``, core's ``Invocation not yet available. Retrying.`` warning is
  dropped too: SSM often has no invocation right after ``SendCommand``. Core's other warnings, such as
  ``Instance is not ready yet. Retrying in N seconds.``, and its errors stay.

``GetCommandInvocation`` returns only the first ``MAX_STDOUT`` characters of stdout and ``MAX_STDERR`` of stderr.
"""

import logging
import sys
from logging import getLogger
from typing import NamedTuple

from botocore.exceptions import BotoCoreError, ClientError
from infrahouse_core.aws.ec2_instance import EC2Instance

from infrahouse_toolkit.aws.exceptions import (
    IHRemoteCommandNoExitCode,
    IHRemoteCommandNoResult,
    IHRemoteCommandTimeout,
)

LOG = getLogger(__name__)


class CommandResult(NamedTuple):
    """
    The result of a command run with SSM Run Command.

    :param instance_id: The instance it ran on.
    :param response_code: The invocation's ``ResponseCode``: the command's exit code, or -1 when there is none.
    :param stdout: Its ``StandardOutputContent``, at most ``RemoteCommand.MAX_STDOUT`` characters.
    :param stderr: Its ``StandardErrorContent``, at most ``RemoteCommand.MAX_STDERR`` characters.
    """

    instance_id: str
    response_code: int
    stdout: str
    stderr: str

    @property
    def exit_code(self) -> int:
        """
        :return: The command's exit code.
        :raise IHRemoteCommandNoExitCode: when SSM reports none (a negative ``ResponseCode``).
        """
        if self.response_code < 0:
            raise IHRemoteCommandNoExitCode(self.instance_id, self.response_code)
        return self.response_code

    def echo(self) -> None:
        """Write the command's stdout to stdout and its stderr to stderr, as they are."""
        sys.stdout.write(self.stdout)
        sys.stdout.flush()
        sys.stderr.write(self.stderr)
        sys.stderr.flush()


class CoreLogFilter(logging.Filter):  # pylint: disable=too-few-public-methods
    """
    Drops records of core's ``EC2Instance`` that ``ih-ec2 exec`` doesn't want on the terminal, by their messages
    (the format strings, never the rendered text):

    - ``OUTPUT_MESSAGES``, the command's stdout and stderr: ``exec`` prints them itself, so they would appear twice;
    - ``INVOCATION_RETRY_MESSAGE``, when ``drop_invocation_retries`` is set: the warning core logs each time SSM has no
      invocation yet. That is expected right after ``SendCommand``, and leaves the user nothing to do.

    Every other record passes, among them the warning ``Instance is not ready yet. Retrying in N seconds.`` and every
    error. If core logs these records with other messages, they aren't dropped, and the tests of
    :class:`RemoteCommand` fail.

    :param drop_invocation_retries: Drop ``INVOCATION_RETRY_MESSAGE`` too.
    """

    OUTPUT_MESSAGES = frozenset({"STDOUT:\n%s", "STDERR:\n%s"})
    INVOCATION_RETRY_MESSAGE = "Invocation not yet available. Retrying."

    def __init__(self, drop_invocation_retries: bool):
        super().__init__()
        self._drop_invocation_retries = drop_invocation_retries

    def filter(self, record: logging.LogRecord) -> bool:
        """
        :param record: A record of core's ``infrahouse_core.aws.ec2_instance`` logger.
        :return: False for a record to drop, True for any other.
        """
        if record.msg in self.OUTPUT_MESSAGES:
            return False
        return not (self._drop_invocation_retries and record.msg == self.INVOCATION_RETRY_MESSAGE)


class RemoteCommand:  # pylint: disable=too-few-public-methods
    """
    Run shell commands on an EC2 instance with SSM Run Command.

    :param instance: Core's ``EC2Instance``, with the session whose credentials and region to use.
    :param timeout: Seconds to wait for a command to finish once SSM accepted it: core's ``execution_timeout``.
        From 1 to ``EXECUTION_TIMEOUT``.
    :param debug: Keep core's ``Invocation not yet available. Retrying.`` warnings. Without it, they are dropped
        while a command runs: SSM often has no invocation right after ``SendCommand``, which isn't worth a warning.
    :raise ValueError: when ``timeout`` is out of that range.
    """

    # AWS-RunShellScript's executionTimeout. Core doesn't set it, so the document's default applies on the instance.
    EXECUTION_TIMEOUT = 3600
    # How long core retries delivering the command to an instance whose agent isn't connected: its default.
    SEND_TIMEOUT = 600
    # GetCommandInvocation's limits on StandardOutputContent and StandardErrorContent, in characters.
    MAX_STDOUT = 24000
    MAX_STDERR = 8000

    def __init__(self, instance: EC2Instance, timeout: int, debug: bool = False):
        if not 1 <= timeout <= self.EXECUTION_TIMEOUT:
            # 0 would give the command no time: core's deadline would pass at its first poll.
            raise ValueError(f"timeout must be from 1 to {self.EXECUTION_TIMEOUT} seconds, got {timeout}.")
        self._instance = instance
        self._timeout = timeout
        self._debug = debug

    # --- Public methods ---

    def run(self, command: str) -> CommandResult:
        """
        Run a command and wait for it to end.

        :param command: One shell command line, for ``AWS-RunShellScript``.
        :return: The result. A non-zero exit code isn't an error here: it is in the result.
        :raise IHRemoteCommandTimeout: when the command isn't delivered within ``SEND_TIMEOUT`` seconds, or doesn't
            finish within ``timeout`` seconds after that. The command isn't stopped. The message ends with core's.
        :raise IHRemoteCommandNoResult: when the instance is terminated or shutting down, AWS refuses a request, or
            botocore fails otherwise (AWS unreachable, credentials that can't be refreshed). Chained to the error.
        :raise RuntimeError: a subclass of it, such as ``NotImplementedError``: a bug, raised as it is.
        """
        core_logger = getLogger(EC2Instance.__module__)
        core_filter = CoreLogFilter(drop_invocation_retries=not self._debug)
        core_logger.addFilter(core_filter)
        try:
            response_code, stdout, stderr = self._instance.execute_command(
                command, send_timeout=self.SEND_TIMEOUT, execution_timeout=self._timeout
            )
        except TimeoutError as err:
            raise IHRemoteCommandTimeout(
                self._instance.instance_id, self._timeout, self.SEND_TIMEOUT, self.EXECUTION_TIMEOUT, str(err)
            ) from err
        except (ClientError, BotoCoreError) as err:
            raise IHRemoteCommandNoResult(self._instance.instance_id, err) from err
        except RuntimeError as err:
            # Core raises a plain RuntimeError when SendCommand fails for an instance that is terminated or shutting
            # down. Its subclasses (NotImplementedError, RecursionError) are bugs: they keep their traceback.
            if type(err) is not RuntimeError:  # pylint: disable=unidiomatic-typecheck
                raise
            raise IHRemoteCommandNoResult(self._instance.instance_id, err) from err
        finally:
            core_logger.removeFilter(core_filter)

        LOG.debug("The command on %s ended with ResponseCode %d.", self._instance.instance_id, response_code)
        return CommandResult(self._instance.instance_id, response_code, stdout, stderr)
