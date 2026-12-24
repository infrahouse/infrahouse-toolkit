"""
Tests for ``ih-github runner check-health`` (SEC-121), through click's runner, with the real ``ih-github`` group and
``setup_logging()``.

:class:`RunnerHost` is the host of a test: programs that stand in for ``systemctl`` and ``pgrep``, alone on the
``PATH``, a root disk, a syslog, and the Auto Scaling group's API. All of them record what the check does in one list
of events, so a test sees every command and its order against the line in syslog and the call to AWS.

Nothing here needs systemd, AWS or syslog.
"""

import logging
import os
import subprocess
import sys
from collections import namedtuple
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional
from unittest import mock

import pytest
import requests
from botocore.exceptions import ClientError, NoCredentialsError
from click.testing import CliRunner, Result

from infrahouse_toolkit.cli.ih_github import ih_github
from infrahouse_toolkit.github_runner import health_check

DiskUsage = namedtuple("DiskUsage", "total used free")

INSTANCE_ID = "i-0123456789abcdef0"

IS_ACTIVE = "systemctl is-active actions-runner"
JOB_TEST = r"pgrep -f Runner\.Worker"
START_DRAIN = "systemctl start --no-block gha-drain.service"
SET_UNHEALTHY = f"SetInstanceHealth InstanceId={INSTANCE_ID} HealthStatus=Unhealthy"
#: Every command that the check may run. None of them stops, restarts or signals anything.
ALLOWED_COMMANDS = {IS_ACTIVE, JOB_TEST, START_DRAIN}

#: What each decision does to the host.
ACTIONS: Dict[str, List[str]] = {
    "healthy": [],
    "leave-alone": [],
    "mark-unhealthy": [SET_UNHEALTHY],
    "start-drain": [START_DRAIN],
}

#: What systemctl and pgrep answer with, as their exit code.
ACTIVE, INACTIVE, NO_SUCH_UNIT = 0, 3, 4
BUSY, IDLE = 0, 1

#: The programs that stand in for the host's. Each records its command line, and then does what the test's host says.
#: They are the same files for all tests: macOS checks an executable that it hasn't seen, which takes a while.
PROGRAMS = ("systemctl", "pgrep")
STAND_IN = """#!/bin/sh
printf '%s\\n' "{program} $*" >> "$RUNNER_HOST/events"
. "$RUNNER_HOST/{program}"
"""

#: A program that runs the command in a process of its own, with a Python that has no syslog module.
PROGRAM = """
import sys

sys.modules["syslog"] = None
from infrahouse_toolkit.cli.ih_github import ih_github

ih_github()
"""


class FakeSyslog:
    """
    The ``syslog`` module, recording its messages as events: ``<tag> <priority>: <message>``.

    :param events: The file of the host's events.
    """

    LOG_ERR = "err"
    LOG_INFO = "info"
    LOG_PID = "pid"
    LOG_USER = "user"
    LOG_WARNING = "warning"

    def __init__(self, events: Path):
        self._events = events
        self._tag: Optional[str] = None

    def closelog(self) -> None:
        """Forget the tag."""
        self._tag = None

    def openlog(self, ident: str, logoption: str, facility: str) -> None:
        """
        :param ident: The tag.
        :param logoption: The options. LOG_PID only: LOG_CONS and LOG_PERROR print, and cron would mail that.
        :param facility: The facility. Ubuntu's rsyslog writes LOG_USER to /var/log/syslog.
        """
        assert (logoption, facility) == (self.LOG_PID, self.LOG_USER)
        self._tag = ident

    def syslog(self, priority: str, message: str) -> None:
        """
        :param priority: The message's priority.
        :param message: The message.
        """
        with self._events.open("a", encoding="utf-8") as events:
            events.write(f"{self._tag} {priority}: {message}\n")


