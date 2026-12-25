"""
runnerd's two commands for the slot image, run as the host runs them.
"""

import os
import pwd
import re
import signal
import subprocess
import time
from contextlib import suppress
from logging import getLogger
from typing import Dict, List, Optional

from infrahouse_toolkit.github_runner.exceptions import (
    IHSlotImageOutputError,
    IHSlotImageRunnerdError,
)
from infrahouse_toolkit.github_runner.slot_image.stop import StopSignals

LOG = getLogger(__name__)


class Runnerd:
    """
    runnerd, a script of one file, as far as it makes the slot image: ``slot-image-id`` names the image that a config
    asks for, and ``slot-image`` builds it.

    The host's Python runs it, :attr:`PYTHON`, with an environment made here (:attr:`environment`), so nothing of the
    toolkit's own changes what it does: not its interpreter, a virtual environment, a ``PYTHONPATH`` or the AWS
    credentials. What it writes to stderr, and what ``slot-image`` writes to stdout, goes straight to the command's own.

    It runs in a session of its own. So Ctrl-C in a terminal reaches the toolkit's command only, which then ends
    runnerd and what runnerd started, :meth:`_end`, in an order that lets runnerd clean up.

    :param script: runnerd's file, ``runnerd.py``.
    :type script: str
    :param config: The config that the image is made from.
    :type config: str
    :param stop: The signals that end it.
    :type stop: StopSignals
    """

    #: The host's own Python, whatever interpreter runs the toolkit.
    PYTHON = "/usr/bin/python3"
    #: Where runnerd finds its programs. Multipass is a snap.
    PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin"
    #: The umask that runnerd makes its files with: the image is readable by all, as Multipass's daemon needs it.
    UMASK = 0o022
    #: How long ``slot-image-id`` may take, in seconds. It reads two files and calls nothing.
    ID_SECONDS = 60
    #: How long runnerd has to clean up after SIGINT, in seconds, before it is killed.
    END_SECONDS = 10
    #: What ``slot-image-id`` prints: the ID and the end of the line.
    ID = re.compile(rb"([0-9a-fA-F]{64})\n?")

    def __init__(self, script: str, config: str, stop: StopSignals) -> None:
        self._script = script
        self._config = config
        self._stop = stop

    # --- Public properties ---

    @property
    def environment(self) -> Dict[str, str]:
        """
        :return: The whole environment that runnerd runs with. Nothing in it comes from the command's own.
        :rtype: dict
        """
        return {"HOME": pwd.getpwuid(os.geteuid()).pw_dir, "LANG": "C.UTF-8", "PATH": self.PATH}

    # --- Public methods ---

    def build(self, output: str) -> None:
        """
        Build the image. It takes minutes. runnerd gives the file the output's name only when the image is whole.

        :param output: The image's file.
        :type output: str
        :raises IHSlotImageRunnerdError: If runnerd fails, or can't be run.
        :raises SystemExit: If a signal asked for a stop. runnerd has ended by then.
        """
        self._run("slot-image", "--output", output)
        if not os.path.isfile(output):
            raise IHSlotImageRunnerdError(f"runnerd's slot-image exited 0, but there is no file {output}.")

    def check_apart(self, output: str) -> None:
        """
        Check that the image needn't take the place of a file that runnerd needs: its config or its script. runnerd's
        ``slot-image`` refuses such an output too, but a host that downloads its image never runs it.

        :param output: The image's file.
        :type output: str
        :raises IHSlotImageOutputError: If the output is one of them, under the same name or another one.
        """
        for what, path in (("config", self._config), ("script", self._script)):
            if self._is_same_file(path, output):
                raise IHSlotImageOutputError(
                    f"The image can't be made at {output}: that is runnerd's {what}, {path}. It needs its own file."
                )

    def image_id(self) -> str:
        """
        Ask for the ID of the image that the config asks for.

        :return: The ID, 64 hex digits.
        :rtype: str
        :raises IHSlotImageRunnerdError: If runnerd fails, can't be run, takes over :attr:`ID_SECONDS`, or prints
            anything else.
        :raises SystemExit: If a signal asked for a stop. runnerd has ended by then.
        """
        printed = self._run("slot-image-id", stdout=subprocess.PIPE, seconds=self.ID_SECONDS)
        match = self.ID.fullmatch(printed)
        if match is None:
            raise IHSlotImageRunnerdError(
                f"runnerd's slot-image-id didn't print an image's ID for {self._config}: an ID is 64 hex digits and"
                f" nothing else, and it printed {len(printed)} bytes that aren't one."
            )
        return match.group(1).decode("ascii")

    # --- Private methods ---

    def _end(self, process: subprocess.Popen) -> None:
        """
        End runnerd and all that it started and that is still in its session.

        runnerd gets SIGINT, not SIGTERM: on SIGTERM it would die at once and leave its unfinished file beside the
        output, and on SIGINT it removes that file. What is left after :attr:`END_SECONDS` is killed.

        :param process: runnerd.
        :type process: subprocess.Popen
        """
        LOG.info("Ending runnerd, PID %d.", process.pid)
        self._signal(process, signal.SIGINT)
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=self.END_SECONDS)
        self._signal(process, signal.SIGKILL)
        process.wait()

    @staticmethod
    def _is_same_file(path: str, other: str) -> bool:
        """
        :param path: A path.
        :type path: str
        :param other: Another one.
        :type other: str
        :return: Whether both name one file, there or not: the same path, a link, or another way to write it.
        :rtype: bool
        """
        try:
            return os.path.samefile(path, other)
        except OSError:
            # One of them isn't there. The paths can still lead to the same place.
            return os.path.realpath(path) == os.path.realpath(other)

    def _run(self, command: str, *arguments: str, stdout: Optional[int] = None, seconds: float = float("inf")) -> bytes:
        """
        Run one of runnerd's commands to its end.

        :param command: runnerd's command.
        :type command: str
        :param arguments: Its arguments, after the config.
        :type arguments: str
        :param stdout: Its stdout, as :class:`subprocess.Popen` takes it. None is the toolkit's own.
        :type stdout: int
        :param seconds: How long it may take.
        :type seconds: float
        :return: What it wrote to its stdout, if ``stdout`` is a pipe.
        :rtype: bytes
        :raises IHSlotImageRunnerdError: If it can't be run, fails, or takes too long.
        :raises SystemExit: If a signal asked for a stop.
        """
        self._stop.check()
        argv: List[str] = [self.PYTHON, self._script, command, "--config", self._config, *arguments]
        LOG.debug("Running %s", argv)
        until = time.monotonic() + seconds
        try:
            process = subprocess.Popen(  # pylint: disable=consider-using-with
                argv,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                env=self.environment,
                start_new_session=True,
                umask=self.UMASK,
            )
        except OSError as err:
            raise IHSlotImageRunnerdError(f"Can't run {self.PYTHON} for runnerd's {command}: {err.strerror}.") from err
        ended = False
        with process:
            try:
                while not ended:
                    with suppress(subprocess.TimeoutExpired):
                        printed, _ = process.communicate(timeout=self._stop.TICK)
                        ended = True
                    self._stop.check()
                    if not ended and time.monotonic() > until:
                        raise IHSlotImageRunnerdError(
                            f"runnerd's {command} for {self._config} didn't end in {seconds:g} seconds."
                        )
            finally:
                if not ended:
                    self._end(process)
                elif process.returncode != 0:
                    # A runnerd that was killed leaves what it started.
                    self._signal(process, signal.SIGKILL)
        if process.returncode != 0:
            how = f"exited {process.returncode}" if process.returncode > 0 else f"died of signal {-process.returncode}"
            raise IHSlotImageRunnerdError(f"runnerd's {command} for {self._config} failed: it {how}.")
        return printed

    @staticmethod
    def _signal(process: subprocess.Popen, signum: int) -> None:
        """
        Signal runnerd's process group: runnerd, whose PID is the group's ID, and what it started.

        :param process: runnerd.
        :type process: subprocess.Popen
        :param signum: The signal.
        :type signum: int
        """
        # Nobody left to signal. macOS says so with EPERM while the last one is a zombie.
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signum)
