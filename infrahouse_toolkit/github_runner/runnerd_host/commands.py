"""
How the commands of a runnerd host's setup are run.
"""

import os
import selectors
import signal
import subprocess
import time
from contextlib import suppress
from dataclasses import dataclass
from logging import getLogger
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from infrahouse_toolkit.github_runner.exceptions import (
    IHRunnerdHostCommandError,
    IHRunnerdHostCommandTimeout,
)
from infrahouse_toolkit.github_runner.runnerd_host.deadline import Deadline
from infrahouse_toolkit.github_runner.runnerd_host.text import TerminalText
from infrahouse_toolkit.github_runner.slot_image.stop import StopSignals

LOG = getLogger(__name__)


@dataclass(frozen=True)
class Answer:
    """
    What a command answered that was asked about the host.
    """

    #: Its exit code, one of those that are an answer.
    code: int
    #: What it printed to its stdout.
    stdout: str


@dataclass(frozen=True)
class Ending:
    """
    What a command gets before SIGTERM, when its time is over or a signal ends the run. Most get nothing.
    """

    #: How long it has to end by itself, in seconds: what it does mustn't be cut off.
    grace: float = 0
    #: What it gets at the beginning of that, alone, without what it has started. None: it isn't told.
    hint: Optional[signal.Signals] = None