class RunnerHost:
    """
    The host that a test runs the check on: by default a healthy, idle one, with half of its disk used.

    :param programs: The directory with the :data:`PROGRAMS`, each in a directory of its own.
    :param directory: A directory of the test's own.
    :param monkeypatch: The test's ``monkeypatch``, which restores what this replaces.
    """

    def __init__(self, programs: Path, directory: Path, monkeypatch: pytest.MonkeyPatch):
        #: How much of the root disk is used, in percent, or the error that reading it raises.
        self.disk: Any = 50
        #: The error that AWS answers SetInstanceHealth with.
        self.aws_error: Optional[Exception] = None
        #: The error that reading the instance's metadata raises.
        self.metadata_error: Optional[Exception] = None
        self._directory = directory
        self._monkeypatch = monkeypatch
        self._events = directory / "events"
        self._events.touch()
        self._service = ACTIVE
        self._job = IDLE
        self.set_service(ACTIVE)
        self.set_job(IDLE)
        monkeypatch.setenv("RUNNER_HOST", str(directory))
        monkeypatch.setenv("PATH", os.pathsep.join(str(programs / program) for program in PROGRAMS))
        monkeypatch.setattr(health_check, "disk_usage", self._disk_usage)
        monkeypatch.setattr(health_check, "syslog", FakeSyslog(self._events))
        monkeypatch.setattr("infrahouse_toolkit.aws.asg_instance.get_client", self._get_client)
        metadata = mock.Mock()
        type(metadata).instance_id = mock.PropertyMock(side_effect=self._instance_id)
        monkeypatch.setattr("infrahouse_toolkit.aws.ec2_instance.ec2_metadata", metadata)

    @property
    def events(self) -> List[str]:
        """
        :return: What the check did, in order: commands, lines in syslog, and calls to AWS.
        """
        return self._events.read_text(encoding="utf-8").splitlines()

    @property
    def syslog_lines(self) -> List[str]:
        """
        :return: The lines the check wrote to syslog, with their tag and priority.
        """
        return [event for event in self.events if event.startswith("gha-check-health ")]

    def assert_job_is_safe(self) -> None:
        """
        Assert that the check ran no command but the three it may, and that it didn't mark a host with a job
        unhealthy, unless the runner's service isn't active.
        """
        assert {event for event in self.events if event.startswith(("systemctl", "pgrep"))} <= ALLOWED_COMMANDS
        if self._job != IDLE and self._service not in (INACTIVE, NO_SUCH_UNIT):
            assert SET_UNHEALTHY not in self.events

    def check(self, *arguments: str) -> Result:
        """
        Run the check.

        :param arguments: The command's options.
        :return: The run's result. Its ``output`` is what cron would mail: stdout and stderr.
        """
        result = CliRunner().invoke(ih_github, ["runner", "check-health", *arguments])
        # click's runner reports an uncaught exception as exit code 1, like a host that isn't healthy.
        assert result.exception is None or isinstance(result.exception, SystemExit), repr(result.exception)
        return result

    def remove(self, program: str) -> None:
        """
        :param program: The program to remove from the host.
        """
        path = [entry for entry in os.environ["PATH"].split(os.pathsep) if Path(entry).name != program]
        self._monkeypatch.setenv("PATH", os.pathsep.join(path))
        if program == "pgrep":
            self._job = None
        else:
            self._service = None

    def set_job(self, exit_code: int, stderr: str = "", hangs: bool = False) -> None:
        """
        :param exit_code: What pgrep exits with: :data:`BUSY`, :data:`IDLE` or a failure of its own.
        :param stderr: What it prints on stderr.
        :param hangs: Whether it doesn't end.
        """
        self._job = None if hangs else exit_code
        self.set_program("pgrep", "exec /bin/sleep 60" if hangs else self._answer(exit_code, "4242", stderr))

    def set_program(self, program: str, code: str) -> None:
        """
        :param program: One of the :data:`PROGRAMS`.
        :param code: The shell code that it runs once it has recorded its command line.
        """
        (self._directory / program).write_text(code, encoding="utf-8")

    def set_service(self, exit_code: int, stderr: str = "", start_exit_code: int = 0, start_stderr: str = "") -> None:
        """
        :param exit_code: What ``systemctl is-active`` exits with: :data:`ACTIVE`, :data:`INACTIVE`,
            :data:`NO_SUCH_UNIT` or a failure of its own.
        :param stderr: What it prints on stderr.
        :param start_exit_code: What ``systemctl start`` exits with.
        :param start_stderr: What it prints on stderr.
        """
        self._service = exit_code
        self.set_program(
            "systemctl",
            f"""case "$1" in
is-active) {self._answer(exit_code, "a state", stderr)} ;;
start) {self._answer(start_exit_code, "", start_stderr)} ;;
esac
exit 99""",
        )

    @staticmethod
    def _answer(exit_code: int, stdout: str, stderr: str) -> str:
        """
        :param exit_code: An exit code.
        :param stdout: What to print on stdout.
        :param stderr: What to print on stderr.
        :return: Shell code that does it.
        """
        return f"echo '{stdout}'; echo '{stderr}' >&2; exit {exit_code}"

    def _disk_usage(self, path: str) -> DiskUsage:
        """
        :param path: The path whose disk to read. It must be the root disk.
        :return: The disk's use.
        """
        assert path == "/"
        if isinstance(self.disk, Exception):
            raise self.disk
        return DiskUsage(total=10000, used=self.disk * 100, free=10000 - self.disk * 100)

    def _get_client(self, service_name: str) -> mock.Mock:
        """
        :param service_name: The AWS service. It must be Auto Scaling.
        :return: A client whose ``set_instance_health()`` records its call, and then fails if it has to.
        """
        assert service_name == "autoscaling"
        return mock.Mock(spec=["set_instance_health"], set_instance_health=self._set_instance_health)

    def _instance_id(self) -> str:
        """
        :return: The instance's ID, from its metadata.
        """
        if self.metadata_error:
            raise self.metadata_error
        return INSTANCE_ID

    def _set_instance_health(self, **kwargs: str) -> None:
        """
        :param kwargs: The call's parameters.
        """
        with self._events.open("a", encoding="utf-8") as events:
            events.write(" ".join(["SetInstanceHealth", *(f"{key}={value}" for key, value in kwargs.items())]) + "\n")
        if self.aws_error:
            raise self.aws_error


