"""
Tests for how a host's commands are run (SEC-94), with real processes.
"""

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Iterator, List, Optional
from unittest import mock

import pytest

from infrahouse_toolkit.github_runner.exceptions import (
    IHRunnerdHostCommandError,
    IHRunnerdHostCommandTimeout,
)
from infrahouse_toolkit.github_runner.runnerd_host.commands import Ending, HostCommands
from infrahouse_toolkit.github_runner.runnerd_host.deadline import Deadline
from infrahouse_toolkit.github_runner.slot_image.stop import StopSignals
from infrahouse_toolkit.lock.exceptions import LockAcquireError
from infrahouse_toolkit.lock.system import SystemLock

SH = "/bin/sh"
#: How long a test waits for something that must happen, in seconds, before it fails.
PATIENCE = 30


@pytest.fixture(name="stop")
def _stop() -> Iterator[StopSignals]:
    """
    :return: The signals, caught.
    """
    with StopSignals() as stop:
        yield stop


@pytest.fixture(name="commands")
def _commands(stop: StopSignals) -> HostCommands:
    """
    :param stop: The signals.
    :return: What runs the commands.
    """
    return HostCommands(stop)


class Process:
    """
    A process that isn't this one's child: a command's.

    :param pid: Its PID.
    :type pid: int
    """

    def __init__(self, pid: int) -> None:
        self.pid = pid

    # --- Public properties ---

    @property
    def is_alive(self) -> bool:
        """
        :return: Whether it runs.
        :rtype: bool
        """
        try:
            os.kill(self.pid, 0)
        except ProcessLookupError:
            return False
        return True

    # --- Public methods ---

    @classmethod
    def all_in(cls, path: Path) -> List["Process"]:
        """
        :param path: A file that a command writes PIDs to, in one line. It needn't be there yet.
        :type path: Path
        :return: Its processes.
        :rtype: list
        """
        until = time.monotonic() + PATIENCE
        while not (path.exists() and path.read_text().endswith("\n")):
            assert time.monotonic() < until, f"no {path}"
            time.sleep(0.01)
        return [cls(int(pid)) for pid in path.read_text().split()]

    def wait_for_end(self) -> None:
        """Wait until it has ended, which it has to."""
        until = time.monotonic() + PATIENCE
        while self.is_alive:
            assert time.monotonic() < until, f"{self.pid} is still there"
            time.sleep(0.01)


def test_an_answer(commands: HostCommands) -> None:
    """It is what the command prints to its stdout, with its exit code."""
    answer = commands.ask(SH, "-c", "echo yes; echo noise >&2; exit 1", deadline=Deadline(PATIENCE), answers=(0, 1))
    assert (answer.code, answer.stdout) == (1, "yes\n")


def test_an_answer_isnt_in_the_log(commands: HostCommands, caplog: pytest.LogCaptureFixture) -> None:
    """Neither is what the command prints to its stderr besides."""
    caplog.set_level("INFO")
    commands.ask(SH, "-c", "echo yes; echo noise >&2", deadline=Deadline(PATIENCE))
    assert not caplog.messages


@pytest.mark.parametrize(
    "script, end, lines",
    [
        ("echo out; exit 7", "exited 7: out", ["  | out"]),
        ("echo err >&2; exit 7", "exited 7: err", ["  | err"]),
        (
            "for n in 1 2 3 4; do echo o$n; echo e$n >&2; done; printf 'caf\\303\\251\\033[2K'; exit 7",
            "exited 7: o3 | o4 | caf?? | e2 | e3 | e4",
            [*(f"  | o{n}" for n in range(1, 5)), "  | caf??", *(f"  | e{n}" for n in range(1, 5))],
        ),
        ("exit 7", "exited 7: it printed nothing", []),
    ],
)
def test_no_answer(
    script: str, end: str, lines: List[str], commands: HostCommands, caplog: pytest.LogCaptureFixture
) -> None:
    """Any other code is a failure. The message has the end of each output, and the log has all of both, cleaned."""
    caplog.set_level("INFO")
    for _ in range(2):
        with pytest.raises(IHRunnerdHostCommandError) as failure:
            commands.ask(SH, "-c", script, deadline=Deadline(PATIENCE))
        assert str(failure.value).endswith(end), failure.value
        # The second time it says the same, and the log has that already.
        assert caplog.messages == lines
    with pytest.raises(IHRunnerdHostCommandError):
        commands.ask(SH, "-c", "echo something else; exit 7", deadline=Deadline(PATIENCE))
    assert caplog.messages == [*lines, "  | something else"]


