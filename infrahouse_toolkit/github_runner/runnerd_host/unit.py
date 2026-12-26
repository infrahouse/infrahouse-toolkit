"""
A systemd unit of a runnerd host.
"""

from dataclasses import dataclass
from typing import Dict

from infrahouse_toolkit.github_runner.exceptions import (
    IHRunnerdHostCommandError,
    IHRunnerdHostUnknown,
)
from infrahouse_toolkit.github_runner.runnerd_host.commands import HostCommands
from infrahouse_toolkit.github_runner.runnerd_host.deadline import Deadline

SYSTEMCTL = "/usr/bin/systemctl"


@dataclass(frozen=True)
class UnitLook:
    """
    What systemd says of a unit. Of one that isn't installed, it says that it is inactive, and has no file state.
    """

    #: ``active``, ``inactive``, ``activating``, ``deactivating``, ``failed`` or ``reloading``. A unit that waits for
    #: its next automatic start, after a crash, is ``activating``.
    active: str
    #: ``enabled``, ``disabled``, ``masked`` or another state of its file. Empty if it isn't installed.
    file: str
    #: ``loaded``, or why not, such as ``not-found`` or ``masked``.
    load: str
    #: Whether its file has changed since systemd loaded it.
    needs_reload: bool
    #: When it last became active, in seconds of the monotonic clock. Zero if it never was.
    since: float

    # --- Public properties ---

    @property
    def has_started(self) -> bool:
        """
        :return: Whether the unit has started on this host, now or earlier. The command enables runnerd's unit once it
            has started it, and an image that ships runnerd has it disabled. So a unit that is neither disabled nor
            absent counts as one that has started: a masked one too, whose mask hides whether it was enabled.
        :rtype: bool
        """
        return self.active != "inactive" or self.file not in ("", "disabled")

    @property
    def is_enabled(self) -> bool:
        """
        :return: Whether it starts at the host's next boot.
        :rtype: bool
        """
        return self.file == "enabled"

    @property
    def is_masked(self) -> bool:
        """
        :return: Whether a mask keeps it from starting.
        :rtype: bool
        """
        return self.file.startswith("masked")

    @property
    def is_stopping(self) -> bool:
        """
        :return: Whether it is stopping, which takes runnerd as long as its longest job.
        :rtype: bool
        """
        return self.active == "deactivating"

    @property
    def is_up(self) -> bool:
        """
        :return: Whether it is up.
        :rtype: bool
        """
        return self.active in ("active", "reloading")


class SystemdUnit:
    """
    A unit. Nothing here restarts, reloads or stops one.

    :param name: Its name.
    :type name: str
    :param commands: Runs ``systemctl``.
    :type commands: HostCommands
    """

    #: How long one look may take, in seconds.
    LOOK_SECONDS = 30
    ACTIVE_STATES = ("active", "inactive", "activating", "deactivating", "failed", "reloading")
    PROPERTIES = ("ActiveEnterTimestampMonotonic", "ActiveState", "LoadState", "NeedDaemonReload", "UnitFileState")

    def __init__(self, name: str, commands: HostCommands) -> None:
        self.name = name
        self._commands = commands

    # --- Public methods ---

    def do(self, *words: str, deadline: Deadline) -> None:
        """
        :param words: What ``systemctl`` is to do with the unit: ``enable``, ``start`` or ``unmask``, and its options.
        :type words: str
        :param deadline: The time it has.
        :type deadline: Deadline
        :raises IHRunnerdHostCommandError: If it fails.
        """
        self._commands.do(SYSTEMCTL, *words, self.name, deadline=deadline)

    def look(self, deadline: Deadline) -> UnitLook:
        """
        :param deadline: The time it has.
        :type deadline: Deadline
        :return: What systemd says of the unit.
        :rtype: UnitLook
        :raises IHRunnerdHostUnknown: If it says nothing, or what isn't expected.
        """
        properties = ",".join(self.PROPERTIES)
        try:
            answer = self._commands.ask(
                SYSTEMCTL, "show", f"--property={properties}", self.name, deadline=deadline.within(self.LOOK_SECONDS)
            )
        except IHRunnerdHostCommandError as err:
            raise IHRunnerdHostUnknown(f"can't tell the state of {self.name}: {err}") from err
        values: Dict[str, str] = dict(line.partition("=")[::2] for line in answer.stdout.splitlines())
        since = values.get("ActiveEnterTimestampMonotonic", "")
        if not (
            values.keys() >= set(self.PROPERTIES)
            and values["ActiveState"] in self.ACTIVE_STATES
            and values["NeedDaemonReload"] in ("no", "yes")
            and values["LoadState"]
            and since.isascii()
            and since.isdigit()
            and len(since) < 20
        ):
            raise IHRunnerdHostUnknown(
                f"can't tell the state of {self.name}: systemctl show printed {answer.stdout[:300]!r}"
            )
        return UnitLook(
            active=values["ActiveState"],
            file=values["UnitFileState"],
            load=values["LoadState"],
            needs_reload=values["NeedDaemonReload"] == "yes",
            since=int(since) / 1_000_000,
        )