def line(  # pylint: disable=too-many-arguments
    decision: str,
    service: str = "yes",
    disk: str = "50.00%",
    threshold: str = "80%",
    critical: str = "90%",
    job: str = "no",
    problems: str = "",
) -> str:
    """
    :param decision: What the check decided.
    :param service: Whether the runner's service is active.
    :param disk: The root disk's use.
    :param threshold: ``--disk-usage-threshold``.
    :param critical: ``--disk-usage-critical-threshold``.
    :param job: Whether a job is running.
    :param problems: What couldn't be read, and why.
    :return: The check's line in syslog, with its tag and priority.
    """
    return (
        f"gha-check-health {'info' if decision == 'healthy' else 'warning'}: service_active={service} disk_used={disk}"
        f" threshold={threshold} critical_threshold={critical} job_running={job} decision={decision}"
        + (f' problems="{problems}"' if problems else "")
    )


THRESHOLDS = ("--disk-usage-threshold", "80", "--disk-usage-critical-threshold", "90")
#: What Puppet runs until SEC-123.
THRESHOLD_ALONE = ("--disk-usage-threshold", "80")


@pytest.fixture(name="programs", scope="module")
def _programs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The directory with the :data:`PROGRAMS`, each in a directory of its own, so that a host can lack one."""
    directory = tmp_path_factory.mktemp("programs")
    for program in PROGRAMS:
        path = directory / program / program
        path.parent.mkdir()
        path.write_text(STAND_IN.format(program=program), encoding="utf-8")
        path.chmod(0o755)
    return directory


@pytest.fixture(name="host")
def _host(programs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[RunnerHost]:
    """
    The host of the test. Whatever the test is about, a job that runs on it must be safe afterwards. The root logger,
    which ``setup_logging()`` configures, is restored.
    """
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    host = RunnerHost(programs, tmp_path, monkeypatch)
    yield host
    root.handlers = handlers
    root.setLevel(level)
    host.assert_job_is_safe()


@pytest.mark.parametrize(
    "disk, idle, busy",
    [
        (50, "healthy", "healthy"),
        (80, "healthy", "healthy"),
        (80.01, "mark-unhealthy", "leave-alone"),
        (85, "mark-unhealthy", "leave-alone"),
        (90, "mark-unhealthy", "leave-alone"),
        (90.01, "mark-unhealthy", "start-drain"),
        (100, "mark-unhealthy", "start-drain"),
    ],
)
@pytest.mark.parametrize("job", [IDLE, BUSY], ids=["idle", "busy"])
def test_disk(host: RunnerHost, disk: float, idle: str, busy: str, job: int) -> None:
    """The table of the two thresholds, and a disk exactly at each: the line in syslog, then what it says, no more."""
    host.disk = disk
    host.set_job(job)
    decision = busy if job == BUSY else idle

    result = host.check(*THRESHOLDS)

    assert host.events == [
        IS_ACTIVE,
        JOB_TEST,
        line(decision, disk=f"{disk:.2f}%", job="yes" if job == BUSY else "no"),
        *ACTIONS[decision],
    ]
    assert result.exit_code == (0 if decision == "healthy" else 1)
    assert (result.output == "") == (decision == "healthy")


@pytest.mark.parametrize(
    "disk, job, decision",
    [
        (50, BUSY, "healthy"),
        (85, BUSY, "leave-alone"),
        (100, BUSY, "leave-alone"),
        (50, IDLE, "healthy"),
        (85, IDLE, "mark-unhealthy"),
        (100, IDLE, "mark-unhealthy"),
    ],
)
def test_no_critical_threshold(host: RunnerHost, disk: float, job: int, decision: str) -> None:
    """The hosts as they are until Puppet passes the critical threshold: however full, a busy one is only logged."""
    host.disk = disk
    host.set_job(job)

    result = host.check(*THRESHOLD_ALONE)

    job_running = "yes" if job == BUSY else "no"
    assert host.events == [
        IS_ACTIVE,
        JOB_TEST,
        line(decision, disk=f"{disk:.2f}%", critical="none", job=job_running),
        *ACTIONS[decision],
    ]
    assert result.exit_code == (0 if decision == "healthy" else 1)


@pytest.mark.parametrize("disk", [50, 85, 100])
@pytest.mark.parametrize("job", [IDLE, BUSY], ids=["idle", "busy"])
@pytest.mark.parametrize("state", [INACTIVE, NO_SUCH_UNIT], ids=["inactive", "no-such-unit"])
def test_service_not_active(host: RunnerHost, state: int, job: int, disk: float) -> None:
    """A host whose runner's service isn't active is marked unhealthy, whatever its disk and with or without a job."""
    host.set_service(state)
    host.set_job(job)
    host.disk = disk

    result = host.check(*THRESHOLDS)

    assert host.events == [
        IS_ACTIVE,
        JOB_TEST,
        line("mark-unhealthy", service="no", disk=f"{disk:.2f}%", job="yes" if job == BUSY else "no"),
        SET_UNHEALTHY,
    ]
    assert result.exit_code == 1


def test_service_not_active_and_nothing_else_can_be_read(host: RunnerHost) -> None:
    """What the check reads only for its line in syslog can't keep a host with an inactive service."""
    host.set_service(INACTIVE)
    host.disk = OSError(5, "Input/output error")
    host.remove("pgrep")

    result = host.check(*THRESHOLDS)

    assert host.events[-1] == SET_UNHEALTHY
    assert "service_active=no disk_used=unknown" in host.syslog_lines[0]
    assert "job_running=unknown decision=mark-unhealthy" in host.syslog_lines[0]
    assert result.exit_code == 1