class HostCommands:
    """
    Runs the commands, each by its full path, never through a shell, and with an environment made here.

    A command gets a pipe for its stdin, with nothing in it, and pipes for its output: the Multipass snap's client reads
    nothing from a file, and what it writes to one is lost. It runs in a session of its own. So Ctrl-C in a terminal
    reaches this process only, which then ends the command and what that started.

    :param stop: The signals that end a command.
    :type stop: StopSignals
    """

    #: The whole environment of a command. Puppet's has no HOME, in which the Multipass snap's client and git keep
    #: files, and no locale, for which each of Multipass's commands prints a warning.
    ENVIRONMENT = {
        "HOME": "/root",
        "LC_ALL": "C.UTF-8",
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin",
    }
    #: How many bytes of an answer are read. A longer one is none.
    ANSWER_BYTES = 1024 * 1024
    #: How long a command has to end after SIGTERM, in seconds, before it is killed. ``runner-slot-image`` ends runnerd,
    #: aborts its upload and releases its lock.
    END_SECONDS = 30
    #: The umask that a command makes its files with: multipassd has to read the slot image.
    UMASK = 0o022

    def __init__(self, stop: StopSignals) -> None:
        self._stop = stop
        #: What the log has already of each command that didn't answer: a wait asks the same again and again.
        self._told: Dict[Tuple[str, ...], List[str]] = {}
        #: File descriptors that every command inherits: see :meth:`share`.
        self._shared: List[int] = []

    # --- Public methods ---

    def ask(self, *argv: str, deadline: Deadline, answers: Sequence[int] = (0,)) -> Answer:
        """
        Ask about the host. What the command prints is in the log only if it is no answer, however the command ended,
        and only once if it says the same again.

        :param argv: The command: its full path, and its arguments.
        :type argv: str
        :param deadline: The time it has.
        :type deadline: Deadline
        :param answers: The exit codes that are an answer.
        :type answers: Sequence
        :return: The answer.
        :rtype: Answer
        :raises IHRunnerdHostCommandError: If it can't be run, ends with another code, prints too much, or takes too
            long.
        :raises SystemExit: If a signal asked for a stop. The command has ended by then.
        """
        answer: List[bytes] = []
        stdout, stderr = TerminalText(), TerminalText()
        size = 0

        def _take(data: bytes) -> None:
            """
            :param data: What the command printed to its stdout next.
            :type data: bytes
            """
            nonlocal size
            size += len(data)
            stdout.add(data)
            if size <= self.ANSWER_BYTES:
                answer.append(data)

        is_answered = False
        try:
            code = self._run(argv, deadline, {}, _take, stderr.add, Ending())
            is_answered = code in answers and size <= self.ANSWER_BYTES
        except IHRunnerdHostCommandTimeout as err:
            raise IHRunnerdHostCommandTimeout(f"{err}: {self._end_of(stdout, stderr)}") from err
        finally:
            lines = [*stdout.lines, *stderr.lines]
            if not is_answered and self._told.get(argv) != lines:
                self._told[argv] = lines
                self._log(lines)
        if code not in answers:
            raise IHRunnerdHostCommandError(self._failed(argv, code, stdout, stderr))
        if size > self.ANSWER_BYTES:
            raise IHRunnerdHostCommandError(f"{' '.join(argv)} printed {size} bytes, which is no answer")
        return Answer(code, b"".join(answer).decode("utf-8", errors="replace"))

    def do(
        self,
        *argv: str,
        deadline: Deadline,
        environment: Optional[Mapping[str, str]] = None,
        ending: Ending = Ending(),
    ) -> None:
        """
        Do something to the host. What the command printed is in the log once it has ended, however it ended.

        :param argv: The command: its full path, and its arguments.
        :type argv: str
        :param deadline: The time it has.
        :type deadline: Deadline
        :param environment: Variables that this command needs besides :attr:`ENVIRONMENT`.
        :type environment: Mapping
        :param ending: How it is ended before its time.
        :type ending: Ending
        :raises IHRunnerdHostCommandError: If it can't be run, fails, or takes too long.
        :raises SystemExit: If a signal asked for a stop. The command has ended by then.
        """
        output = TerminalText()
        try:
            code = self._run(argv, deadline, environment or {}, output.add, None, ending)
        except IHRunnerdHostCommandTimeout as err:
            raise IHRunnerdHostCommandTimeout(f"{err}: {self._end_of(output)}") from err
        finally:
            self._log(output.lines)
        if code != 0:
            raise IHRunnerdHostCommandError(self._failed(argv, code, output))

    def share(self, descriptor: int) -> None:
        """
        :param descriptor: A file descriptor that every command inherits from now on. With a lock's, the lock lasts as
            long as any command of this run does, also if the run itself is killed.
        :type descriptor: int
        """
        self._shared.append(descriptor)

    # --- Private methods ---

    def _end(self, process: subprocess.Popen, selector: selectors.BaseSelector, ending: Ending) -> None:
        """
        End a command, and what it started and is still in its session.

        :param process: The command.
        :type process: subprocess.Popen
        :param selector: Its output.
        :type selector: selectors.BaseSelector
        :param ending: What it gets before SIGTERM.
        :type ending: Ending
        """
        if ending.grace:
            LOG.info("Waiting up to %g s for %s to end by itself", ending.grace, process.args[0])
            if ending.hint is not None:
                process.send_signal(ending.hint)
            with suppress(TimeoutError):
                self._follow(process, selector, Deadline(ending.grace), heedful=False)
        self._signal(process, signal.SIGTERM)
        with suppress(TimeoutError):
            self._follow(process, selector, Deadline(self.END_SECONDS), heedful=False)
        self._signal(process, signal.SIGKILL)
        process.wait()

    @staticmethod
    def _end_of(*outputs: TerminalText) -> str:
        """
        :param outputs: What a command printed, to each of its outputs.
        :type outputs: TerminalText
        :return: The end of it, for a message.
        :rtype: str
        """
        return " | ".join(output.end for output in outputs if output.end) or "it printed nothing"

    @classmethod
    def _failed(cls, argv: Sequence[str], code: int, *outputs: TerminalText) -> str:
        """
        :param argv: A command that failed.
        :type argv: Sequence
        :param code: Its exit code, negative for the number of the signal that it died of.
        :type code: int
        :param outputs: What it printed, to each of its outputs.
        :type outputs: TerminalText
        :return: How it ended, for a message.
        :rtype: str
        """
        how = f"exited {code}" if code >= 0 else f"died of signal {-code}"
        return f"{' '.join(argv)} {how}: {cls._end_of(*outputs)}"

    def _follow(
        self,
        process: subprocess.Popen,
        selector: selectors.BaseSelector,
        deadline: Deadline,
        heedful: bool = True,
    ) -> None:
        """
        Read what a command prints, until it has ended.

        It can leave a process that still holds its output. Once the command has ended, that is waited for only as long
        as it prints.

        :param process: The command.
        :type process: subprocess.Popen
        :param selector: Its output, each pipe with what takes its bytes.
        :type selector: selectors.BaseSelector
        :param deadline: The time it has.
        :type deadline: Deadline
        :param heedful: Whether a signal that asks for a stop ends the wait, within :attr:`StopSignals.TICK`.
        :type heedful: bool
        :raises TimeoutError: If the time is over.
        :raises SystemExit: If a signal asked for a stop.
        """
        while True:
            # Before the pipes: what it printed at its end is then there to be read.
            ended = process.poll() is not None
            ready = selector.select(min(self._stop.TICK, deadline.left)) if selector.get_map() else []
            for key, _ in ready:
                data = os.read(key.fd, 64 * 1024)
                if data:
                    key.data(data)
                else:
                    selector.unregister(key.fileobj)
            if ended and not ready:
                return
            if heedful:
                self._stop.check()
            if deadline.left == 0:
                raise TimeoutError
            if not selector.get_map():
                # It has closed its output, and may go on.
                time.sleep(0.01)

    @staticmethod
    def _log(lines: Sequence[str]) -> None:
        """
        :param lines: What a command printed. The mark tells it from the run's own lines.
        :type lines: Sequence
        """
        for line in lines:
            LOG.info("  | %s", line)

    def _run(  # pylint: disable=too-many-arguments
        self,
        argv: Sequence[str],
        deadline: Deadline,
        environment: Mapping[str, str],
        stdout: Callable[[bytes], None],
        stderr: Optional[Callable[[bytes], None]],
        ending: Ending,
    ) -> int:
        """
        Run a command to its end.

        :param argv: The command: its full path, and its arguments.
        :type argv: Sequence
        :param deadline: The time it has.
        :type deadline: Deadline
        :param environment: Variables besides :attr:`ENVIRONMENT`.
        :type environment: Mapping
        :param stdout: Takes what it prints to its stdout.
        :type stdout: Callable
        :param stderr: Takes what it prints to its stderr. None: ``stdout`` gets that too, in the order it is printed.
        :type stderr: Callable
        :param ending: How it is ended before its time.
        :type ending: Ending
        :return: Its exit code, negative for the number of the signal that it died of.
        :rtype: int
        :raises IHRunnerdHostCommandError: If it can't be run, or takes too long. It isn't run at all once the time is
            over.
        :raises SystemExit: If a signal asked for a stop.
        """
        self._stop.check()
        deadline.check()
        LOG.debug("Running %s", argv)
        variables: Dict[str, str] = {**self.ENVIRONMENT, **environment}
        try:
            process = subprocess.Popen(  # pylint: disable=consider-using-with
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT if stderr is None else subprocess.PIPE,
                cwd="/",
                env=variables,
                pass_fds=self._shared,
                start_new_session=True,
                umask=self.UMASK,
            )
        except (OSError, ValueError) as err:
            # ValueError: an argument that no program can get, with a null character for example.
            raise IHRunnerdHostCommandError(f"can't run {' '.join(argv)}: {err}") from err
        with process, selectors.DefaultSelector() as selector:
            process.stdin.close()
            selector.register(process.stdout, selectors.EVENT_READ, stdout)
            if stderr is not None:
                selector.register(process.stderr, selectors.EVENT_READ, stderr)
            try:
                self._follow(process, selector, deadline)
            except TimeoutError as err:
                raise IHRunnerdHostCommandTimeout(f"{' '.join(argv)} took too long, and was ended") from err
            finally:
                if process.returncode is None:
                    self._end(process, selector, ending)
                elif process.returncode != 0:
                    # A command that was killed leaves what it started.
                    self._signal(process, signal.SIGKILL)
        return process.returncode

    @staticmethod
    def _signal(process: subprocess.Popen, signum: int) -> None:
        """
        Signal a command's process group: the command, whose PID is the group's ID, and what it started.

        :param process: The command.
        :type process: subprocess.Popen
        :param signum: The signal.
        :type signum: int
        """
        # Nobody left to signal. macOS says so with EPERM while the last one is a zombie.
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signum)
