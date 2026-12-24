"""
The health check of a self-hosted runner's host.

:class:`RunnerHealthCheck` decides whether the host is healthy, and what to do with it if it isn't. A host is replaced
by marking it unhealthy in its Auto Scaling group, which terminates it and cancels the job that runs on it. So a full
disk ends only an idle host:

=========================== ================ ======================
Root disk                   Idle host        Host with a job
=========================== ================ ======================
not over the threshold      healthy          healthy
over the threshold          marked unhealthy left alone
over the critical threshold marked unhealthy its drain is started
=========================== ================ ======================

A host whose runner service isn't active is marked unhealthy whatever its disk, and whether or not a job seems to run.

The drain is the systemd unit :data:`DRAIN_UNIT`, which puppet-code ships. It waits for the job to end, stops the
runner, and marks the host unhealthy. The check only starts it: it never stops, restarts or signals the runner itself,
because a stop cancels the running job.

An error never ends a host with a job. When the check can't tell whether a job runs, it takes the host for a busy one:
a wrong "idle" ends a job, and a wrong "busy" costs the time to the next check. When it can't tell whether the service
is active, the job decides: an idle host is marked unhealthy, because its runner may be dead, and a busy one is judged
by its disk.

Each check writes one line to syslog, tagged :data:`SYSLOG_TAG`, before it acts, because the host may be gone soon
after. An action that fails gets a second line.
"""

import json
import shlex
import subprocess
from enum import Enum
from functools import cached_property
from logging import getLogger
from shutil import disk_usage, which
from typing import List, Optional, Sequence

from botocore.exceptions import BotoCoreError, ClientError
from requests import RequestException

from infrahouse_toolkit.aws.asg_instance import ASGInstance
from infrahouse_toolkit.github_runner.exceptions import IHRunnerHealthCheckError

try:
    import syslog
except ImportError:  # Not every Python has it. The check then runs without its line in syslog.
    syslog = None

LOG = getLogger(__name__)

#: The unit that drains the host: a contract with puppet-code, which ships it, and with the module's Lambda.
DRAIN_UNIT = "gha-drain.service"
#: The runner's service.
RUNNER_SERVICE = "actions-runner"
#: The tag of the check's lines in syslog.
SYSLOG_TAG = "gha-check-health"

#: Exits with 0 if the runner's service is active, and with one of :data:`NOT_ACTIVE` if it isn't.
SERVICE_COMMAND = ("systemctl", "is-active", RUNNER_SERVICE)
#: systemctl's exit codes for a unit that isn't active, and for one that doesn't exist. Any other is a failure of its
#: own, such as 1 when systemd doesn't answer.
NOT_ACTIVE = (3, 4)
#: Exits with 0 if a job runs, and with one of :data:`NO_JOB` if none does: a job in flight always has a
#: ``Runner.Worker`` process, and an idle runner has none. ``gha-restart-when-idle.sh`` in puppet-code tests the same.
JOB_COMMAND = ("pgrep", "-f", r"Runner\.Worker")
#: pgrep's exit code when no process matches. Any other but 0 is a failure of its own.
NO_JOB = (1,)
#: Starts the drain, without waiting for it: it takes as long as the job.
DRAIN_COMMAND = ("systemctl", "start", "--no-block", DRAIN_UNIT)
#: How long a command may take, in seconds. A check that hangs would never replace a broken host.
COMMAND_TIMEOUT = 30


class Answer(Enum):
    """The answer to a question about the host."""

    YES = "yes"
    NO = "no"
    UNKNOWN = "unknown"


class Decision(Enum):
    """What the check decided about the host."""

    HEALTHY = "healthy"
    LEAVE_ALONE = "leave-alone"
    MARK_UNHEALTHY = "mark-unhealthy"
    START_DRAIN = "start-drain"