@pytest.mark.parametrize(
    "exit_code, stderr",
    [
        (1, "Failed to connect to bus: Connection refused"),
        (-9, ""),
    ],
    ids=["systemd-does-not-answer", "killed"],
)
@pytest.mark.parametrize(
    "disk, job, decision",
    [
        (50, IDLE, "mark-unhealthy"),
        (50, BUSY, "leave-alone"),
        (85, IDLE, "mark-unhealthy"),
        (85, BUSY, "leave-alone"),
        (95, BUSY, "start-drain"),
    ],
)
def test_service_unknown(  # pylint: disable=too-many-arguments
    host: RunnerHost, exit_code: int, stderr: str, disk: float, job: int, decision: str
) -> None:
    """
    A systemctl that fails doesn't say whether the runner works. An idle host is replaced, whatever its disk: its runner
    may be dead. A failure can't end a job, so for a busy host the disk decides.
    """
    host.set_service(exit_code, stderr=stderr)
    if exit_code < 0:
        host.set_program("systemctl", '[ "$1" = start ] || kill -9 $$')
    host.set_job(job)
    host.disk = disk

    result = host.check(*THRESHOLDS)

    assert [event for event in host.events if event not in (IS_ACTIVE, JOB_TEST)] == [
        line(
            decision,
            service="unknown",
            disk=f"{disk:.2f}%",
            job="yes" if job == BUSY else "no",
            problems=f"systemctl is-active actions-runner exited with {exit_code}: {stderr or 'no message'}",
        ),
        *ACTIONS[decision],
    ]
    assert result.exit_code == 1


