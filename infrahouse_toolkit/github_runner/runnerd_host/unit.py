"""
A systemd unit of a runnerd host.
"""

import re
from dataclasses import dataclass
from typing import Dict, Optional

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
    def has_run(self) -> bool:
        """
        :return: Whether systemd has seen the unit run, or try to, since the host has booted, and still knows it.
        :rtype: bool
        """
        return self.active != "inactive" or self.since > 0

    @property
    def has_started(self) -> bool:
        """
        :return: Whether systemd says that the unit has started on this host, now or earlier. The command enables
            runnerd's unit once it has started it, and an image that ships runnerd has it disabled. So a unit that is
            neither disabled nor absent counts as one that has started: a masked one too, whose mask hides whether it
            was enabled. "No" isn't proof: a unit that has stopped and isn't enabled looks like a new one. That is what
            :class:`~infrahouse_toolkit.github_runner.runnerd_host.start_record.StartRecord` is for.
        :rtype: bool
        """
        return self.has_run or self.file not in ("", "disabled")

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
    #: The states that systemd 255, Ubuntu 24.04's, has for a unit and for its file. The file's is empty if there is no
    #: file.
    ACTIVE_STATES = ("active", "inactive", "activating", "deactivating", "failed", "reloading")
    FILE_STATES = (
        "enabled",
        "enabled-runtime",
        "linked",
        "linked-runtime",
        "alias",
        "masked",
        "masked-runtime",
        "static",
        "disabled",
        "indirect",
        "generated",
        "transient",
        "bad",
    )
    LOAD_STATES = ("loaded", "not-found", "bad-setting", "error", "merged", "masked", "stub")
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
        look = self._parse(answer.stdout)
        if look is None:
            raise IHRunnerdHostUnknown(
                f"can't tell the state of {self.name}: systemctl show printed {answer.stdout[:300]!r}"
            )
        return look

    # --- Private methods ---

    @classmethod
    def _parse(cls, shown: str) -> Optional[UnitLook]:
        """
        :param shown: What ``systemctl show`` printed.
        :type shown: str
        :return: What it says. None if that isn't each property once, with a value that it can have, and without
            contradictions: nothing is decided by half an answer.
        :rtype: UnitLook
        """
        rows = [line.split("=", maxsplit=1) for line in shown.splitlines()]
        is_whole = shown.endswith("\n") and all(len(row) == 2 for row in rows)
        if not is_whole or sorted(row[0] for row in rows) != sorted(cls.PROPERTIES):
            return None
        values: Dict[str, str] = dict(rows)
        active, file, since = values["ActiveState"], values["UnitFileState"], values["ActiveEnterTimestampMonotonic"]
        if not (
            active in cls.ACTIVE_STATES
            and values["LoadState"] in cls.LOAD_STATES
            and values["NeedDaemonReload"] in ("no", "yes")
            and re.fullmatch(r"[0-9]{1,19}", since)
            # Only a unit that isn't installed has no file, and so no state of it.
            and (file in cls.FILE_STATES or (file == "" and values["LoadState"] == "not-found"))
            # An active one has become so at some time.
            and (active != "active" or int(since) > 0)
        ):
            return None
        return UnitLook(
            active=active,
            file=file,
            load=values["LoadState"],
            needs_reload=values["NeedDaemonReload"] == "yes",
            since=int(since) / 1_000_000,
        )
