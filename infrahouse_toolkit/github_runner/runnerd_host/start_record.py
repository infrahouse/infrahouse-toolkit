"""
What a runnerd host remembers of runnerd's start.
"""

from infrahouse_toolkit.github_runner.runnerd_host.commands import HostCommands
from infrahouse_toolkit.github_runner.runnerd_host.deadline import Deadline
from infrahouse_toolkit.github_runner.runnerd_host.files import HostFiles
from infrahouse_toolkit.github_runner.runnerd_host.unit import SystemdUnit, UnitLook


class StartRecord:
    """
    A file that says that runnerd may have started on this host. It is written before the start is asked for, so it
    is there however the run ends then: with a start that failed, with an answer that never came, or killed. It is also
    written by a run that finds a runnerd that somebody else has started.

    systemd doesn't say it by itself. A unit that was started, wasn't enabled and has stopped looks as if it had never
    started.

    It says that nothing may make the slots again. It never says that they are there.

    :param path: The file.
    :type path: str
    :param files: Writes it.
    :type files: HostFiles
    """

    #: The start was asked for, and its unit's enabling is still to come.
    ASKED = b"runnerd's start was asked for, and its unit isn't enabled yet\n"
    #: Both are done.
    DONE = b"runnerd has started, and its unit was enabled\n"
    #: Somebody else has started it. Whether its unit is enabled is theirs.
    SEEN = b"runnerd was found to have started\n"
    MODE = 0o644

    def __init__(self, path: str, files: HostFiles) -> None:
        self._path = path
        self._files = files

    # --- Public properties ---

    @property
    def is_there(self) -> bool:
        """
        :return: Whether runnerd may have started here. Anything at that path says so, whatever is in it.
        :rtype: bool
        """
        return HostFiles.exists(self._path)

    # --- Public methods ---

    def ask(self, deadline: Deadline) -> None:
        """
        Write down that the start is about to be asked for.

        :param deadline: The time it has.
        :type deadline: Deadline
        """
        self._files.write(self._path, self.ASKED, self.MODE, deadline)

    def finish(self, deadline: Deadline) -> None:
        """
        Write down that the unit is enabled.

        :param deadline: The time it has.
        :type deadline: Deadline
        """
        self._files.write(self._path, self.DONE, self.MODE, deadline)

    def lacks_enabling(self, unit: UnitLook, deadline: Deadline) -> bool:
        """
        :param unit: What systemd says of runnerd's unit.
        :type unit: UnitLook
        :param deadline: The time it has.
        :type deadline: Deadline
        :return: Whether the unit is disabled because a run of this command that asked for its start ended before it was
            enabled. If this file doesn't say so, somebody else has started runnerd, or has disabled it: that is theirs.
        :rtype: bool
        """
        return unit.file == "disabled" and self._files.has(self._path, self.ASKED, self.MODE, deadline)

    def see(self, deadline: Deadline) -> None:
        """
        Write down that runnerd was found to have started, unless a start is written down already.

        :param deadline: The time it has.
        :type deadline: Deadline
        """
        if not self.is_there:
            self._files.write(self._path, self.SEEN, self.MODE, deadline)


class RunnerdUnit(SystemdUnit):
    """
    runnerd's unit. A look that finds that runnerd has run on this host writes that down: systemd forgets it.

    :param commands: Runs ``systemctl``.
    :type commands: HostCommands
    :param record: What the host remembers of runnerd's start.
    :type record: StartRecord
    """

    def __init__(self, commands: HostCommands, record: StartRecord) -> None:
        super().__init__("runnerd.service", commands)
        self._record = record

    # --- Public methods ---

    def look(self, deadline: Deadline) -> UnitLook:
        """
        :param deadline: The time it has.
        :type deadline: Deadline
        :return: What systemd says of the unit.
        :rtype: UnitLook
        :raises IHRunnerdHostUnknown: If it says nothing, or what isn't expected.
        """
        look = super().look(deadline)
        if look.has_run:
            self._record.see(deadline)
        return look