@pytest.mark.parametrize("job", [2, 3])
@pytest.mark.parametrize("disk, decision", [(50, "leave-alone"), (85, "leave-alone"), (95, "start-drain")])
def test_service_and_job_unknown(host: RunnerHost, disk: float, decision: str, job: int) -> None:
    """If neither systemctl nor pgrep answers, a job may be running, so the host isn't marked unhealthy."""
    host.set_service(1, stderr="Failed to connect to bus: Connection refused")
    host.set_job(job)
    host.disk = disk

    result = host.check(*THRESHOLDS)

    assert f"service_active=unknown disk_used={disk:.2f}%" in host.syslog_lines[0]
    assert f"job_running=unknown decision={decision} problems=" in host.syslog_lines[0]
    assert host.events[3:] == ACTIONS[decision]
    assert result.exit_code == 1


@pytest.mark.parametrize("disk, decision", [(50, "leave-alone"), (85, "leave-alone"), (95, "start-drain")])
def test_no_systemctl(host: RunnerHost, disk: float, decision: str) -> None:
    """
    A machine without systemctl, such as a container or a Mac, is never marked unhealthy. In a container on a runner
    host, pgrep finds no job even if one runs on the host, and SetInstanceHealth would end that host.
    """
    host.remove("systemctl")
    host.disk = disk

    result = host.check(*THRESHOLDS)

    assert host.events[0] == JOB_TEST
    assert "service_active=unknown" in host.events[1]
    assert f"job_running=unknown decision={decision} " in host.events[1]
    assert "Can't run systemctl is-active actions-runner: " in host.events[1]
    assert "a job may run outside it" in host.events[1]
    if decision == "start-drain":
        assert host.events[2].startswith("gha-check-health err: action=start-drain result=failed error=")
        assert len(host.events) == 3
    else:
        assert len(host.events) == 2
    assert result.exit_code == 1


@pytest.mark.parametrize("disk, decision", [(85, "leave-alone"), (95, "start-drain")])
@pytest.mark.parametrize(
    "exit_code, stderr, problem",
    [
        (2, "pgrep: invalid option", r"pgrep -f 'Runner\\.Worker' exited with 2: pgrep: invalid option"),
        (3, "pgrep: one\ntwo", r"pgrep -f 'Runner\\.Worker' exited with 3: pgrep: one\ntwo"),
    ],
)
def test_job_unknown(  # pylint: disable=too-many-arguments
    host: RunnerHost, exit_code: int, stderr: str, problem: str, disk: float, decision: str
) -> None:
    """If pgrep fails, the host counts as a busy one, and the error is logged: on one line, whatever pgrep printed."""
    host.set_job(exit_code, stderr=stderr)
    host.disk = disk

    result = host.check(*THRESHOLDS)

    assert host.events == [
        IS_ACTIVE,
        JOB_TEST,
        line(decision, disk=f"{disk:.2f}%", job="unknown", problems=problem),
        *ACTIONS[decision],
    ]
    assert result.exit_code == 1
    assert "ERROR" in result.output
    assert problem in result.output


def test_job_unknown_with_undecodable_output(host: RunnerHost) -> None:
    """What a command prints doesn't stop the check, even if it isn't text."""
    host.set_program("pgrep", "printf 'pgrep: \\377' >&2; exit 3")
    host.disk = 85

    result = host.check(*THRESHOLDS)

    problem = r"pgrep -f 'Runner\\.Worker' exited with 3: pgrep: " + "\N{REPLACEMENT CHARACTER}"
    assert host.events[2:] == [line("leave-alone", disk="85.00%", job="unknown", problems=problem)]
    assert result.exit_code == 1


@pytest.mark.parametrize("disk, decision", [(85, "leave-alone"), (95, "start-drain")])
def test_no_pgrep(host: RunnerHost, disk: float, decision: str) -> None:
    """A host without pgrep counts as a busy one."""
    host.remove("pgrep")
    host.disk = disk

    result = host.check(*THRESHOLDS)

    assert f"job_running=unknown decision={decision} " in host.events[1]
    assert host.events[2:] == ACTIONS[decision]
    assert result.exit_code == 1
    assert r"Can't run pgrep -f 'Runner\\.Worker': " in result.output


