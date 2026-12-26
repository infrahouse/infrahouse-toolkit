"""
The files that a runnerd host's setup writes.
"""

import os
import stat


class HostFiles:
    """
    Writes files and directories, whole or not at all, with a mode of their own, whatever the umask is. They belong to
    the user that runs this, who is root on a host.
    """

    # --- Public methods ---

    @classmethod
    def has(cls, path: str, content: bytes, mode: int) -> bool:
        """
        :param path: A file.
        :type path: str
        :param content: What it is to have.
        :type content: bytes
        :param mode: Its permissions.
        :type mode: int
        :return: Whether it is as :meth:`write` leaves it.
        :rtype: bool
        """
        try:
            status = os.lstat(path)
        except FileNotFoundError:
            return False
        if not (stat.S_ISREG(status.st_mode) and cls._is_ours(status, mode) and status.st_size == len(content)):
            return False
        with open(path, "rb") as existing:
            return existing.read() == content

    @classmethod
    def has_directory(cls, path: str, mode: int) -> bool:
        """
        :param path: A directory.
        :type path: str
        :param mode: Its permissions.
        :type mode: int
        :return: Whether it is as :meth:`make_directory` leaves it.
        :rtype: bool
        """
        try:
            status = os.lstat(path)
        except FileNotFoundError:
            return False
        return stat.S_ISDIR(status.st_mode) and cls._is_ours(status, mode)

    @classmethod
    def make_directory(cls, path: str, mode: int) -> None:
        """
        Make a directory, unless it is there as it is to be.

        :param path: The directory.
        :type path: str
        :param mode: Its permissions.
        :type mode: int
        """
        if not cls.has_directory(path, mode):
            os.makedirs(path, exist_ok=True)
            os.chown(path, os.geteuid(), os.getegid())
            os.chmod(path, mode)

    @classmethod
    def write(cls, path: str, content: bytes, mode: int) -> None:
        """
        Write a file, unless it is there as it is to be: its time is then when it was last changed.

        :param path: The file.
        :type path: str
        :param content: What it is to have.
        :type content: bytes
        :param mode: Its permissions.
        :type mode: int
        """
        if cls.has(path, content, mode):
            return
        # Always the same name: a run that is killed right here leaves one such file, and the next run replaces it.
        unfinished = f"{path}.unfinished"
        with open(unfinished, "wb") as new:
            new.write(content)
            os.fchmod(new.fileno(), mode)
        os.replace(unfinished, path)

    # --- Private methods ---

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
