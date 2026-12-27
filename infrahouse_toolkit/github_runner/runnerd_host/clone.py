"""
runnerd's clone on a host.
"""

import os

from infrahouse_toolkit.github_runner.exceptions import IHRunnerdHostCommandError
from infrahouse_toolkit.github_runner.runnerd_host.commands import HostCommands
from infrahouse_toolkit.github_runner.runnerd_host.deadline import Deadline
from infrahouse_toolkit.github_runner.runnerd_host.files import HostFiles

GIT = "/usr/bin/git"
RM = "/usr/bin/rm"


class RunnerdClone:
    """
    A clone of runnerd at one commit.

    :param path: Its directory.
    :type path: str
    :param commit: The commit.
    :type commit: str
    :param commands: Runs ``git``.
    :type commands: HostCommands
    """

    URL = "https://github.com/infrahouse/runnerd.git"

    def __init__(self, path: str, commit: str, commands: HostCommands) -> None:
        self._path = path
        self._commit = commit
        self._commands = commands

    # --- Public methods ---

    def is_there(self, deadline: Deadline) -> bool:
        """
        :param deadline: The time it has.
        :type deadline: Deadline
        :return: Whether the host has the clone, at its commit.
        :rtype: bool
        :raises IHRunnerdHostCommandError: If git doesn't say.
        """
        # Without its own .git, git would answer for a repository further up.
        return os.path.isdir(os.path.join(self._path, ".git")) and self._head(self._path, deadline) == self._commit

    def make(self, deadline: Deadline) -> None:
        """
        Make the clone, in place of one that is there. It gets its name once it is whole and at its commit, so a clone
        that is there never is half of one.

        :param deadline: The time it has.
        :type deadline: Deadline
        :raises IHRunnerdHostCommandError: If git fails, or the clone isn't at its commit in the end.
        """
        unfinished = f"{self._path}.unfinished"
        self._remove(unfinished, deadline)
        self._commands.do(GIT, "clone", "--quiet", self.URL, unfinished, deadline=deadline)
        self._commands.do(GIT, "-C", unfinished, "checkout", "--quiet", "--detach", self._commit, deadline=deadline)
        head = self._head(unfinished, deadline)
        if head != self._commit:
            raise IHRunnerdHostCommandError(f"{unfinished} is at {head or 'no commit'} after its checkout")
        self._remove(self._path, deadline)
        os.rename(unfinished, self._path)

    # --- Private methods ---

    def _head(self, path: str, deadline: Deadline) -> str:
        """
        :param path: A repository.
        :type path: str
        :param deadline: The time it has.
        :type deadline: Deadline
        :return: The commit that it is at. Empty if git finds no commit there.
        :rtype: str
        """
        # 128 is git's code for what it can't use: a damaged repository, or one without a commit.
        answer = self._commands.ask(GIT, "-C", path, "rev-parse", "HEAD", deadline=deadline, answers=(0, 128))
        return answer.stdout.strip() if answer.code == 0 else ""

    def _remove(self, path: str, deadline: Deadline) -> None:
        """
        :param path: A directory. It needn't be there.
        :type path: str
        :param deadline: The time it has.
        :type deadline: Deadline
        """
        # A command, since that can be ended in the middle of its work.
        if HostFiles.exists(path):
            self._commands.do(RM, "--recursive", "--force", path, deadline=deadline)