def test_pgrep_hangs(host: RunnerHost, monkeypatch: pytest.MonkeyPatch) -> None:
    """A pgrep that doesn't end doesn't stop the check: the host counts as a busy one."""
    monkeypatch.setattr(health_check, "COMMAND_TIMEOUT", 2)
    host.set_job(0, hangs=True)
    host.disk = 85

    result = host.check(*THRESHOLDS)

    problem = r"pgrep -f 'Runner\\.Worker' took longer than 2 seconds"
    assert host.events[2:] == [line("leave-alone", disk="85.00%", job="unknown", problems=problem)]
    assert result.exit_code == 1


def test_job_unknown_on_a_healthy_host(host: RunnerHost) -> None:
    """Under the threshold a failed pgrep changes nothing. It is in syslog, and isn't printed: cron would mail it."""
    host.set_job(3, stderr="pgrep: out of memory")

    result = host.check(*THRESHOLDS)

    problem = r"pgrep -f 'Runner\\.Worker' exited with 3: pgrep: out of memory"
    assert host.events == [IS_ACTIVE, JOB_TEST, line("healthy", job="unknown", problems=problem)]
    assert (result.exit_code, result.output) == (0, "")


@pytest.mark.parametrize("job, decision", [(IDLE, "mark-unhealthy"), (BUSY, "leave-alone")], ids=["idle", "busy"])
def test_disk_cannot_be_read(host: RunnerHost, job: int, decision: str) -> None:
    """A root disk that can't be read counts as one over the threshold, and never as one over the critical one."""
    host.disk = OSError(5, "Input/output error")
    host.set_job(job)

    result = host.check(*THRESHOLDS)

    problem = "Can't read how much of the root disk is used: [Errno 5] Input/output error"
    assert host.events[2:] == [
        line(decision, disk="unknown", job="yes" if job == BUSY else "no", problems=problem),
        *ACTIONS[decision],
    ]
    assert result.exit_code == 1


@pytest.mark.parametrize(
    "exit_code, stderr",
    [
        (5, "Failed to start gha-drain.service: Unit gha-drain.service not found."),
        (1, "Failed to start gha-drain.service: Unit gha-drain.service is masked."),
    ],
    ids=["missing", "does-not-start"],
)
def test_drain_not_started(host: RunnerHost, exit_code: int, stderr: str) -> None:
    """If the drain's unit is missing or doesn't start, that is logged, and the host is left alone."""
    host.set_service(ACTIVE, start_exit_code=exit_code, start_stderr=stderr)
    host.set_job(BUSY)
    host.disk = 95

    result = host.check(*THRESHOLDS)

    error = f"Can't start the host's drain: {START_DRAIN} exited with {exit_code}: {stderr}"
    assert host.events == [
        IS_ACTIVE,
        JOB_TEST,
        line("start-drain", disk="95.00%", job="yes"),
        START_DRAIN,
        f'gha-check-health err: action=start-drain result=failed error="{error}"',
    ]
    assert result.exit_code == 1
    assert error in result.output


@pytest.mark.parametrize(
    "error, message",
    [
        (
            ClientError({"Error": {"Code": "AccessDenied", "Message": "Not authorized"}}, "SetInstanceHealth"),
            "An error occurred (AccessDenied) when calling the SetInstanceHealth operation: Not authorized",
        ),
        (NoCredentialsError(), "Unable to locate credentials"),
    ],
    ids=["refused", "no-credentials"],
)
def test_not_marked_unhealthy(host: RunnerHost, error: Exception, message: str) -> None:
    """If AWS doesn't mark the host unhealthy, a second line in syslog says so, after the call."""
    host.aws_error = error
    host.disk = 85

    result = host.check(*THRESHOLDS)

    failure = f"Can't mark the host unhealthy: {message}"
    assert host.events == [
        IS_ACTIVE,
        JOB_TEST,
        line("mark-unhealthy", disk="85.00%"),
        SET_UNHEALTHY,
        f'gha-check-health err: action=mark-unhealthy result=failed error="{failure}"',
    ]
    assert result.exit_code == 1
    assert failure in result.output


def test_metadata_cannot_be_read(host: RunnerHost) -> None:
    """If the instance can't learn its own ID, that is a failed action too."""
    host.metadata_error = requests.ConnectTimeout("169.254.169.254 timed out")
    host.disk = 85

    result = host.check(*THRESHOLDS)

    assert host.syslog_lines == [
        line("mark-unhealthy", disk="85.00%"),
        "gha-check-health err: action=mark-unhealthy result=failed "
        'error="Can\'t mark the host unhealthy: 169.254.169.254 timed out"',
    ]
    assert result.exit_code == 1


