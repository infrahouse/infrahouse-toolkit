"""
Tests for how a host's commands are run (SEC-94), with real processes.
"""

import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Iterator

import pytest

from infrahouse_toolkit.github_runner.exceptions import (
    IHRunnerdHostCommandError,
    IHRunnerdHostCommandTimeout,
)
from infrahouse_toolkit.github_runner.runnerd_host.commands import HostCommands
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


def _wait_for(path: Path) -> str:
    """
    :param path: A file that a command writes.
    :return: What it has, once it has a line.
    """
    until = time.monotonic() + PATIENCE
    while not (path.exists() and path.read_text().endswith("\n")):
        assert time.monotonic() < until, f"no {path}"
        time.sleep(0.01)
    return path.read_text()


def _is_alive(pid: int) -> bool:
    """
    :param pid: A process that isn't this one's child.
    :return: Whether it runs.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_for_end(pid: int) -> None:
    """
    :param pid: A process that has to end.
    """
    until = time.monotonic() + PATIENCE
    while _is_alive(pid):
        assert time.monotonic() < until, f"{pid} is still there"
        time.sleep(0.01)


def test_an_answer(commands: HostCommands) -> None:
    """It is what the command prints to its stdout, with its exit code."""
    answer = commands.ask(SH, "-c", "echo yes; echo noise >&2; exit 1", deadline=Deadline(PATIENCE), answers=(0, 1))
    assert (answer.code, answer.stdout) == (1, "yes\n")


def test_no_answer(commands: HostCommands, caplog: pytest.LogCaptureFixture) -> None:
    """Any other code is a failure, with the end of what the command said about it."""
    caplog.set_level("INFO")
    with pytest.raises(IHRunnerdHostCommandError) as failure:
        commands.ask(SH, "-c", "echo out; for n in 1 2 3 4; do echo $n >&2; done; exit 7", deadline=Deadline(PATIENCE))
    assert str(failure.value).endswith("exit 7 exited 7: 2 | 3 | 4")
    assert not caplog.messages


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
    with pytest.raises(IHRunnerdHostCommandTimeout, match="took too long, and was ended"):
        commands.do(SH, "-c", script, deadline=Deadline(1))
    assert _wait_for(tmp_path / "cleaned") == "cleaned\n"
    _wait_for_end(int(pids.read_text()))


def test_a_command_that_ignores_sigterm(
    commands: HostCommands, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """It is killed after a while, and what it started too."""
    monkeypatch.setattr(HostCommands, "END_SECONDS", 0.3)
    pids = tmp_path / "pids"
    script = f"trap '' TERM; sleep 1000 & echo $$ $! > {pids}; while :; do sleep 1; done"
    with pytest.raises(IHRunnerdHostCommandTimeout):
        commands.do(SH, "-c", script, deadline=Deadline(0.5))
    for pid in _wait_for(pids).split():
        _wait_for_end(int(pid))


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_a_signal(signum: signal.Signals, commands: HostCommands, tmp_path: Path) -> None:
    """It ends the command, and what that started, and then the run."""
    pids = tmp_path / "pids"

    def _signal() -> None:
        """Signal this process once the command runs."""
        _wait_for(pids)
        os.kill(os.getpid(), signum)

    threading.Thread(target=_signal, daemon=True).start()
    with pytest.raises(SystemExit) as stopped:
        commands.do(SH, "-c", f"sleep 1000 & echo $$ $! > {pids}; wait", deadline=Deadline(PATIENCE))
    assert stopped.value.code == 128 + signum
    for pid in pids.read_text().split():
        _wait_for_end(int(pid))
    with pytest.raises(SystemExit):
        commands.do("/bin/echo", deadline=Deadline(PATIENCE))


def test_uninterrupted(commands: HostCommands, tmp_path: Path) -> None:
    """A signal ends nothing inside the block, and the run right after it."""
    with pytest.raises(SystemExit):
        with commands.uninterrupted():
            commands.do(SH, "-c", f"kill -TERM {os.getpid()}; sleep 0.5; touch {tmp_path}/one", deadline=Deadline(9))
            commands.do(SH, "-c", f"touch {tmp_path}/two", deadline=Deadline(9))
    assert sorted(path.name for path in tmp_path.iterdir()) == ["one", "two"]


def test_uninterrupted_still_has_a_limit(commands: HostCommands) -> None:
    """The time of a command ends there too, and signals count again after the block."""
    with pytest.raises(IHRunnerdHostCommandTimeout):
        with commands.uninterrupted():
            commands.do("/bin/sleep", "1000", deadline=Deadline(0.3))
    os.kill(os.getpid(), signal.SIGTERM)
    with pytest.raises(SystemExit):
        commands.do("/bin/echo", deadline=Deadline(PATIENCE))


def test_a_process_that_a_command_leaves(commands: HostCommands, tmp_path: Path) -> None:
    """It holds the command's output, and isn't waited for. After a failure it is ended."""
    pids = tmp_path / "pids"
    for code in (0, 1):
        pids.unlink(missing_ok=True)
        answer = commands.ask(
            SH, "-c", f"sleep 1000 & echo $! > {pids}; echo done; exit {code}", deadline=Deadline(9), answers=(0, 1)
        )
        assert answer.stdout == "done\n"
        left = int(_wait_for(pids))
        if code == 0:
            assert _is_alive(left)
            os.kill(left, signal.SIGKILL)
        _wait_for_end(left)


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
    left = int(_wait_for(pids))
    with pytest.raises(LockAcquireError):
        with SystemLock(lock_file, blocking=False):
            pass
    os.kill(left, signal.SIGKILL)
    _wait_for_end(left)
    with SystemLock(lock_file, blocking=False):
        pass