class Syslog:
    """
    The machine's syslog. A message is lost, without an error, on a machine that has none.

    :param tag: The tag of the messages.
    :type tag: str
    """

    def __init__(self, tag: str):
        self._tag = tag

    def error(self, message: str) -> None:
        """
        :param message: A message about a failure.
        :type message: str
        """
        self._write("LOG_ERR", message)

    def info(self, message: str) -> None:
        """
        :param message: A message about something normal.
        :type message: str
        """
        self._write("LOG_INFO", message)

    def warning(self, message: str) -> None:
        """
        :param message: A message about something that needs attention.
        :type message: str
        """
        self._write("LOG_WARNING", message)

    def _write(self, priority: str, message: str) -> None:
        """
        :param priority: The name of the message's priority in the syslog module.
        :type priority: str
        :param message: The message.
        :type message: str
        """
        if syslog is None:
            LOG.debug("This Python has no syslog module, so this isn't in syslog: %s", message)
            return
        # No LOG_CONS and no LOG_PERROR: syslog must not print, or cron would mail it.
        syslog.openlog(self._tag, syslog.LOG_PID, syslog.LOG_USER)
        syslog.syslog(getattr(syslog, priority), message)
        syslog.closelog()


class RunnerHealthCheck:
    """
    Check the health of the runner host that this runs on, and act on it.

    What the check reads, it reads once.

    :param disk_usage_threshold: How much of the root disk can be used, in percent, on a healthy host.
    :type disk_usage_threshold: float
    :param disk_usage_critical_threshold: How much of the root disk can be used, in percent, before a host with a
        running job is drained. If None, such a host is never drained.
    :type disk_usage_critical_threshold: float
    """

    def __init__(self, disk_usage_threshold: float, disk_usage_critical_threshold: Optional[float] = None):
        self._disk_usage_threshold = disk_usage_threshold
        self._disk_usage_critical_threshold = disk_usage_critical_threshold
        self._problems: List[str] = []
        self._syslog = Syslog(SYSLOG_TAG)

    @cached_property
    def decision(self) -> Decision:
        """
        :return: What to do with the host.
        :rtype: Decision
        """
        if self.service_active is Answer.NO:
            return Decision.MARK_UNHEALTHY
        if self.service_active is Answer.YES and not self._is_disk_over_threshold:
            return Decision.HEALTHY
        if self.job_running is Answer.NO:
            return Decision.MARK_UNHEALTHY
        return Decision.START_DRAIN if self._is_disk_over_critical_threshold else Decision.LEAVE_ALONE

    @cached_property
    def disk_used(self) -> Optional[float]:
        """
        :return: How much of the root disk is used, in percent. None if that can't be read.
        :rtype: float
        """
        try:
            usage = disk_usage("/")
        except OSError as err:
            self._problems.append(f"Can't read how much of the root disk is used: {err}")
            return None
        return 100 * usage.used / usage.total

    @cached_property
    def job_running(self) -> Answer:
        """
        :return: Whether a job is running on the host. A machine without systemctl is no runner host, but it can be a
            container on one, where pgrep doesn't see the host's processes. So its "no" is no answer there.
        :rtype: Answer
        """
        answer = self._ask(JOB_COMMAND, NO_JOB)
        if answer is Answer.NO and which(SERVICE_COMMAND[0]) is None:
            self._problems.append("Without systemctl this may be a container, and a job may run outside it")
            return Answer.UNKNOWN
        return answer

    @cached_property
    def service_active(self) -> Answer:
        """
        :return: Whether the runner's service is active.
        :rtype: Answer
        """
        return self._ask(SERVICE_COMMAND, NOT_ACTIVE)

    @property
    def summary(self) -> str:
        """
        :return: What the check read and decided, on one line. A reading that failed is ``unknown``, and the reasons
            are at the end.
        :rtype: str
        """
        fields = {
            "service_active": self.service_active.value,
            "disk_used": "unknown" if self.disk_used is None else f"{self.disk_used:.2f}%",
            "threshold": f"{self._disk_usage_threshold:g}%",
            "critical_threshold": (
                "none" if self._disk_usage_critical_threshold is None else f"{self._disk_usage_critical_threshold:g}%"
            ),
            "job_running": self.job_running.value,
            "decision": self.decision.value,
        }
        if self._problems:
            fields["problems"] = self._quote("; ".join(self._problems))
        return " ".join(f"{name}={value}" for name, value in fields.items())

    def run(self) -> Decision:
        """
        Check the host, write the decision to syslog, and act on it.

        It logs nothing above DEBUG for a healthy host, even if something couldn't be read: the command runs from
        cron, which mails whatever it prints.

        :return: What the check decided.
        :rtype: Decision
        :raise IHRunnerHealthCheckError: when the host can't be marked unhealthy, or its drain can't be started.
        """
        if self.decision is Decision.HEALTHY:
            self._syslog.info(self.summary)
            LOG.debug("The host is healthy: %s", self.summary)
            return self.decision

        self._syslog.warning(self.summary)
        LOG.error("The host isn't healthy: %s", self.summary)
        try:
            if self.decision is Decision.MARK_UNHEALTHY:
                self._mark_unhealthy()
            elif self.decision is Decision.START_DRAIN:
                self._start_drain()
        except IHRunnerHealthCheckError as err:
            self._syslog.error(f"action={self.decision.value} result=failed error={self._quote(str(err))}")
            raise
        return self.decision

    @property
    def _is_disk_over_critical_threshold(self) -> bool:
        """
        :return: Whether the disk is over the critical threshold. A disk that can't be read isn't.
        """
        if self.disk_used is None or self._disk_usage_critical_threshold is None:
            return False
        return self.disk_used > self._disk_usage_critical_threshold

    @property
    def _is_disk_over_threshold(self) -> bool:
        """
        :return: Whether the disk is over the threshold. One that can't be read is, so that an idle host with a broken
            root disk is replaced.
        """
        return self.disk_used is None or self.disk_used > self._disk_usage_threshold

    def _ask(self, command: Sequence[str], no_codes: Sequence[int]) -> Answer:
        """
        Ask a command a question that it answers with its exit code.

        :param command: The command. It answers "yes" with 0.
        :param no_codes: The exit codes that answer "no".
        :return: The answer. It is unknown if the command failed, and then the reason is added to the problems.
        """
        try:
            result = self._execute(command)
        except IHRunnerHealthCheckError as err:
            self._problems.append(str(err))
            return Answer.UNKNOWN
        if result.returncode == 0:
            return Answer.YES
        if result.returncode in no_codes:
            return Answer.NO
        self._problems.append(self._describe_failure(result))
        return Answer.UNKNOWN

    @staticmethod
    def _describe_failure(result: subprocess.CompletedProcess) -> str:
        """
        :param result: A command that failed.
        :return: The command, its exit code and what it printed on stderr.
        """
        return f"{shlex.join(result.args)} exited with {result.returncode}: {result.stderr.strip() or 'no message'}"

    @staticmethod
    def _execute(command: Sequence[str]) -> subprocess.CompletedProcess:
        """
        Run a command. What it prints is kept from the check's own output.

        :param command: The command.
        :return: The finished command, whatever its exit code.
        :raise IHRunnerHealthCheckError: when the command can't be run or takes too long.
        """
        try:
            return subprocess.run(
                command,
                capture_output=True,
                check=False,
                errors="replace",
                stdin=subprocess.DEVNULL,
                timeout=COMMAND_TIMEOUT,
            )
        except OSError as err:
            raise IHRunnerHealthCheckError(f"Can't run {shlex.join(command)}: {err}") from err
        except subprocess.TimeoutExpired as err:
            raise IHRunnerHealthCheckError(f"{shlex.join(command)} took longer than {err.timeout:g} seconds") from err

    @staticmethod
    def _mark_unhealthy() -> None:
        """
        Mark the host unhealthy in its Auto Scaling group, which then replaces it.

        :raise IHRunnerHealthCheckError: when the instance's metadata can't be read, or AWS refuses or can't be called.
        """
        try:
            ASGInstance().mark_unhealthy()
        except (BotoCoreError, ClientError, RequestException) as err:
            raise IHRunnerHealthCheckError(f"Can't mark the host unhealthy: {err}") from err

    @staticmethod
    def _quote(text: str) -> str:
        """
        :param text: Any text, such as what a command printed.
        :return: The text in double quotes and on one line: control characters are escaped.
        """
        return json.dumps(text, ensure_ascii=False)

    def _start_drain(self) -> None:
        """
        Start the host's drain. If it is starting already, systemd ignores this.

        :raise IHRunnerHealthCheckError: when the unit doesn't exist or can't be started.
        """
        result = self._execute(DRAIN_COMMAND)
        if result.returncode != 0:
            raise IHRunnerHealthCheckError(f"Can't start the host's drain: {self._describe_failure(result)}")