@pytest.mark.parametrize(
    "arguments",
    [
        ("--disk-usage-threshold", "80", "--disk-usage-critical-threshold", "79.9"),
        ("--disk-usage-critical-threshold", "90"),
    ],
    ids=["below", "below-the-default"],
)
def test_critical_threshold_below_the_other(host: RunnerHost, arguments: List[str]) -> None:
    """A critical threshold below the other one is a usage error, and nothing is checked."""
    host.disk = 100

    result = host.check(*arguments)

    assert result.exit_code == 2
    assert "can't be below --disk-usage-threshold" in " ".join(result.output.split())
    assert host.events == []


@pytest.mark.parametrize("disk, decision", [(80, "healthy"), (80.01, "start-drain")])
def test_equal_thresholds(host: RunnerHost, disk: float, decision: str) -> None:
    """The two thresholds can be equal: a busy host over them is drained."""
    host.disk = disk
    host.set_job(BUSY)

    result = host.check("--disk-usage-threshold", "80", "--disk-usage-critical-threshold", "80")

    assert host.events[2:] == [
        line(decision, disk=f"{disk:.2f}%", critical="80%", job="yes"),
        *ACTIONS[decision],
    ]
    assert result.exit_code == (0 if decision == "healthy" else 1)


@pytest.mark.parametrize("disk, decision", [(99, "healthy"), (99.5, "mark-unhealthy")])
def test_default_threshold(host: RunnerHost, disk: float, decision: str) -> None:
    """Without options the threshold is 99%, and there is no critical one."""
    host.disk = disk

    host.check()

    assert host.syslog_lines == [line(decision, disk=f"{disk:.2f}%", threshold="99%", critical="none")]


@pytest.mark.parametrize("job", [IDLE, BUSY], ids=["idle", "busy"])
def test_healthy_run_prints_nothing(host: RunnerHost, capfd: pytest.CaptureFixture, job: int) -> None:
    """A healthy run prints nothing, not even what systemctl and pgrep print: cron would mail it every 5 minutes."""
    host.set_service(ACTIVE, stderr="Warning: something about the unit")
    host.set_job(job, stderr="pgrep: something about a process")

    result = host.check(*THRESHOLDS)

    assert (result.exit_code, result.output) == (0, "")
    # What a command writes to the process's own stdout and stderr goes past click's runner.
    assert capfd.readouterr() == ("", "")


@pytest.mark.parametrize(
    "disk, job, exit_code, actions",
    [(50, IDLE, 0, []), (85, IDLE, 1, [SET_UNHEALTHY]), (85, BUSY, 1, []), (95, BUSY, 1, [START_DRAIN])],
)
def test_no_syslog_module(  # pylint: disable=too-many-arguments
    host: RunnerHost, monkeypatch: pytest.MonkeyPatch, disk: float, job: int, exit_code: int, actions: List[str]
) -> None:
    """Without syslog the check decides and does the same."""
    monkeypatch.setattr(health_check, "syslog", None)
    host.disk = disk
    host.set_job(job)

    result = host.check(*THRESHOLDS)

    assert host.events == [IS_ACTIVE, JOB_TEST, *actions]
    assert result.exit_code == exit_code
    assert (result.output == "") == (exit_code == 0)


def test_process_without_syslog(host: RunnerHost) -> None:
    """In a Python without the syslog module, ih-github is imported, and a healthy run prints nothing."""
    # No disk is over 100%, so the machine that runs the test is healthy.
    result = subprocess.run(
        [sys.executable, "-c", PROGRAM, "runner", "check-health", "--disk-usage-threshold", "100"],
        capture_output=True,
        check=False,
        env=dict(os.environ),
        text=True,
        timeout=60,
    )

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert host.events == [IS_ACTIVE, JOB_TEST]


def test_help() -> None:
    """The help describes both thresholds, a busy host, the drain and the line in syslog."""
    result = CliRunner().invoke(ih_github, ["runner", "check-health", "--help"])

    assert result.exit_code == 0
    help_text = " ".join(result.output.split())
    for text in (
        "before the instance is considered unhealthy. [default: 99.0]",
        "before an instance with a running job is drained.",
        "--disk-usage-threshold marked Unhealthy left alone",
        "--disk-usage-critical-threshold marked Unhealthy drained",
        "gha-drain.service",
        "gha-check-health",
    ):
        assert text in help_text
