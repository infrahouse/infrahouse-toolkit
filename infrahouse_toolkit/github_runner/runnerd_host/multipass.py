"""
Multipass on a runnerd host: the snap, its daemon and the slots.
"""

import csv
import io
import os
import re
import time
from typing import List, Optional, Set, Tuple

from infrahouse_toolkit.github_runner.exceptions import (
    IHRunnerdHostCommandError,
    IHRunnerdHostUnknown,
)
from infrahouse_toolkit.github_runner.runnerd_host.commands import HostCommands
from infrahouse_toolkit.github_runner.runnerd_host.deadline import Deadline
from infrahouse_toolkit.github_runner.runnerd_host.files import HostFiles
from infrahouse_toolkit.github_runner.runnerd_host.paths import HostPaths
from infrahouse_toolkit.github_runner.runnerd_host.unit import SystemdUnit
from infrahouse_toolkit.github_runner.slot_image.stop import StopSignals

SNAP = "/usr/bin/snap"


class Multipass:
    """
    Multipass, as the host has it.

    :param commands: Runs its client, and ``snap``.
    :type commands: HostCommands
    :param paths: Where the host has things.
    :type paths: HostPaths
    :param stop: The signals that end a wait.
    :type stop: StopSignals
    """

    #: How long the daemon may take to say which slots there are, in seconds: just after a boot, or after its own
    #: install, it doesn't at once.
    ANSWER_SECONDS = 120
    #: How long one try may take.
    TRY_SECONDS = 30
    #: How long to wait between two tries.
    POLL_SECONDS = 3
    #: How long the daemon has to have run for its answer to count. It restarts by itself right after the snap's
    #: install, and may answer before that.
    SETTLED_SECONDS = 20
    #: The snapshot that runnerd restores before a job.
    SNAPSHOT = "clean"
    #: How many slots that are missing a message names.
    NAMED = 10
    #: What ``snap list`` has of a snap.
    SNAP_COLUMNS = ["Name", "Version", "Rev", "Tracking", "Publisher", "Notes"]
    #: What ``multipass list --snapshots`` has of a snapshot.
    SNAPSHOT_COLUMNS = ["Instance", "Snapshot", "Parent", "Comment"]
    #: What Multipass takes for the name of an instance or of a snapshot.
    NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

    def __init__(self, commands: HostCommands, paths: HostPaths, stop: StopSignals) -> None:
        self._commands = commands
        self._paths = paths
        self._stop = stop
        self._daemon = SystemdUnit("snap.multipass.multipassd.service", commands)

    # --- Public properties ---

    @property
    def revision(self) -> str:
        """
        :return: The revision of the snap that the host uses.
        :rtype: str
        :raises OSError: If there is none.
        """
        return os.readlink(self._paths.multipass_revision)

    # --- Public methods ---

    def lacking(self, host: str, slots: int, deadline: Deadline) -> List[str]:
        """
        :param host: The name that the slots have before their numbers.
        :type host: str
        :param slots: How many slots there are to be.
        :type slots: int
        :param deadline: The time it has. The daemon has :attr:`ANSWER_SECONDS` of it.
        :type deadline: Deadline
        :return: The slots that the host lacks, or whose snapshot it lacks: the first :attr:`NAMED` of them. None are
            there without Multipass.
        :rtype: list
        :raises IHRunnerdHostUnknown: If Multipass doesn't say which slots there are.
        """
        # Without its client, Multipass isn't installed.
        is_installed = HostFiles.exists(self._paths.multipass)
        ready = self._ready_slots(deadline.within(self.ANSWER_SECONDS)) if is_installed else set()
        lacking: List[str] = []
        for number in range(1, slots + 1):
            if f"{host}-{number}" not in ready:
                lacking.append(f"{host}-{number}")
            if len(lacking) == self.NAMED:
                break
        return lacking

    def notes(self, deadline: Deadline) -> Optional[List[str]]:
        """
        :param deadline: The time it has.
        :type deadline: Deadline
        :return: What snapd notes of the snap, such as ``held``. None if it isn't installed.
        :rtype: list
        :raises IHRunnerdHostCommandError: If snapd doesn't say, or says what isn't expected.
        """
        # Not `snap list multipass`: that fails the same way when the snap isn't installed and when snapd doesn't
        # answer. Without any snap, this prints nothing to its stdout.
        listing = self._commands.ask(SNAP, "list", deadline=deadline).stdout
        rows = [line.split() for line in listing.splitlines()]
        found = [row for row in rows[1:] if row[:1] == ["multipass"]]
        is_whole = listing.endswith("\n") and rows[0] == self.SNAP_COLUMNS
        if listing and not (is_whole and len(found) < 2 and all(len(row) == len(rows[0]) for row in found)):
            raise IHRunnerdHostCommandError(f"{SNAP} list printed {listing[:300]!r}, which is no list of snaps")
        return found[0][-1].split(",") if found else None

    def wait_for_daemon(self, seconds: float, deadline: Deadline) -> None:
        """
        Wait until the daemon answers and is there to stay.

        :param seconds: For how long at most.
        :type seconds: float
        :param deadline: The time that is left for it.
        :type deadline: Deadline
        :raises IHRunnerdHostCommandError: If it doesn't in that time.
        """
        waiting = deadline.within(seconds)
        while True:
            try:
                unit = self._daemon.look(waiting)
                if unit.active != "active":
                    why = f"{self._daemon.name} is {unit.active}"
                elif time.monotonic() - unit.since < self.SETTLED_SECONDS:
                    # systemd's clock is this one: neither moves with the host's time.
                    why = f"it started less than {self.SETTLED_SECONDS} s ago"
                else:
                    self._commands.ask(self._paths.multipass, "list", deadline=waiting.within(self.TRY_SECONDS))
                    return
            except (IHRunnerdHostCommandError, IHRunnerdHostUnknown) as err:
                why = str(err)
            if waiting.left <= self.POLL_SECONDS:
                raise IHRunnerdHostCommandError(f"multipassd doesn't answer for {waiting.passed:.0f} s: {why}")
            self._stop.sleep(self.POLL_SECONDS)

    # --- Private methods ---

    @classmethod
    def _parse(cls, listing: str) -> Set[str]:
        """
        :param listing: What ``multipass list --snapshots --format csv`` printed: a line of titles, and one for each
            snapshot, which ends with the snapshot's comment in quotes.
        :type listing: str
        :return: The instances that have the snapshot.
        :rtype: set
        :raises IHRunnerdHostCommandError: If it is no list of snapshots, or not all of one.
        """
        try:
            rows = list(csv.reader(io.StringIO(listing), strict=True))
        except csv.Error as err:
            raise IHRunnerdHostCommandError(f"it printed {listing[:300]!r}, which is no CSV: {err}") from err
        # All of them: the titles may be cut short, and the rows with them.
        if not rows or rows[0] != cls.SNAPSHOT_COLUMNS:
            raise IHRunnerdHostCommandError(f"it printed {listing[:300]!r}, which is no list of snapshots")
        if not listing.endswith("\n"):
            raise IHRunnerdHostCommandError(f"the list that it printed is cut off after {listing[-100:]!r}")
        snapshots: Set[Tuple[str, str]] = set()
        for row in rows[1:]:
            name = (row[0], row[1]) if len(row) == len(cls.SNAPSHOT_COLUMNS) else ("", "")
            if name in snapshots or not all(map(cls.NAME.fullmatch, name)):
                raise IHRunnerdHostCommandError(f"it printed the row {','.join(row)[:100]!r}, which is no snapshot's")
            snapshots.add(name)
        return {instance for instance, snapshot in snapshots if snapshot == cls.SNAPSHOT}

    def _ready_slots(self, waiting: Deadline) -> Set[str]:
        """
        :param waiting: How long the daemon may take.
        :type waiting: Deadline
        :return: The instances that have the snapshot.
        :rtype: set
        :raises IHRunnerdHostUnknown: If it doesn't say.
        """
        while True:
            try:
                answer = self._commands.ask(
                    self._paths.multipass,
                    "list",
                    "--snapshots",
                    "--format",
                    "csv",
                    deadline=waiting.within(self.TRY_SECONDS),
                )
                return self._parse(answer.stdout)
            except IHRunnerdHostCommandError as err:
                if waiting.left <= self.POLL_SECONDS:
                    raise IHRunnerdHostUnknown(
                        f"can't tell whether this host has its slots: multipass list --snapshots fails for "
                        f"{waiting.passed:.0f} s: {err}"
                    ) from err
            self._stop.sleep(self.POLL_SECONDS)
