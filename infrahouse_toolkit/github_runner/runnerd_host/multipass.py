"""
Multipass on a runnerd host: the snap, its daemon and the slots.
"""

import csv
import io
import os
import time
from typing import List, Optional

from infrahouse_toolkit.github_runner.exceptions import (
    IHRunnerdHostCommandError,
    IHRunnerdHostUnknown,
)
from infrahouse_toolkit.github_runner.runnerd_host.commands import HostCommands
from infrahouse_toolkit.github_runner.runnerd_host.deadline import Deadline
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

    def __init__(self, commands: HostCommands, paths: HostPaths, stop: StopSignals) -> None:
        self._commands = commands
        self._paths = paths
        self._stop = stop
        self._daemon = SystemdUnit("snap.multipass.multipassd.service", commands)

    # --- Public properties ---

    @property
    def revision(self) -> Optional[str]:
        """
        :return: The revision of the snap that the host uses. None if there is none.
        :rtype: str
        """
        try:
            return os.readlink(self._paths.multipass_revision)
        except FileNotFoundError:
            return None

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
        ready = self._ready_slots(deadline.within(self.ANSWER_SECONDS)) if self._has_client() else set()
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
        if rows and (rows[0][:1] != ["Name"] or rows[0][-1:] != ["Notes"]):
            raise IHRunnerdHostCommandError(f"{SNAP} list printed {listing[:300]!r}, which is no list of snaps")
        for row in rows[1:]:
            if row[:1] == ["multipass"]:
                return row[-1].split(",")
        return None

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

    def _has_client(self) -> bool:
        """
        :return: Whether the host has Multipass's client.
        :rtype: bool
        """
        return os.access(self._paths.multipass, os.X_OK)

    @classmethod
    def _parse(cls, listing: str) -> set:
        """
        :param listing: What ``multipass list --snapshots --format csv`` printed.
        :type listing: str
        :return: The instances that have the snapshot.
        :rtype: set
        :raises IHRunnerdHostCommandError: If it is no list of snapshots.
        """
        try:
            rows = list(csv.reader(io.StringIO(listing), strict=True))
        except csv.Error as err:
            raise IHRunnerdHostCommandError(f"it printed {listing[:300]!r}, which is no CSV: {err}") from err
        if not rows or rows[0][:2] != ["Instance", "Snapshot"]:
            raise IHRunnerdHostCommandError(f"it printed {listing[:300]!r}, which is no list of snapshots")
        return {row[0] for row in rows[1:] if row[1:2] == [cls.SNAPSHOT]}

    def _ready_slots(self, waiting: Deadline) -> set:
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
