"""
The files that a runnerd host's setup reads and writes.
"""

import os
import stat
from contextlib import suppress

from infrahouse_toolkit.github_runner.exceptions import IHRunnerdHostFileError
from infrahouse_toolkit.github_runner.runnerd_host.deadline import Deadline
from infrahouse_toolkit.github_runner.slot_image.stop import StopSignals


class HostFiles:
    """
    Writes files and directories, whole or not at all, with a mode of their own, whatever the umask is. They belong to
    the user that runs this, who is root on a host.

    Nothing here waits for another process: a named pipe, whose opening would, is refused. A step's time and a signal
    are heeded before each file or directory, and again before a file that was written gets its name.

    :param stop: The signals that end the run.
    :type stop: StopSignals
    """

    def __init__(self, stop: StopSignals) -> None:
        self._stop = stop

    # --- Public methods ---

    @staticmethod
    def exists(path: str) -> bool:
        """
        :param path: A path.
        :type path: str
        :return: Whether anything is there, also a link that leads nowhere.
        :rtype: bool
        :raises OSError: If the system doesn't say. ``os.path.lexists`` would call that "no".
        """
        try:
            os.lstat(path)
        except FileNotFoundError:
            return False
        return True

    def has(self, path: str, content: bytes, mode: int, deadline: Deadline) -> bool:
        """
        :param path: A file.
        :type path: str
        :param content: What it is to have.
        :type content: bytes
        :param mode: Its permissions.
        :type mode: int
        :param deadline: The time that its step has.
        :type deadline: Deadline
        :return: Whether it is as :meth:`write` leaves it.
        :rtype: bool
        """
        self._go_on(deadline)
        try:
            status = os.lstat(path)
        except FileNotFoundError:
            return False
        if not (stat.S_ISREG(status.st_mode) and self._is_ours(status, mode) and status.st_size == len(content)):
            return False
        return self.read(path, len(content)) == content

    @staticmethod
    def has_content(path: str) -> bool:
        """
        :param path: A path.
        :type path: str
        :return: Whether a file is there that isn't empty. A directory, a link and a named pipe are none.
        :rtype: bool
        :raises OSError: If the system doesn't say.
        """
        try:
            status = os.lstat(path)
        except FileNotFoundError:
            return False
        return stat.S_ISREG(status.st_mode) and status.st_size > 0

    def has_directory(self, path: str, mode: int, deadline: Deadline) -> bool:
        """
        :param path: A directory.
        :type path: str
        :param mode: Its permissions.
        :type mode: int
        :param deadline: The time that its step has.
        :type deadline: Deadline
        :return: Whether it is as :meth:`make_directory` leaves it.
        :rtype: bool
        """
        self._go_on(deadline)
        try:
            status = os.lstat(path)
        except FileNotFoundError:
            return False
        return stat.S_ISDIR(status.st_mode) and self._is_ours(status, mode)

    def make_directory(self, path: str, mode: int, deadline: Deadline) -> None:
        """
        Make a directory, unless it is there as it is to be.

        :param path: The directory.
        :type path: str
        :param mode: Its permissions.
        :type mode: int
        :param deadline: The time that its step has.
        :type deadline: Deadline
        """
        if not self.has_directory(path, mode, deadline):
            os.makedirs(path, exist_ok=True)
            os.chown(path, os.geteuid(), os.getegid())
            os.chmod(path, mode)

    @staticmethod
    def read(path: str, limit: int) -> bytes:
        """
        :param path: A file, or a link to one.
        :type path: str
        :param limit: How many bytes it may have.
        :type limit: int
        :return: Its content.
        :rtype: bytes
        :raises IHRunnerdHostFileError: If something else is there, or if it is larger.
        :raises OSError: If it can't be read.
        """
        # O_NONBLOCK: otherwise the opening of a named pipe waits until somebody writes to it.
        with open(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC), "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise IHRunnerdHostFileError(f"{path} isn't a file")
            content = file.read(limit + 1)
        if len(content) > limit:
            raise IHRunnerdHostFileError(f"{path} is larger than {limit} bytes")
        return content

    def write(self, path: str, content: bytes, mode: int, deadline: Deadline) -> None:
        """
        Write a file, unless it is there as it is to be: its time is then when it was last changed. It is on the disk
        when this returns, and outlasts a crash of the host.

        :param path: The file.
        :type path: str
        :param content: What it is to have.
        :type content: bytes
        :param mode: Its permissions.
        :type mode: int
        :param deadline: The time that its step has.
        :type deadline: Deadline
        """
        if self.has(path, content, mode, deadline):
            return
        # Always the same name: a run that is killed right here leaves one such file, and the next run replaces it.
        unfinished = f"{path}.unfinished"
        with suppress(FileNotFoundError):
            os.unlink(unfinished)
        # O_EXCL: a file of its own, and nothing that is there already.
        with open(os.open(unfinished, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600), "wb") as new:
            new.write(content)
            new.flush()
            os.fchmod(new.fileno(), mode)
            os.fsync(new.fileno())
        self._go_on(deadline)
        os.replace(unfinished, path)
        directory = os.open(os.path.dirname(path), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    # --- Private methods ---

    def _go_on(self, deadline: Deadline) -> None:
        """
        :param deadline: The time that a step has.
        :type deadline: Deadline
        :raises IHRunnerdHostCommandTimeout: If it is over.
        :raises SystemExit: If a signal asked for a stop.
        """
        self._stop.check()
        deadline.check()

    @staticmethod
    def _is_ours(status: os.stat_result, mode: int) -> bool:
        """
        :param status: The status of a file or a directory.
        :type status: os.stat_result
        :param mode: The permissions that it is to have.
        :type mode: int
        :return: Whether it has them, and belongs to the user that runs this.
        :rtype: bool
        """
        return stat.S_IMODE(status.st_mode) == mode and status.st_uid == os.geteuid()