def test_no_answer_in_time(commands: HostCommands, caplog: pytest.LogCaptureFixture) -> None:
    """What the command had printed to both outputs by then is in the log and in the message."""
    caplog.set_level("INFO")
    script = "echo asking; echo no route >&2; exec sleep 1000"
    with pytest.raises(
        IHRunnerdHostCommandTimeout, match=r"sleep 1000 took too long, and was ended: asking \| no route$"
    ):
        commands.ask(SH, "-c", script, deadline=Deadline(1))
    assert caplog.messages == ["  | asking", "  | no route"]


@pytest.mark.parametrize("ask", [True, False])
def test_out_of_time_before_it_begins(ask: bool, commands: HostCommands, tmp_path: Path) -> None:
    """Once the time is over, no command is started."""
    with pytest.raises(IHRunnerdHostCommandTimeout, match="its time is over"):
        (commands.ask if ask else commands.do)(SH, "-c", f"touch {tmp_path}/ran", deadline=Deadline(0))
    assert not (tmp_path / "ran").exists()


def test_an_endless_answer(commands: HostCommands, monkeypatch: pytest.MonkeyPatch) -> None:
    """It isn't kept, and it is none."""
    monkeypatch.setattr(HostCommands, "ANSWER_BYTES", 1000)
    program = "import sys; sys.stdout.write('x' * 5_000_000)"
    with pytest.raises(IHRunnerdHostCommandError, match="printed 5000000 bytes, which is no answer"):
        commands.ask(sys.executable, "-c", program, deadline=Deadline(PATIENCE))


@pytest.mark.parametrize("code", [0, 3])
def test_what_a_command_prints(code: int, commands: HostCommands, caplog: pytest.LogCaptureFixture) -> None:
    """Both of its outputs are in the log, in their order, also of a command that succeeds."""
    caplog.set_level("INFO")
    script = f"echo one; echo two >&2; printf 'Working |\\b/\\rcaf\\303\\251'; exit {code}"
    if code:
        with pytest.raises(IHRunnerdHostCommandError, match=r"exited 3: one \| two \| caf\?\?$"):
            commands.do(SH, "-c", script, deadline=Deadline(PATIENCE))
    else:
        commands.do(SH, "-c", script, deadline=Deadline(PATIENCE))
    assert caplog.messages == ["  | one", "  | two", "  | caf??"]


def test_a_command_that_dies(commands: HostCommands) -> None:
    """The message has the signal, and says that there is nothing else to say."""
    with pytest.raises(IHRunnerdHostCommandError, match="died of signal 9: it printed nothing"):
        commands.do(SH, "-c", "kill -9 $$", deadline=Deadline(PATIENCE))


@pytest.mark.parametrize("argv", [["/no/such/program"], ["/"], [SH, "a\0b"]])
def test_a_command_that_cant_be_run(argv: list, commands: HostCommands) -> None:
    """It is a failure like any other."""
    with pytest.raises(IHRunnerdHostCommandError, match=f"can't run {argv[0]}"):
        commands.do(*argv, deadline=Deadline(PATIENCE))


def test_the_environment(commands: HostCommands, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Nothing of this process's own is in it, and the rest is what Multipass and git need."""
    monkeypatch.setenv("AWS_PROFILE", "somebody")
    monkeypatch.chdir(tmp_path)
    program = "import os; print(sorted(os.environ.items())); print(os.getcwd(), oct(os.umask(0)))"
    said = commands.ask(sys.executable, "-I", "-c", program, deadline=Deadline(PATIENCE)).stdout.splitlines()
    environment = dict(eval(said[0]))  # pylint: disable=eval-used
    # macOS adds this one to every process.
    environment.pop("__CF_USER_TEXT_ENCODING", None)
    assert environment == {
        "HOME": "/root",
        "LC_ALL": "C.UTF-8",
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin",
    }
    assert said[1] == "/ 0o22"


def test_a_variable_of_a_command(commands: HostCommands, caplog: pytest.LogCaptureFixture) -> None:
    """It comes on top."""
    caplog.set_level("INFO")
    commands.do(SH, "-c", 'echo "$EXTRA $HOME"', deadline=Deadline(PATIENCE), environment={"EXTRA": "more"})
    assert caplog.messages == ["  | more /root"]


def test_pipes(commands: HostCommands) -> None:
    """The Multipass snap's client gets pipes, never files, and its stdin is at its end at once."""
    program = (
        "import os, stat, sys; print([stat.S_ISFIFO(os.fstat(n).st_mode) for n in (0, 1, 2)], repr(sys.stdin.read()))"
    )
    said = commands.ask(sys.executable, "-c", program, deadline=Deadline(PATIENCE)).stdout
    assert said == "[True, True, True] ''\n"


def test_no_shell(commands: HostCommands) -> None:
    """A word is a word, whatever is in it."""
    word = "$(id) `id` ; id | id > /tmp/x \" ' \n*"
    assert commands.ask("/bin/echo", word, deadline=Deadline(PATIENCE)).stdout == f"{word}\n"


def test_out_of_time(commands: HostCommands, tmp_path: Path) -> None:
    """The command gets SIGTERM, and what it started too, and what it still prints is read."""
    pids = tmp_path / "pids"
    script = (
        f"trap 'echo cleaning up; echo cleaned > {tmp_path}/cleaned; exit 0' TERM;"
        f" sleep 1000 & echo $! > {pids}; wait"
    )
    with pytest.raises(IHRunnerdHostCommandTimeout, match="took too long, and was ended: cleaning up$"):
        commands.do(SH, "-c", script, deadline=Deadline(1))
    assert (tmp_path / "cleaned").read_text() == "cleaned\n"
    for process in Process.all_in(pids):
        process.wait_for_end()


def test_a_command_that_ignores_sigterm(
    commands: HostCommands, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """It is killed after a while, and what it started too."""
    monkeypatch.setattr(HostCommands, "END_SECONDS", 0.3)
    pids = tmp_path / "pids"
    script = f"trap '' TERM; sleep 1000 & echo $$ $! > {pids}; while :; do sleep 1; done"
    with pytest.raises(IHRunnerdHostCommandTimeout):
        commands.do(SH, "-c", script, deadline=Deadline(0.5))
    for process in Process.all_in(pids):
        process.wait_for_end()


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_a_signal(signum: signal.Signals, commands: HostCommands, tmp_path: Path) -> None:
    """It ends the command, and what that started, and then the run."""
    pids = tmp_path / "pids"

    def _signal() -> None:
        """Signal this process once the command runs."""
        Process.all_in(pids)
        os.kill(os.getpid(), signum)

    threading.Thread(target=_signal, daemon=True).start()
    with pytest.raises(SystemExit) as stopped:
        commands.do(SH, "-c", f"sleep 1000 & echo $$ $! > {pids}; wait", deadline=Deadline(PATIENCE))
    assert stopped.value.code == 128 + signum
    for process in Process.all_in(pids):
        process.wait_for_end()
    with pytest.raises(SystemExit):
        commands.do("/bin/echo", deadline=Deadline(PATIENCE))


class Patient:
    """
    A command as apt-get: it has started another one, in a session of its own, which mustn't be cut off. It takes a
    signal, and ends once the other one has.

    :param directory: Where it writes what became of both.
    :type directory: Path
    :param signum: The signal that it takes. Of any other it dies.
    :type signum: signal.Signals
    :param seconds: How long the other one goes on.
    :type seconds: float
    """

    def __init__(self, directory: Path, signum: signal.Signals, seconds: float = 0.5) -> None:
        self.log = directory / "log"
        self.pids = directory / "pids"
        other = f"import time; time.sleep({seconds}); open({str(self.log)!r}, 'a').write('the other has finished ')"
        self.argv = (
            sys.executable,
            "-c",
            "import os, signal, subprocess, sys\n"
            f"def take(signum, _): open({str(self.log)!r}, 'a').write(f'got {{signum}} ')\n"
            f"signal.signal({int(signum)}, take)\n"
            f"other = subprocess.Popen([sys.executable, '-c', {other!r}])\n"
            f"open({str(self.pids)!r}, 'w').write(f'{{os.getpid()}} {{other.pid}}\\n')\n"
            "other.wait()\n",
        )

    # --- Public methods ---

    def signal_the_run(self) -> None:
        """Send this process SIGTERM once the command runs."""

        def _signal() -> None:
            """Wait for the command, and send it."""
            Process.all_in(self.pids)
            os.kill(os.getpid(), signal.SIGTERM)

        threading.Thread(target=_signal, daemon=True).start()


@pytest.mark.parametrize("hint", [signal.SIGINT, None])
@pytest.mark.parametrize("is_signalled", [True, False])
def test_a_command_that_mustnt_be_cut_off(
    is_signalled: bool, hint: Optional[signal.Signals], commands: HostCommands, tmp_path: Path
) -> None:
    """
    It has a while to end by itself, whether its time is over or a signal ends the run. Only the command itself gets the
    hint, and nothing that it has started.
    """
    patient = Patient(tmp_path, signal.SIGINT, 2)
    if is_signalled:
        patient.signal_the_run()
    with pytest.raises(SystemExit if is_signalled else IHRunnerdHostCommandTimeout):
        commands.do(*patient.argv, deadline=Deadline(PATIENCE if is_signalled else 1), ending=Ending(PATIENCE, hint))
    assert patient.log.read_text() == ("got 2 " if hint else "") + "the other has finished "


def test_a_command_that_has_had_its_while(commands: HostCommands, tmp_path: Path) -> None:
    """It is ended as any other, and what it started too."""
    patient = Patient(tmp_path, signal.SIGINT, 1000)
    patient.signal_the_run()
    began = time.monotonic()
    with pytest.raises(SystemExit):
        commands.do(*patient.argv, deadline=Deadline(PATIENCE), ending=Ending(0.5, signal.SIGINT))
    assert 0.5 < time.monotonic() - began < PATIENCE
    assert patient.log.read_text() == "got 2 "
    for process in Process.all_in(patient.pids):
        process.wait_for_end()


def test_a_while_is_in_the_log(commands: HostCommands, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Whoever has ended the run sees what it still waits for."""
    caplog.set_level("INFO")
    patient = Patient(tmp_path, signal.SIGINT)
    patient.signal_the_run()
    with pytest.raises(SystemExit):
        commands.do(*patient.argv, deadline=Deadline(PATIENCE), ending=Ending(20, signal.SIGINT))
    assert caplog.messages == [f"Waiting up to 20 s for {sys.executable} to end by itself"]


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
@pytest.mark.parametrize("ask", [True, False])
def test_a_signal_before_it_begins(ask: bool, signum: signal.Signals, commands: HostCommands) -> None:
    """Once it has come, no command is started, not even one that is ended at once."""
    os.kill(os.getpid(), signum)
    with mock.patch.object(subprocess, "Popen") as popen, pytest.raises(SystemExit) as stopped:
        (commands.ask if ask else commands.do)("/bin/echo", deadline=Deadline(PATIENCE))
    assert stopped.value.code == 128 + signum
    popen.assert_not_called()


def test_a_process_that_a_command_leaves(commands: HostCommands, tmp_path: Path) -> None:
    """It holds the command's output, and isn't waited for. After a failure it is ended."""
    pids = tmp_path / "pids"
    for code in (0, 1):
        pids.unlink(missing_ok=True)
        answer = commands.ask(
            SH, "-c", f"sleep 1000 & echo $! > {pids}; echo done; exit {code}", deadline=Deadline(9), answers=(0, 1)
        )
        assert answer.stdout == "done\n"
        left = Process.all_in(pids)[0]
        if code == 0:
            assert left.is_alive
            os.kill(left.pid, signal.SIGKILL)
        left.wait_for_end()


def test_a_command_that_closes_its_output(commands: HostCommands, tmp_path: Path) -> None:
    """It is waited for all the same."""
    commands.do(SH, "-c", f"exec >&- 2>&-; sleep 0.3; touch {tmp_path}/ended", deadline=Deadline(PATIENCE))
    assert (tmp_path / "ended").exists()


def test_the_lock_is_the_commands_too(commands: HostCommands, tmp_path: Path) -> None:
    """While a command runs that a killed run has left, no other run gets the lock."""
    lock_file, pids = str(tmp_path / "lock"), tmp_path / "pids"
    lock = SystemLock(lock_file)
    lock.__enter__()  # pylint: disable=unnecessary-dunder-call
    commands.share(lock.fileno())
    commands.do(SH, "-c", f"sleep 1000 & echo $! > {pids}", deadline=Deadline(PATIENCE))
    # As the kernel does when it kills the run: the lock isn't released, its descriptor is closed.
    os.close(lock.fileno())
    os.open("/dev/null", os.O_RDONLY)
    left = Process.all_in(pids)[0]
    with pytest.raises(LockAcquireError):
        with SystemLock(lock_file, blocking=False):
            pass
    os.kill(left.pid, signal.SIGKILL)
    left.wait_for_end()
    with SystemLock(lock_file, blocking=False):
        pass
