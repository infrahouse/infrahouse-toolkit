"""
Tests for a runnerd host's setup (SEC-94): what a run does on each kind of host, and in which order.
"""

import itertools
import json
import os
import re
import shutil
import signal
import sys
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Set, Tuple
from unittest import mock

import pytest

from infrahouse_toolkit.cli.ih_github.cmd_runnerd_host import cmd_runnerd_host
from infrahouse_toolkit.github_runner.exceptions import (
    IHRunnerdHostBusy,
    IHRunnerdHostError,
    IHRunnerdHostStepError,
)
from infrahouse_toolkit.github_runner.runnerd_host.commands import Ending, HostCommands
from infrahouse_toolkit.github_runner.runnerd_host.runnerd_host import (
    HostState,
    RunnerdHost,
)
from infrahouse_toolkit.github_runner.runnerd_host.start_record import StartRecord
from infrahouse_toolkit.github_runner.runnerd_host.tests.fake_host import (
    COMMIT,
    MULTIPASSD,
    RULES,
    RUNNERD,
    SLOT_IMAGE_KEYS,
    FakeHost,
)
from infrahouse_toolkit.github_runner.runnerd_host.unit import SystemdUnit, UnitLook
from infrahouse_toolkit.lock.system import SystemLock

#: systemd's states of a unit, and of its file. They are written out, so that one that is lost in the code is missed.
ACTIVE_STATES = ["activating", "active", "deactivating", "failed", "inactive", "reloading"]
FILE_STATES = [
    "alias", "bad", "disabled", "enabled", "enabled-runtime", "generated", "indirect", "linked", "linked-runtime",
    "masked", "masked-runtime", "static", "transient",
]  # fmt: skip
FILES = ("disabled", "enabled", "masked")
#: What the start's record can have, by the word that these tests have for it.
RECORDS = {"none": None, "asked": StartRecord.ASKED, "done": StartRecord.DONE, "seen": StartRecord.SEEN}
INSTALL = "apt-get --yes -o DPkg::Lock::Timeout=300 install git nftables qemu-utils"
#: What the packages' step does once that has failed.
MENDING = ["dpkg --configure -a", "apt-get update", INSTALL]
#: What a new host does, in this order. The order is runnerd's README's.
MAKING = [
    "snap wait system seed.loaded",
    "snap install multipass",
    "snap refresh --hold multipass",
    INSTALL,
    "git clone --quiet https://github.com/infrahouse/runnerd.git /root/runnerd.unfinished",
    f"git -C /root/runnerd.unfinished checkout --quiet --detach {COMMIT}",
    "systemctl daemon-reload",
    f"systemctl enable {RULES}",
    f"systemctl start {RULES}",
    "runnerd-check-names",
    "ih-github runner-slot-image --bucket example-pool-runnerd --region us-west-1 --config /etc/runnerd/image.json"
    " --output /var/snap/multipass/common/slot-cache/slot.qcow2 --runnerd /root/runnerd/runnerd.py --timeout 900",
    "python3 /root/runnerd/runnerd.py build --force --config /etc/runnerd/runnerd.json",
]
STARTING = [f"systemctl start --job-mode=fail {RUNNERD}", f"systemctl enable {RUNNERD}"]
#: The steps of a new host, and the seconds that each has at most.
STEPS = {
    "look at the host": 150,
    "make the directory of the host's records": 30,
    "wait for snapd": 300,
    "install the Multipass snap": 900,
    "hold the Multipass snap": 60,
    "wait for multipassd": 360,
    "install the packages": 600,
    "clone runnerd": 360,
    "install the units and the slots' firewall rules": 30,
    "load the units": 60,
    "load the slots' firewall rules": 60,
    "check Multipass's names": 600,
    "write image.json": 30,
    "make the slot image's directory": 30,
    "get the slot image": 5400,
    "write runnerd.json": 30,
    "make the slots": 2400,
    "start runnerd": 240,
}

# --- The decision ---


class Runnerd(NamedTuple):
    """What a host has of runnerd's unit: its ActiveState and its UnitFileState, and what the start's record says."""

    active: str
    #: Empty if the unit isn't installed.
    file: str
    #: One of ``RECORDS``.
    record: str

    # --- Public properties ---

    @property
    def is_news(self) -> bool:
        """
        :return: Whether systemd says that runnerd has run, and the host hasn't written that down yet.
        :rtype: bool
        """
        return self.active != "inactive" and self.record == "none"


#: Every combination there is. ``masked`` stands for the states of a file that are neither ``enabled`` nor ``disabled``:
#: see ``test_every_state_of_a_unit``. A unit that isn't installed is inactive.
RUNNERD_STATES = {
    Runnerd(active, file, record)
    for active, file in [("inactive", ""), *itertools.product(ACTIVE_STATES, FILES)]
    for record in RECORDS
}
UP = {state for state in RUNNERD_STATES if state.active in ("active", "reloading")}
#: A run of the command ended between the start and the enabling. Without its record, that is somebody else's doing.
OWED = {state for state in UP if state.file == "disabled" and state.record == "asked"}
STOPPING = {state for state in RUNNERD_STATES if state.active == "deactivating"}
#: Nothing says that runnerd has ever started.
NEW = {Runnerd("inactive", "", "none"), Runnerd("inactive", "disabled", "none")}
#: Something does: that it is about to start again or has failed, its file's state, or the record alone.
STARTED = RUNNERD_STATES - UP - STOPPING - NEW
NOT_INSTALLED = {state for state in RUNNERD_STATES if state.file == ""}
SLOTS = ["each with its snapshot", "one missing", "one without its snapshot", "Multipass fails", "no Multipass"]
LACKING = {"one missing", "one without its snapshot", "no Multipass"}
BOTH = {True, False}
#: What has the slot image's name.
IMAGES = {"nothing": None, "an image": "the image", "an empty file": ""}


class Case(NamedTuple):
    """A host, by all that the decision goes by."""

    runnerd: Runnerd
    slots: str
    clone: bool
    #: Whether the host has the directory of its records, which says that the clone is its own.
    records: bool
    #: One of ``IMAGES``.
    image: str

    # --- Public methods ---

    def prepare(self, host: FakeHost) -> None:
        """
        :param host: A new host, which becomes this one.
        :type host: FakeHost
        """
        if self.clone:
            host.clone()
        if self.records:
            os.makedirs(host.paths.records)
        if self.image != "nothing":
            host.make_image(IMAGES[self.image])
        if self.runnerd.file:
            for name in (RUNNERD, RULES):
                Path(host.paths.units, name).write_text(name)
            host.units[RUNNERD] = [self.runnerd.active, self.runnerd.file]
            host.load_units()
        if self.runnerd.record != "none":
            host.remember_a_start(RECORDS[self.runnerd.record])
        if self.runnerd not in NEW:
            host.configure()
        if self.slots != "no Multipass":
            host.give_slots(1, 2)
            if self.slots != "one missing":
                host.give_slots(3, snapshot=self.slots != "one without its snapshot")
            if self.slots == "Multipass fails":
                host.faults["multipass list"] = 2, "list failed\ncannot connect to the multipass socket"


class Row(NamedTuple):
    """A row of the decision's table: the hosts that it is for, what a run does there, and what it says."""

    runnerd: Set[Runnerd]
    slots: Set[str]
    #: ``nothing``, ``enables``, ``tries to load the rules``, ``tries to start``, ``starts``, ``writes the config and
    #: starts`` or ``makes the slots``.
    does: str
    #: The run's last line.
    says: str
    fails: bool = False
    clone: Set[bool] = BOTH
    records: Set[bool] = BOTH
    image: Set[str] = set(IMAGES)

    # --- Public methods ---

    def cases(self) -> Iterator[Case]:
        """
        :return: The hosts that it is for.
        :rtype: Iterator
        """
        return itertools.starmap(
            Case, itertools.product(self.runnerd, self.slots, self.clone, self.records, self.image)
        )


#: The hosts whose drain hasn't made its marker. With it, each of them is left alone.
TABLE = {
    "up": Row(UP - OWED, set(SLOTS), "nothing", "There is nothing to do."),
    "up, and to be enabled": Row(OWED, set(SLOTS), "enables", "runnerd is started."),
    "stopping": Row(
        STOPPING,
        set(SLOTS),
        "nothing",
        "look at the host: failed after 0 s: runnerd isn't started: it is stopping. Run this again once it has ended",
        fails=True,
    ),
    "can't tell": Row(
        NEW | STARTED,
        {"Multipass fails"},
        "nothing",
        "look at the host: failed after 117 s: can't tell whether this host has its slots: multipass list --snapshots"
        " fails for 117 s: .*/snap/bin/multipass list --snapshots --format csv exited 2: list failed \\|"
        " cannot connect to the multipass socket",
        fails=True,
    ),
    "has its slots": Row(
        NEW - NOT_INSTALLED, {"each with its snapshot"}, "writes the config and starts", "runnerd is started."
    ),
    "has slots, and no units": Row(
        NEW & NOT_INSTALLED,
        {"each with its snapshot"},
        "tries to load the rules",
        "load the slots' firewall rules: failed after 0 s, of 60 at most: .*systemctl enable runnerd-slot-rules.service"
        " exited 1: Unit runnerd-slot-rules.service does not exist. A new run goes on from this step",
        fails=True,
    ),
    "has its slots, and runnerd has started": Row(
        STARTED - NOT_INSTALLED, {"each with its snapshot"}, "starts", "runnerd is started."
    ),
    "has its slots, and had runnerd's unit": Row(
        STARTED & NOT_INSTALLED,
        {"each with its snapshot"},
        "tries to start",
        "start runnerd: failed after 0 s, of 240 at most: .*systemctl start --job-mode=fail runnerd.service exited 1:"
        " Unit runnerd.service does not exist. A new run goes on from this step",
        fails=True,
    ),
    "has lost a slot": Row(
        STARTED,
        LACKING,
        "nothing",
        "look at the host: failed after 0 s: runnerd isn't started: this host lacks (runnerd-1, runnerd-2, )?runnerd-3,"
        " or its snapshot 'clean'. runnerd has started here before, so nothing makes its slots again: replace the host",
        fails=True,
    ),
    "has too few slots from its image": Row(
        NEW,
        LACKING,
        "nothing",
        "look at the host: failed after 0 s: this host's image has runnerd, in .*/root/runnerd, but lacks (runnerd-1,"
        " runnerd-2, )?runnerd-3, or its snapshot 'clean'. An image has to have every slot that the settings ask for,"
        " or no runnerd: the host then makes its slots. Nothing was changed",
        fails=True,
        clone={True},
        records={False},
    ),
    "has to make its slots": Row(NEW, LACKING, "makes the slots", "runnerd is started.", clone={True}, records={True}),
    "has nothing yet": Row(NEW, LACKING, "makes the slots", "runnerd is started.", clone={False}),
}


@pytest.mark.parametrize("name", TABLE)
def test_decision(name: str, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """
    What a run does on each host that there can be, and what it says. First with the drain's marker: that alone decides,
    whatever the host has, and nothing is asked. systemd needn't know of any stop.
    """
    caplog.set_level("INFO")
    row = TABLE[name]
    for number, case in enumerate(row.cases()):
        root = tmp_path / str(number)
        root.mkdir()
        host = FakeHost(root)
        case.prepare(host)
        host.drain()
        before = host.tree
        assert host.try_to_run(caplog) == (False, "This host is terminating, and is left alone."), case
        assert (host.asked, host.done, host.tree) == ([], [], before), case
        host.marker.unlink()
        del before[str(host.marker)]
        file = case.runnerd.file
        starting = [f"systemctl unmask {RUNNERD}"] * (file == "masked") + STARTING[: 1 if file == "enabled" else 2]
        record = Path(host.paths.start_record)

        failed, said = host.try_to_run(caplog)

        changed = {path for path, now in host.tree.items() if before.get(path) != now}
        assert (failed, bool(re.fullmatch(row.says, said))) == (row.fails, True), (case, said)
        if row.does == "nothing":
            # But that the host writes down what systemd will have forgotten once runnerd has stopped.
            assert (host.done, changed) == ([], {str(record)} if case.runnerd.is_news else set()), case
            assert not changed or record.read_bytes() == StartRecord.SEEN, case
        elif row.does == "enables":
            assert (host.done, changed) == ([f"systemctl enable {RUNNERD}"], {str(record)}), case
        elif row.does == "tries to load the rules":
            assert (host.done, changed) == ([f"systemctl enable {RULES}"], set()), case
        elif row.does == "tries to start":
            # The record says again that the unit has to be enabled, if it was done with that.
            assert (host.done, changed - {str(record)}) == (STARTING[:1], set()), case
        elif row.does == "starts":
            # What it ran with stays, and so do the other files. The record is written if it isn't there.
            assert (host.done, changed - {str(record)}) == (starting, set()), case
        elif row.does == "writes the config and starts":
            rules = [f"systemctl enable {RULES}", f"systemctl start {RULES}"]
            assert host.done == [*rules, *STARTING], case
            assert changed - {host.paths.etc} == {host.paths.runnerd_config, str(record)}, case
            is_from_image = "slot.yaml" in Path(host.paths.runnerd_config).read_text()
            assert is_from_image == (case.image == "an image"), case
        else:
            assert host.done[-3:] == [MAKING[-1], *STARTING], case
            assert host.vms == {"runnerd-1": True, "runnerd-2": True, "runnerd-3": True}, case
        if row.does in ("enables", "starts", "writes the config and starts", "makes the slots"):
            assert host.units[RUNNERD] == [case.runnerd.active if row.does == "enables" else "active", "enabled"], case
            assert record.read_bytes() == StartRecord.DONE, case
        shutil.rmtree(root)


def test_the_table_has_each_host_once() -> None:
    """No host is in no row, or in two."""
    cases = [case for row in TABLE.values() for case in row.cases()]
    everything = itertools.product(RUNNERD_STATES, SLOTS, BOTH, BOTH, IMAGES)
    assert len(cases) == len(set(cases))
    assert set(cases) == set(itertools.starmap(Case, everything))


def test_the_states_are_the_codes() -> None:
    """The table has every state that the code knows, and each other one is refused: see ``test_looks.py``."""
    assert sorted(SystemdUnit.ACTIVE_STATES) == ACTIVE_STATES
    assert sorted(SystemdUnit.FILE_STATES) == FILE_STATES


@pytest.mark.parametrize("file", ["", *FILE_STATES])
@pytest.mark.parametrize("active", ACTIVE_STATES)
def test_every_state_of_a_unit(active: str, file: str) -> None:
    """The table has three states of a unit's file. Each other one is like a mask: runnerd counts as started."""
    unit = UnitLook(active=active, file=file, load="loaded", needs_reload=False, since=0)
    assert unit.has_started == (active != "inactive" or file not in ("", "disabled"))
    assert unit.is_enabled == (file == "enabled")
    assert unit.is_masked == (file in ("masked", "masked-runtime"))
    assert (unit.is_up, unit.is_stopping) == (active in ("active", "reloading"), active == "deactivating")


# --- The order ---


def test_a_new_host(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """It gets everything, in the order of runnerd's README, and then runnerd is started. A second run does nothing."""
    host.run()
    assert host.done == [*MAKING, *STARTING]
    assert host.units == {
        RUNNERD: ["active", "enabled"],
        RULES: ["active", "enabled"],
        MULTIPASSD: ["active", "enabled"],
    }
    assert host.snaps["multipass"] == "held"
    began = [message[: -len(": begins")] for message in caplog.messages if message.endswith(": begins")]
    assert began == list(STEPS)
    for name in STEPS:
        assert [line for line in caplog.messages if re.fullmatch(rf"{re.escape(name)}: .* \(\d+ s\)", line)], name

    host.done.clear()
    before = host.tree
    caplog.clear()
    host.run()
    assert (host.done, host.tree) == ([], before)
    assert caplog.messages == [
        "look at the host: begins",
        "look at the host: runnerd is up (0 s)",
        "There is nothing to do.",
    ]


def test_the_files_of_a_new_host(host: FakeHost) -> None:
    """They are the clone's, with their permissions."""
    host.run()
    modes = {path: oct(Path(host.root, path).stat().st_mode & 0o7777) for path in [
        "etc/runnerd", "etc/runnerd/slots.nft", "etc/runnerd/slots-bridge-name.nft",
        "etc/runnerd/slots-bridge-ports.nft", "etc/runnerd/runnerd.json", "etc/runnerd/image.json",
        "usr/local/sbin/runnerd-slot-rules", f"etc/systemd/system/{RUNNERD}", f"etc/systemd/system/{RULES}",
        "var/lib/runnerd-host", "var/lib/runnerd-host/names-checked-for-multipass",
        "var/snap/multipass/common/slot-cache",
    ]}  # fmt: skip
    directories = {"etc/runnerd", "var/lib/runnerd-host", "var/snap/multipass/common/slot-cache"}
    assert modes == {path: "0o755" if path in directories or "sbin" in path else "0o644" for path in modes}
    for path in modes:
        source = Path(host.paths.clone, "linux", os.path.basename(path))
        if source.exists():
            assert Path(host.root, path).read_bytes() == source.read_bytes()
    assert not list(host.root.rglob("*.unfinished"))


@pytest.mark.parametrize("start", [True, False])
def test_no_start(start: bool, host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """With --no-start, a run does all but the start. The next run without it goes on from there."""
    host.run(start=False)
    assert host.done == MAKING
    assert host.units[RUNNERD] == ["inactive", "disabled"]
    assert caplog.messages[-1] == "runnerd isn't started, since --no-start asks for that."
    host.done.clear()
    host.run(start=start)
    assert host.done == (STARTING if start else [])


def test_no_start_leaves_a_runnerd_alone_that_is_up(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """Its unit isn't enabled either."""
    host.finish_setup()
    host.units[RUNNERD] = ["active", "disabled"]
    assert host.try_to_run(caplog, start=False) == (False, "There is nothing to do.")
    assert host.done == []


# --- A run that fails, and the one after it ---

#: Each step that can fail, by words of its command, and the steps' commands that ran before it.
FAILING = {
    "wait for snapd": "snap wait",
    "install the Multipass snap": "snap install",
    "hold the Multipass snap": "snap refresh",
    "wait for multipassd": "multipass list",
    "install the packages": "apt-get",
    "clone runnerd": "checkout",
    "load the units": "daemon-reload",
    "load the slots' firewall rules": f"start {RULES}",
    "check Multipass's names": "runnerd-check-names",
    "get the slot image": "runner-slot-image",
    "make the slots": "runnerd.py build",
    "start runnerd": "--job-mode=fail",
}


@pytest.mark.parametrize("step", FAILING)
def test_a_step_that_fails(step: str, host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """Nothing runs after it. The next run goes on from it, and does nothing again that is done."""
    host.faults[FAILING[step]] = 3, "one\nall is lost\n"
    failed, said = host.try_to_run(caplog)
    assert failed
    assert re.fullmatch(
        rf"{re.escape(step)}: failed after \d+ s, of {STEPS[step]} at most: .*exited 3: one \| all is lost\. "
        r"A new run goes on from this step",
        said,
    ), said
    began = [message[: -len(": begins")] for message in caplog.messages if message.endswith(": begins")]
    assert began == list(STEPS)[: list(STEPS).index(step) + 1]
    # A failed install is followed by a look whether a dpkg was cut off.
    first = [done for done in host.done if FAILING[step] not in done and done != MENDING[0]]
    assert first == [done for done in [*MAKING, *STARTING] if done in first]
    assert host.units[RUNNERD] == ["inactive", "disabled"]

    host.faults.clear()
    host.done.clear()
    host.run()
    again = {"snap wait system seed.loaded", *(done for done in MAKING if "git " in done and step == "clone runnerd")}
    if step == "clone runnerd":
        # What is left of the first try.
        host.done.remove("rm --recursive --force /root/runnerd.unfinished")
    again |= {f"systemctl enable {RULES}"} if RULES in FAILING[step] else set()
    assert set(first) & set(host.done) <= again
    assert host.units[RUNNERD] == ["active", "enabled"]
    assert sorted({*first, *host.done}) == sorted([*MAKING, *STARTING])


@pytest.mark.parametrize("step", FAILING)
def test_a_step_that_runs_out_of_time(step: str, host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """It ends the run, which says which step it was, and after how long."""
    host.seconds[FAILING[step]] = 100_000
    failed, said = host.try_to_run(caplog)
    assert failed
    passed = int(re.match(rf"{re.escape(step)}: failed after (\d+) s, of {STEPS[step]} at most: ", said)[1])
    # multipassd's wait has 300 s of its step's time, and says itself that they are over.
    assert passed == STEPS[step] if step != "wait for multipassd" else 290 < passed <= 300
    assert "took too long, and was ended" in said


@pytest.mark.parametrize(
    "command",
    ["snap refresh", "daemon-reload", "apt-get", "runner-slot-image", "runnerd.py build", f"enable {RULES}"],
)
def test_a_command_that_does_nothing(command: str, host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """A step has failed whose command succeeds, but leaves the host without what it makes."""
    host.faults[command] = 0, ""
    failed, said = host.try_to_run(caplog)
    assert failed
    assert "it succeeded, but the host doesn't have what it makes" in said
    assert host.units[RUNNERD] == ["inactive", "disabled"]


def test_the_longest_run(host: FakeHost) -> None:
    """The command's page says how long a run can take."""
    from infrahouse_toolkit.cli.ih_github import (
        cmd_runnerd_host,  # pylint: disable=import-outside-toplevel
    )

    # The time that a command has to end after its own is over.
    longest = sum(STEPS.values()) + 30
    assert f"{longest} seconds" in " ".join(sys.modules[cmd_runnerd_host.callback.__module__].__doc__.split())
    plan = host.host()._plan(HostState.MISSING, start=True)  # pylint: disable=protected-access
    assert [(step.name, step.limit) for step in plan] == list(STEPS.items())[1:]


# --- What a run must not do ---


def test_never_a_restart(host: FakeHost) -> None:
    """No run restarts, reloads or stops a unit."""
    host.run()
    host.units[RUNNERD][0] = "inactive"
    host.run()
    verbs = {done.split()[1] for done in host.done if done.startswith("systemctl")}
    assert verbs == {"daemon-reload", "enable", "start"}


def test_a_stop_between_the_look_and_the_start(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """systemd refuses the start, and nothing waits for the stop's end. The unit isn't enabled."""
    host.run(start=False)
    host.faults["systemctl start --job-mode=fail"] = 1, (
        "Failed to start runnerd.service: Transaction for runnerd.service/start is destructive"
        " (runnerd.service has 'stop' job queued, but 'start' is included in transaction)."
    )
    host.done.clear()
    failed, said = host.try_to_run(caplog)
    assert failed and "has 'stop' job queued" in said
    assert host.done == STARTING[:1]


def test_the_start_looks_for_the_slots_itself(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """A slot that is gone since the run looked at the host keeps runnerd from starting."""
    host.run(start=False)
    host.before_the_last_look(lambda: host.vms.update({"runnerd-2": False}))
    host.done.clear()
    failed, said = host.try_to_run(caplog)
    assert failed
    assert said.startswith(
        "start runnerd: failed after 0 s: runnerd isn't started: this host lacks runnerd-2, or its snapshot 'clean'"
    )
    assert host.done == []


def test_a_stop_that_the_start_sees(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """A runnerd that somebody has started since the look, and that stops, isn't started."""
    host.run(start=False)

    def _stop() -> None:
        """runnerd stops."""
        host.units[RUNNERD] = ["deactivating", "enabled"]

    # The rules' unit is looked at between the two looks at runnerd's.
    host.before[f"UnitFileState {RULES}"] = _stop
    host.done.clear()
    failed, said = host.try_to_run(caplog)
    assert failed and "start runnerd: failed after 0 s: runnerd isn't started: it is stopping." in said
    assert host.done == []


def test_slots_arent_made_once_runnerd_has_started(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """Somebody has started it since the run began."""

    def _start() -> None:
        """runnerd is started, and its unit enabled."""
        host.units[RUNNERD] = ["active", "enabled"]

    host.before["runner-slot-image"] = _start
    failed, said = host.try_to_run(caplog)
    assert failed and "runnerd has started since this run began, so nothing makes its slots again" in said
    assert not [done for done in host.done if "build" in done]


@pytest.mark.parametrize("state", ["inactive", "failed", "activating"])
def test_a_start_that_comes_to_nothing(state: str, host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """The unit is enabled only if runnerd has started, and a runnerd that has ended at once is no success."""
    host.run(start=False)
    host.done.clear()
    host.faults["systemctl start --job-mode=fail"] = 0, ""
    host.before["systemctl start --job-mode=fail"] = lambda: host.units[RUNNERD].__setitem__(0, state)
    failed, said = host.try_to_run(caplog)
    assert failed and ("systemd has skipped it" if state == "inactive" else f"runnerd is {state} right after") in said
    assert host.done == (STARTING[:1] if state == "inactive" else STARTING)


def test_a_mask_is_taken_off(host: FakeHost) -> None:
    """As Puppet's own start does."""
    host.run(start=False)
    host.units[RUNNERD][1] = "masked"
    host.done.clear()
    host.run()
    assert host.done == [f"systemctl unmask {RUNNERD}", *STARTING]


# --- A start that the host has to remember ---


#: How a run can end once it has asked for the start, by what happens then: systemd's answer to a command, or a command
#: that takes too long.
ENDS = {
    "the enabling fails": (f"enable {RUNNERD}", (1, "Failed to enable unit")),
    "the enabling does nothing": (f"enable {RUNNERD}", (0, "")),
    "the enabling takes too long": (f"enable {RUNNERD}", None),
    "the start takes too long": ("--job-mode=fail", None),
}


@pytest.mark.parametrize("end", ENDS)
def test_a_start_that_systemd_forgets(end: str, host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """
    The run fails between the start and the enabling, runnerd stops, and a slot is gone. To systemd the unit looks like
    one that never started. No later run makes the slots again.
    """
    command, answer = ENDS[end]
    if answer is None:
        host.seconds[command] = 100_000
    else:
        host.faults[command] = answer
    failed, said = host.try_to_run(caplog)
    assert failed and said.startswith("start runnerd: failed after ")
    if end == "the enabling does nothing":
        assert "runnerd's unit isn't enabled after 'systemctl enable': systemd calls it disabled" in said
    assert host.units[RUNNERD][1] == "disabled"

    host.faults.clear()
    host.seconds.clear()
    host.units[RUNNERD] = ["inactive", "disabled"]
    del host.vms["runnerd-3"]
    host.done.clear()
    before = host.tree
    for _ in range(2):
        failed, said = host.try_to_run(caplog)
        assert failed and said.startswith(
            "look at the host: failed after 0 s: runnerd isn't started: this host lacks runnerd-3, or its snapshot"
            " 'clean'. runnerd has started here before, so nothing makes its slots again: replace the host"
        )
    assert (host.done, host.tree) == ([], before)

    host.give_slots(3)
    host.run()
    assert (host.done, host.units[RUNNERD]) == (STARTING, ["active", "enabled"])


@pytest.mark.parametrize("command", ["--job-mode=fail", f"enable {RUNNERD}"])
def test_a_run_that_is_killed_at_the_start(command: str, host: FakeHost) -> None:
    """The host's record of the start is there before the start is asked for, so it is there afterwards."""

    def _die() -> None:
        """Stands for SIGKILL: nothing of the run's own comes after it."""
        raise KeyboardInterrupt

    host.before[command] = _die
    with pytest.raises(KeyboardInterrupt):
        host.run()
    assert Path(host.paths.start_record).read_bytes() == StartRecord.ASKED
    del host.vms["runnerd-3"]
    host.units[RUNNERD] = ["inactive", "disabled"]
    host.done.clear()
    with pytest.raises(IHRunnerdHostStepError, match="nothing makes its slots again"):
        host.run()
    assert host.done == []


def test_a_record_that_cant_be_written(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """Without it, nothing starts: not even the mask is taken off."""
    host.run(start=False)
    host.units[RUNNERD][1] = "masked"
    host.done.clear()
    os.makedirs(f"{host.paths.start_record}.unfinished")
    failed, said = host.try_to_run(caplog)
    assert failed and said.startswith("start runnerd: failed after 0 s, of 240 at most: ")
    assert (host.done, host.units[RUNNERD]) == ([], ["inactive", "masked"])


def test_an_enabling_that_is_left(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """runnerd is up after a run that failed to enable its unit. The next run does that, and the one after it none."""
    host.faults[f"enable {RUNNERD}"] = 1, "no"
    assert host.try_to_run(caplog)[0]
    host.faults.clear()
    host.done.clear()
    assert host.try_to_run(caplog, start=False) == (False, "There is nothing to do.")
    assert host.done == []
    assert host.try_to_run(caplog) == (False, "runnerd is started.")
    assert [message for message in caplog.messages if ": begins" in message] == [
        "look at the host: begins",
        "enable runnerd's unit: begins",
    ]
    assert host.try_to_run(caplog) == (False, "There is nothing to do.")
    assert host.done == STARTING[1:]


def test_a_unit_that_somebody_disables(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """A run has enabled it. That it isn't any more is somebody's own doing, and stays."""
    host.finish_setup()
    host.units[RUNNERD] = ["active", "disabled"]
    assert host.try_to_run(caplog) == (False, "There is nothing to do.")
    assert host.done == []


def test_a_runnerd_that_somebody_else_starts(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """It is up when the last step looks. This run hasn't started it, and leaves it alone."""
    host.run(start=False)
    host.done.clear()

    def _start() -> None:
        """Start it by hand."""
        host.units[RUNNERD] = ["active", "disabled"]

    host.before[f"UnitFileState {RULES}"] = _start
    assert host.try_to_run(caplog) == (False, "runnerd is started.")
    assert (host.done, host.units[RUNNERD]) == ([], ["active", "disabled"])
    assert Path(host.paths.start_record).read_bytes() == StartRecord.SEEN


#: What a run can see of a runnerd that somebody else has started, and how the run then ends.
SIGHTINGS = {
    "up": ("active", (False, "There is nothing to do.")),
    "reloading": ("reloading", (False, "There is nothing to do.")),
    "stopping": ("deactivating", (True, "it is stopping. Run this again once it has ended")),
    "crashed": ("activating", (True, "nothing makes its slots again: replace the host")),
    "failed": ("failed", (True, "nothing makes its slots again: replace the host")),
}


@pytest.mark.parametrize("start", [True, False])
@pytest.mark.parametrize("sight", SIGHTINGS)
def test_a_start_that_a_run_has_seen(sight: str, start: bool, host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """
    Somebody starts runnerd on a host that has its slots, and hasn't started it. A run sees that, and leaves runnerd as
    it is. Once runnerd has stopped, systemd has forgotten its start, and the host hasn't: a slot that is gone then
    isn't made again.
    """
    host.run(start=False)
    active, (fails, says) = SIGHTINGS[sight]
    host.units[RUNNERD] = [active, "disabled"]
    if active in ("activating", "failed"):
        del host.vms["runnerd-3"]
    host.done.clear()
    trees = [host.tree]
    for _ in range(2):
        failed, said = host.try_to_run(caplog, start=start)
        assert (failed, said.endswith(says)) == (fails, True), said
        assert (host.done, host.units[RUNNERD]) == ([], [active, "disabled"])
        trees.append(host.tree)
    before, seen, again = trees
    assert {path for path, now in seen.items() if before.get(path) != now} == {host.paths.start_record}
    # The second run has found it written down.
    assert again == seen

    host.units[RUNNERD] = ["inactive", "disabled"]
    host.vms.pop("runnerd-3", None)
    failed, said = host.try_to_run(caplog)
    assert failed and "this host lacks runnerd-3" in said and "nothing makes its slots again: replace the host" in said
    assert (host.done, host.tree) == ([], seen)

    host.give_slots(3)
    host.run()
    assert (host.done, host.units[RUNNERD]) == (STARTING, ["active", "enabled"])
    assert Path(host.paths.start_record).read_bytes() == StartRecord.DONE


@pytest.mark.parametrize("command", ["runner-slot-image", f"UnitFileState {RULES}"])
def test_a_start_that_a_later_step_sees(command: str, host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """Somebody starts runnerd while the run makes the slots, or just before the last step. That is written down too."""
    if command != "runner-slot-image":
        host.run(start=False)
    host.before[command] = lambda: host.units.update({RUNNERD: ["active", "disabled"]})
    host.try_to_run(caplog)
    assert host.units[RUNNERD] == ["active", "disabled"]
    host.units[RUNNERD] = ["inactive", "disabled"]
    host.vms.pop("runnerd-3", None)
    host.done.clear()
    failed, said = host.try_to_run(caplog)
    assert failed and "nothing makes its slots again" in said
    assert host.done == []


def test_a_sight_that_cant_be_written_down(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """The run says so: the next one could take the host for a new one. runnerd is left alone."""
    host.run(start=False)
    host.units[RUNNERD] = ["active", "disabled"]
    os.makedirs(f"{host.paths.start_record}.unfinished")
    host.done.clear()
    failed, said = host.try_to_run(caplog)
    assert failed and re.match(r"look at the host: failed after 0 s, of 150 at most: .*start\.unfinished", said)
    assert (host.done, host.units[RUNNERD]) == ([], ["active", "disabled"])


def test_a_sight_with_wrong_settings(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """They keep nobody from remembering the start."""
    host.run(start=False)
    host.units[RUNNERD] = ["active", "disabled"]
    organization = host.settings.pop("github_org_name")
    failed, said = host.try_to_run(caplog)
    assert failed and "it has no github_org_name" in said
    host.settings["github_org_name"] = organization
    host.units[RUNNERD] = ["inactive", "disabled"]
    del host.vms["runnerd-3"]
    host.done.clear()
    assert host.try_to_run(caplog)[0]
    assert host.done == []


def test_a_mask_is_no_start(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """While runnerd's unit is masked, nobody can tell. That isn't written down: without the mask the host is new."""
    host.run(start=False)
    host.units[RUNNERD] = ["inactive", "masked"]
    del host.vms["runnerd-3"]
    host.done.clear()
    assert host.try_to_run(caplog)[0]
    assert (host.done, Path(host.paths.start_record).exists()) == ([], False)
    host.units[RUNNERD] = ["inactive", "disabled"]
    host.run()
    assert host.vms["runnerd-3"]


def test_a_runnerd_that_comes_up_by_itself(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """An earlier run asked for its start. It is up only when the last step looks, which then enables its unit."""
    host.run(start=False)
    host.done.clear()
    host.remember_a_start(StartRecord.ASKED)
    host.units[RUNNERD] = ["activating", "disabled"]

    def _come_up() -> None:
        """Come up after systemd was asked, while the first look goes on."""
        host.units[RUNNERD] = ["active", "disabled"]

    host.before["multipass list --snapshots"] = _come_up
    assert host.try_to_run(caplog) == (False, "runnerd is started.")
    assert (host.done, host.units[RUNNERD]) == (STARTING[1:], ["active", "enabled"])
    assert Path(host.paths.start_record).read_bytes() == StartRecord.DONE


def test_slots_are_made_again_after_no_start(host: FakeHost) -> None:
    """A run with --no-start writes no record: runnerd hasn't started, and a slot that is lost comes back."""
    host.run(start=False)
    assert not Path(host.paths.start_record).exists()
    del host.vms["runnerd-3"]
    host.done.clear()
    host.run()
    assert host.done == [MAKING[0], MAKING[-1], *STARTING]


@pytest.mark.parametrize("shipped", [False, True])
def test_what_runnerd_ran_with_stays(shipped: bool, host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """Once runnerd has started, other settings change no file, no slot and no unit, though it is stopped."""
    if shipped:
        host.ship()
    host.finish_setup()
    host.units[RUNNERD][0] = "inactive"
    host.settings.update(labels=["other"], slot_vcpus=4, packages=[], runner_prefix="i-1", runnerd_commit="f" * 40)
    before, vms = host.tree, dict(host.vms)
    assert host.try_to_run(caplog, start=False)[0] is False
    assert host.done == []
    host.run()
    assert host.done == STARTING[:1]
    assert (host.tree, host.vms) == (before, vms)
    assert host.units[RUNNERD] == ["active", "enabled"]


# --- The slots that runnerd has ---

#: The settings that name the slots, and other values for them. The host has three, runnerd-1 to runnerd-3.
OTHER_SLOTS = {
    "fewer": {"slots": 2},
    "more": {"slots": 4},
    "another name": {"slot_host": "other"},
    "both": {"slot_host": "other", "slots": 1},
}


@pytest.fixture(name="ran", params=["made", "shipped"])
def _ran(request: pytest.FixtureRequest, host: FakeHost) -> FakeHost:
    """
    :param request: Says where the host's slots are from.
    :param host: A new host.
    :return: It, once runnerd has run with three slots and has stopped.
    """
    if request.param == "shipped":
        host.ship()
    host.finish_setup()
    host.units[RUNNERD][0] = "inactive"
    return host


@pytest.mark.parametrize("change", OTHER_SLOTS)
def test_other_slots_in_the_settings(change: str, ran: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """runnerd runs with the config that it has: every slot of that one has to be there, and no other."""
    ran.settings.update(OTHER_SLOTS[change])
    before = ran.tree
    del ran.vms["runnerd-3"]
    failed, said = ran.try_to_run(caplog)
    assert failed and "this host lacks runnerd-3, or its snapshot 'clean'. runnerd has started here before" in said
    assert (ran.done, ran.tree) == ([], before)
    ran.vms["runnerd-3"] = True
    assert ran.try_to_run(caplog) == (False, "runnerd is started.")
    assert (ran.done, ran.tree) == (STARTING[:1], before)


@pytest.mark.parametrize("change", OTHER_SLOTS)
def test_a_slot_that_goes_between_the_looks(change: str, ran: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """The last step goes by runnerd's config too."""
    ran.settings.update(OTHER_SLOTS[change])
    ran.before_the_last_look(lambda: ran.vms.pop("runnerd-3"))
    failed, said = ran.try_to_run(caplog)
    assert failed and said.startswith(
        "start runnerd: failed after 0 s: runnerd isn't started: this host lacks runnerd-3"
    )
    assert (ran.done, ran.units[RUNNERD]) == ([], ["inactive", "enabled"])


@pytest.mark.parametrize("shipped", [False, True])
def test_other_slots_before_the_first_start(shipped: bool, host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """Until runnerd has started, the settings decide, and its config follows them."""
    if shipped:
        host.ship()
    host.run(start=False)
    host.done.clear()
    host.settings["slots"] = 2
    del host.vms["runnerd-3"]
    assert host.try_to_run(caplog) == (False, "runnerd is started.")
    assert host.done == STARTING
    assert json.loads(Path(host.paths.runnerd_config).read_text())["slots"] == 2


@pytest.mark.parametrize("shipped", [False, True])
def test_a_config_that_is_larger_than_the_settings(
    shipped: bool, host: FakeHost, caplog: pytest.LogCaptureFixture
) -> None:
    """Many labels that aren't ASCII make one of more than a megabyte. The run that has written it can read it, and so
    can a later one."""
    if shipped:
        host.ship()
    host.settings["labels"] = [f"{chr(0xE9) * 32}{number}" for number in range(5300)]
    host.run()
    assert host.done[-2:] == STARTING
    config = Path(host.paths.runnerd_config).read_bytes()
    assert len(config) > 1024 * 1024
    assert json.loads(config)["labels"] == host.settings["labels"]
    host.units[RUNNERD][0] = "inactive"
    host.done.clear()
    assert host.try_to_run(caplog) == (False, "runnerd is started.")
    assert host.done == STARTING[:1]


#: What can be in the place of runnerd's config that doesn't say which slots runnerd has.
NO_SLOTS = {
    "nothing": None,
    "an empty file": "",
    "half of it": '{"host": "runnerd", "slots": 3',
    "a list": "[]",
    "no name": '{"slots": 3}',
    "no number": '{"host": "runnerd"}',
    "a wrong name": '{"host": "a b", "slots": 3}',
    "a wrong number": '{"host": "runnerd", "slots": 0}',
    "a number that is text": '{"host": "runnerd", "slots": "3"}',
    "a number that is true": '{"host": "runnerd", "slots": true}',
    "bytes that are no text": b"\xff",
    "too many levels": "[" * 100_000,
    "too much": " " * 5 * 1024 * 1024,
}


@pytest.mark.parametrize("instead", NO_SLOTS)
@pytest.mark.parametrize("at_the_last_look", [False, True])
def test_a_config_that_says_nothing(
    at_the_last_look: bool, instead: str, ran: FakeHost, caplog: pytest.LogCaptureFixture
) -> None:
    """Without the slots that runnerd has, nobody can tell whether they are all there. Nothing starts, and no other
    config is written."""
    path, content = Path(ran.paths.runnerd_config), NO_SLOTS[instead]

    def _replace() -> None:
        """Put that in the config's place."""
        path.unlink()
        if content is not None:
            path.write_bytes(content if isinstance(content, bytes) else content.encode())

    if at_the_last_look:
        # That step looks at runnerd's unit first.
        ran.before["multipass list --snapshots"] = _replace
    else:
        _replace()
    failed, said = ran.try_to_run(caplog)
    assert failed and "can't tell which slots runnerd has here: " in said and "runnerd.json" in said
    assert said.startswith("start runnerd: " if at_the_last_look else "look at the host: ")
    assert ran.done == []
    assert (path.read_bytes() if path.exists() else None) == (
        content if content is None or isinstance(content, bytes) else content.encode()
    )


# --- An answer that says nothing ---

SHOWN = (
    "ActiveEnterTimestampMonotonic=0\nActiveState=inactive\nLoadState=loaded\nNeedDaemonReload=no\n"
    "UnitFileState=disabled\n"
)
HEADER = "Instance,Snapshot,Parent,Comment\n"
SNAPSHOTS = HEADER + 'runnerd-1,clean,,""\nrunnerd-2,clean,,""\n'
UNCLEAR = {
    "a row without its last columns": ("multipass list --snapshots", SNAPSHOTS + "runnerd-3,clean\n"),
    "a row with a name alone": ("multipass list --snapshots", SNAPSHOTS + "runnerd-3\n"),
    "a list that is cut off": ("multipass list --snapshots", SNAPSHOTS + 'runnerd-3,clean,,""'),
    "a list of nothing": ("multipass list --snapshots", ""),
    "titles that are cut short": ("multipass list --snapshots", "Instance,Snapshot\n"),
    "a list without its last columns": (
        "multipass list --snapshots",
        "Instance,Snapshot\n" + "".join(f"runnerd-{number},clean\n" for number in (1, 2, 3)),
    ),
    "a file state without its value": (f"UnitFileState {RUNNERD}", SHOWN.replace("=disabled", "")),
    "a file state that is empty": (f"UnitFileState {RUNNERD}", SHOWN.replace("=disabled", "=")),
    "a file state twice": (f"UnitFileState {RUNNERD}", SHOWN + "UnitFileState=enabled\n"),
    "half of systemd's answer": (f"UnitFileState {RUNNERD}", SHOWN[: SHOWN.index("UnitFileState")]),
    "a state that is unknown": (f"UnitFileState {RUNNERD}", SHOWN.replace("=inactive", "=maintenance")),
}


@pytest.mark.parametrize("has_slots", [False, True])
@pytest.mark.parametrize("answer", UNCLEAR)
def test_an_answer_that_says_nothing(
    answer: str, has_slots: bool, host: FakeHost, caplog: pytest.LogCaptureFixture
) -> None:
    """Neither a build nor a start, nor anything else, comes of it."""
    if has_slots:
        host.run(start=False)
        host.done.clear()
    else:
        host.install_multipass()
    words, printed = UNCLEAR[answer]
    host.faults[words] = 0, printed
    before = host.tree
    failed, said = host.try_to_run(caplog)
    assert failed and "look at the host: failed after " in said and "can't tell " in said
    assert (host.done, host.tree) == ([], before)


@pytest.mark.parametrize("answer", UNCLEAR)
def test_an_answer_that_says_nothing_to_the_start(
    answer: str, host: FakeHost, caplog: pytest.LogCaptureFixture
) -> None:
    """The last step's own looks are read as strictly."""
    host.run(start=False)
    host.done.clear()
    words, printed = UNCLEAR[answer]
    host.before[f"UnitFileState {RULES}"] = lambda: host.faults.update({words: (0, printed)})
    failed, said = host.try_to_run(caplog)
    assert failed and "start runnerd: failed after " in said and "can't tell " in said
    assert (host.done, host.units[RUNNERD]) == ([], ["inactive", "disabled"])


# --- The kinds of host ---


def test_shipped_slots(host: FakeHost) -> None:
    """Nothing is installed, cloned, checked, downloaded or built, and the five keys aren't needed."""
    host.ship()
    for key in SLOT_IMAGE_KEYS:
        del host.settings[key]
    before = host.tree
    host.run()
    assert host.done == STARTING
    changed = {path for path, now in host.tree.items() if before.get(path) != now}
    assert changed == {host.paths.etc, host.paths.runnerd_config, host.paths.start_record}
    assert "slot.yaml" not in Path(host.paths.runnerd_config).read_text()


@pytest.mark.parametrize("instead", ["an empty file", "a directory", "a named pipe", "a link to nothing"])
def test_shipped_slots_beside_what_is_no_image(instead: str, host: FakeHost) -> None:
    """Something has the slot image's name on a host whose slots came with its image. It stays what it is, and so does
    the host: it needs none of the five keys, and its older runnerd gets a config without an image."""
    host.ship()
    for key in SLOT_IMAGE_KEYS:
        del host.settings[key]
    image = Path(host.paths.image)
    image.parent.mkdir(parents=True)
    {
        "an empty file": image.touch,
        "a directory": image.mkdir,
        "a named pipe": partial(os.mkfifo, image),
        "a link to nothing": partial(image.symlink_to, "nowhere"),
    }[instead]()
    before = host.tree
    host.run()
    assert host.done == STARTING
    changed = {path for path, now in host.tree.items() if before.get(path) != now}
    assert changed == {host.paths.etc, host.paths.runnerd_config, host.paths.start_record}
    assert not {"image", "disk"} & set(json.loads(Path(host.paths.runnerd_config).read_text()))


def test_the_five_keys(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """A host that makes its slots needs them, and so does one that has made them. Nothing is changed without them."""
    settings = dict(host.settings)
    for key in SLOT_IMAGE_KEYS:
        del host.settings[key]
    before = host.tree
    failed, said = host.try_to_run(caplog)
    assert failed and all(f"it has no {key}" in said for key in SLOT_IMAGE_KEYS)
    assert (host.done, host.tree) == ([], before)

    slim, host.settings = host.settings, settings
    host.run(start=False)
    host.settings = slim
    failed, said = host.try_to_run(caplog)
    assert failed and "it has no slot_disk_gb" in said


def test_every_wrong_setting_is_named(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """Those that each host needs, and those of a host that makes its slots, in one message."""
    del host.settings["github_app_id"], host.settings["slot_image_bucket"]
    host.settings["apt_repositories"] = [{"name": "example"}]
    before = host.tree
    failed, said = host.try_to_run(caplog)
    assert failed
    for problem in ("it has no github_app_id", "it has no slot_image_bucket", "apt_repositories[0] has no url"):
        assert problem in said
    assert (host.done, host.tree) == ([], before)

    host.ship()
    failed, said = host.try_to_run(caplog)
    assert failed and said.endswith("host.json is wrong, and nothing was set up: it has no github_app_id.")
    assert host.done == []


@pytest.mark.parametrize("key", ["slots", "slot_host", "terminating_marker"])
def test_a_setting_that_the_look_needs(key: str, host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """Without it nothing is asked. The message names the others that are wrong for every host too."""
    del host.settings[key], host.settings["github_app_id"]
    failed, said = host.try_to_run(caplog)
    assert failed and f"it has no {key}" in said and "it has no github_app_id" in said
    assert (host.asked, host.done) == ([], [])


#: How a look at a host with its slots can fail, by what makes it fail, and what it says then.
FAILED_LOOKS: Dict[str, Tuple[Callable[[FakeHost], object], str]] = {
    "runnerd stops": (
        lambda host: host.units.update({RUNNERD: ["deactivating", "enabled"]}),
        "runnerd isn't started: it is stopping. Run this again once it has ended",
    ),
    "systemd fails": (
        lambda host: host.faults.update({f"UnitFileState {RUNNERD}": (1, "no bus")}),
        "can't tell the state of runnerd.service: .* exited 1: no bus",
    ),
    "half of systemd's answer": (
        lambda host: host.faults.update({f"UnitFileState {RUNNERD}": (0, "ActiveState=deactivating\n")}),
        "can't tell the state of runnerd.service: systemctl show printed 'ActiveState=deactivating",
    ),
    "Multipass fails": (
        lambda host: host.faults.update({"multipass list": (2, "no socket")}),
        "can't tell whether this host has its slots: .* exited 2: no socket",
    ),
    "a slot is lost": (
        lambda host: (host.remember_a_start(), host.vms.pop("runnerd-3")),
        "this host lacks runnerd-3, .* nothing makes its slots again: replace the host",
    ),
    "no config of runnerd's": (
        lambda host: (host.remember_a_start(), os.unlink(host.paths.runnerd_config)),
        "can't tell which slots runnerd has here: ",
    ),
    "a record that can't be written": (
        lambda host: (
            host.units.update({RUNNERD: ["active", "disabled"]}),
            os.makedirs(f"{host.paths.start_record}.unfinished"),
        ),
        "runnerd-host.start.unfinished",
    ),
}


@pytest.mark.parametrize("has_all_keys", [True, False])
@pytest.mark.parametrize("failure", FAILED_LOOKS)
def test_a_look_that_fails(failure: str, has_all_keys: bool, host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """The run's last line always says why. If settings are wrong too that every host needs, it names them besides."""
    host.run(start=False)
    host.done.clear()
    happens, says = FAILED_LOOKS[failure]
    happens(host)
    if not has_all_keys:
        del host.settings["github_app_id"], host.settings["slot_image_bucket"]
        host.settings["slot_vcpus"] = 0
    failed, said = host.try_to_run(caplog)
    assert failed and re.match(rf"look at the host: failed after \d+ s.*: .*{says}", said), said
    assert ("The settings file host.json is wrong" in said) != has_all_keys
    if not has_all_keys:
        assert "nothing was set up: it has no github_app_id; slot_vcpus must be " in said
    assert "slot_image_bucket" not in said
    assert said.count(re.search(says, said)[0]) == 1
    assert host.done == []


def test_wrong_settings_on_a_host_that_is_refused(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """What its image lacks is in the last line beside them."""
    host.ship(slots=2)
    del host.settings["github_app_id"]
    failed, said = host.try_to_run(caplog)
    assert failed and "this host's image has runnerd" in said and "lacks runnerd-3" in said
    assert "it has no github_app_id" in said


def test_a_new_commit(host: FakeHost) -> None:
    """It reaches new hosts only: one that has its slots keeps its runnerd, also through a stop and a start."""
    host.finish_setup()
    host.settings["runnerd_commit"] = "f" * 40
    before = host.tree
    host.run()
    host.units[RUNNERD][0] = "inactive"
    host.run()
    assert host.done == STARTING[:1]
    assert host.tree == before


def test_a_new_commit_on_a_host_without_its_slots(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """A run that failed is followed by one with another commit: the clone is made anew, and what comes from it."""
    host.faults["runnerd.py build"] = 1, "no"
    assert host.try_to_run(caplog)[0]
    host.faults.clear()
    host.done.clear()
    host.settings["runnerd_commit"] = "a" * 40
    host.run()
    assert Path(host.paths.clone, ".git/HEAD").read_text() == "a" * 40
    assert [done for done in host.done if "clone" in done]


def test_a_new_revision_of_multipass(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """The names are checked again for a Multipass that they weren't checked for."""
    host.faults["runner-slot-image"] = 1, "no"
    assert host.try_to_run(caplog)[0]
    host.done.clear()
    assert host.try_to_run(caplog)[0]
    assert "runnerd-check-names" not in host.done
    os.remove(host.paths.multipass_revision)
    os.symlink("15320", host.paths.multipass_revision)
    assert host.try_to_run(caplog)[0]
    assert "runnerd-check-names" in host.done


@pytest.mark.parametrize("newer", ["image_config", "base_yaml", "script"])
def test_an_image_older_than_what_it_is_made_from(newer: str, host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """The host gets another one."""
    host.faults["runnerd.py build"] = 1, "no"
    assert host.try_to_run(caplog)[0]
    host.done.clear()
    assert host.try_to_run(caplog)[0]
    assert not [done for done in host.done if "runner-slot-image" in done]
    os.utime(getattr(host.paths, newer), (2_000_000_000, 2_000_000_000))
    host.before["runner-slot-image"] = lambda: os.utime(getattr(host.paths, newer), (1, 1))
    assert host.try_to_run(caplog)[0]
    assert [done for done in host.done if "runner-slot-image" in done]


@pytest.mark.parametrize("instead", ["an empty file", "a named pipe", "a link to nothing"])
def test_what_is_no_image(instead: str, host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """Something else has the image's name, and is newer than all that the image is made from. It is replaced."""
    host.faults["runnerd.py build"] = 1, "no"
    assert host.try_to_run(caplog)[0]
    host.faults.clear()
    host.done.clear()
    image = Path(host.paths.image)
    image.unlink()
    if instead == "an empty file":
        image.touch()
        os.utime(image, (2_000_000_000, 2_000_000_000))
    elif instead == "a named pipe":
        os.mkfifo(image)
    else:
        image.symlink_to("nowhere")
    host.run()
    assert [done.split()[1] for done in host.done if "image" in done or "build" in done] == [
        "runner-slot-image",
        "/root/runnerd/runnerd.py",
    ]
    assert image.read_text() == "the image"
    assert host.units[RUNNERD] == ["active", "enabled"]


def test_a_directory_in_the_place_of_the_image(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """No file can replace it, so the run says so. It builds nothing. Once it is gone, the next run goes on."""
    os.makedirs(host.paths.image)
    failed, said = host.try_to_run(caplog)
    assert failed and re.match(
        r"get the slot image: failed after 0 s, of 5400 at most: .*slot\.qcow2 is a directory, where the slot image has"
        r" to be\. Remove it\. A new run goes on from this step",
        said,
    )
    assert not [done for done in host.done if "image" in done or "build" in done]
    os.rmdir(host.paths.image)
    host.run()
    assert host.units[RUNNERD] == ["active", "enabled"]


def test_a_changed_file_of_the_clone(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """A run after one that failed installs it again, and loads the unit again."""
    host.faults["runnerd.py build"] = 1, "no"
    assert host.try_to_run(caplog)[0]
    host.faults.clear()
    host.done.clear()
    Path(host.paths.units, RUNNERD).write_text("somebody's")
    host.run()
    assert Path(host.paths.units, RUNNERD).read_text() == "runnerd's unit"
    assert "systemctl daemon-reload" in host.done


# --- Packages ---


def test_old_lists_of_packages(host: FakeHost) -> None:
    """An install that fails is tried again with new lists."""

    def _fail_once() -> None:
        """The first install fails, and the second one doesn't."""
        host.faults["install git"] = 100, "E: Unable to locate package qemu-utils"
        host.before["apt-get update"] = host.faults.clear

    host.before["install git"] = _fail_once
    host.run()
    assert host.done[3:7] == [INSTALL, *MENDING]


@pytest.mark.parametrize("packages", [{"git"}, {"git", "nftables", "qemu-utils"}])
def test_a_dpkg_that_was_cut_off(packages: Set[str], host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """
    Every apt-get on the host refuses to work after it, Puppet's too. The packages' step finishes it, also when each of
    its own packages is installed: dpkg does more once they are.
    """
    host.packages = packages
    host.begin_dpkg()
    assert host.try_to_run(caplog) == (False, "runnerd is started.")
    assert host.done[3:7] == [INSTALL, *MENDING]
    assert not os.listdir(host.paths.dpkg_journal)
    assert host.packages >= {"git", "nftables", "qemu-utils"}


def test_a_dpkg_that_cant_be_finished(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """It refuses a package of which it has a half only, and does the rest. The install then gets that package."""
    host.begin_dpkg()

    def _half() -> None:
        """dpkg fails at one package, and has done the rest."""
        for entry in Path(host.paths.dpkg_journal).iterdir():
            entry.unlink()

    host.before["dpkg --configure"] = _half
    host.faults["dpkg --configure"] = 1, "dpkg: error processing package nftables (--configure)"
    assert host.try_to_run(caplog) == (False, "runnerd is started.")
    assert host.done[3:7] == [INSTALL, *MENDING]
    assert "dpkg --configure -a exited 1: dpkg: error processing package nftables (--configure)" in caplog.text


def test_a_dpkg_that_takes_too_long(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """The step's time is over then, and nothing else runs. The last line says what took it."""
    host.begin_dpkg()
    host.seconds["dpkg --configure"] = 100_000
    failed, said = host.try_to_run(caplog)
    assert failed and said.startswith("install the packages: failed after 600 s"), said
    assert "/usr/bin/dpkg --configure -a took too long, and was ended" in said
    assert host.done[3:] == [INSTALL, MENDING[0]]


@pytest.mark.parametrize("is_before", [True, False])
def test_somebody_elses_dpkg(is_before: bool, host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """While one is at work, its journal has entries too. The look waits for its end, and then finds nothing left."""

    def _begin() -> None:
        """Have it begin."""
        host.is_dpkg_at_work = True
        host.begin_dpkg()

    if is_before:
        host.packages = {"git", "nftables", "qemu-utils"}
        _begin()
    else:
        # Just before the first question after the install.
        host.before["apt-get --yes"] = lambda: host.before.update({"dpkg-query": _begin})
    assert host.try_to_run(caplog) == (False, "runnerd is started.")
    assert [done for done in host.done if "apt-get" in done or "dpkg" in done] == ([] if is_before else [INSTALL])
    assert host.asked.count("apt-get -o DPkg::Lock::Timeout=300 check") == 1


def test_apt_isnt_asked_without_need(host: FakeHost) -> None:
    """If dpkg has left nothing, no look waits for apt's lock."""
    host.run()
    assert not [asked for asked in host.asked if "apt-get" in asked]


@pytest.mark.parametrize("answer", [(1, "no"), (127, "not found")])
def test_apt_doesnt_say(answer: Tuple[int, str], host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """100 is apt-get's code for a refusal. Any other isn't an answer, and the step fails."""
    host.packages = {"git", "nftables", "qemu-utils"}
    host.begin_dpkg()
    host.faults["check"] = answer
    failed, said = host.try_to_run(caplog)
    assert failed and re.match(rf"install the packages: failed .*check exited {answer[0]}: {answer[1]}", said), said
    assert not [done for done in host.done if "apt-get" in done or "dpkg" in done]


def test_dpkg_isnt_cut_off(host: FakeHost) -> None:
    """
    When the run is ended, apt-get gets SIGINT, on which it lets its dpkg finish. dpkg itself would die of that, so it
    gets a while only. Every other command is ended at once.
    """
    host.begin_dpkg()
    host.run()
    assert host.endings.pop(INSTALL) == Ending(60, signal.SIGINT)
    assert host.endings.pop(MENDING[0]) == Ending(60)
    assert set(host.endings.values()) == {Ending()}


def test_needrestart_is_suspended(host: FakeHost) -> None:
    """Otherwise it would restart multipassd after an install."""
    host.begin_dpkg()
    host.run()
    environments = [
        given for argv, given in host.environments.items() if "apt-get" in argv[0] or "dpkg" == argv[0][-4:]
    ]
    assert environments == [{"DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_SUSPEND": "1"}] * 3


# --- A host that is terminating ---


def test_a_drain_that_begins_during_the_last_look(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """The marker alone keeps runnerd from starting: no stop is under way that systemd could refuse the start for."""
    host.run(start=False)
    host.done.clear()
    before = host.tree
    host.before_the_last_look(host.drain)
    assert host.try_to_run(caplog) == (False, "This host is terminating, and is left alone.")
    assert (host.done, host.units[RUNNERD]) == ([], ["inactive", "disabled"])
    host.marker.unlink()
    assert {path: now for path, now in host.tree.items() if path in before} == before
    assert not Path(host.paths.start_record).exists()


def test_a_drain_that_begins_during_the_unmask(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """Nothing comes after it."""
    host.run(start=False)
    host.done.clear()
    host.units[RUNNERD][1] = "masked"
    host.before["unmask"] = host.drain
    assert host.try_to_run(caplog) == (False, "This host is terminating, and is left alone.")
    assert (host.done, host.units[RUNNERD]) == ([f"systemctl unmask {RUNNERD}"], ["inactive", "disabled"])


def test_a_marker_that_cant_be_looked_for(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """The run doesn't take that for "no marker"."""
    host.marker.parent.touch()
    failed, said = host.try_to_run(caplog)
    assert failed and "can't tell whether this host is terminating: " in said
    assert (host.asked, host.done) == ([], [])


@pytest.mark.parametrize("command", ["snap install", "runnerd.py build", "--job-mode=fail"])
@pytest.mark.parametrize("code", [0, 1])
def test_a_drain_that_begins_during_the_run(
    code: int, command: str, host: FakeHost, caplog: pytest.LogCaptureFixture
) -> None:
    """The step that is under way is the last one, however it ends, and the run doesn't fail."""

    host.before[command] = host.drain
    if code:
        host.faults[command] = code, "no"
    host.run()
    assert command in host.done[-1] or host.done[-1] == STARTING[-1]
    if code or command != "--job-mode=fail":
        assert "This host is terminating, and is left alone." in caplog.messages[-1]


# --- The steps that write files ---

#: Those, and the file that each one makes last. A directory is there also if its step ends too late.
WRITING = {
    "make the directory of the host's records": None,
    "install the units and the slots' firewall rules": "rules_loader",
    "write image.json": "image_config",
    "make the slot image's directory": None,
    "write runnerd.json": "runnerd_config",
    "start runnerd": "start_record",
}


class SlowDisk:
    """
    Has something happen in the first write of one step.

    :param step: The step.
    :type step: str
    :param happens: Makes it happen.
    :type happens: Callable
    :param caplog: The log, which says which step is under way.
    :type caplog: pytest.LogCaptureFixture
    """

    def __init__(self, step: str, happens: Callable[[], object], caplog: pytest.LogCaptureFixture) -> None:
        self._step = step
        self._happens = happens
        self._caplog = caplog

    # --- Public methods ---

    def patch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """
        :param monkeypatch: Puts this in the place of the system's functions.
        :type monkeypatch: pytest.MonkeyPatch
        """
        for name in ("fsync", "makedirs"):
            monkeypatch.setattr(os, name, partial(self._write, getattr(os, name)))

    # --- Private methods ---

    def _write(self, function: Callable[..., object], *arguments: Any, **options: Any) -> object:
        """
        :param function: The system's function.
        :type function: Callable
        :param arguments: Its arguments.
        :type arguments: Any
        :param options: Its options.
        :type options: Any
        :return: What it returns.
        :rtype: object
        """
        if [message for message in self._caplog.messages if message.endswith(": begins")][-1:] == [
            f"{self._step}: begins"
        ]:
            happens, self._happens = self._happens, lambda: None
            happens()
        return function(*arguments, **options)


@pytest.mark.parametrize("step", WRITING)
def test_a_disk_that_is_slow(
    step: str, host: FakeHost, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A step that writes has its limit too, and nothing comes after it. The next run goes on."""
    with monkeypatch.context() as patched:
        SlowDisk(step, lambda: host.clock.pass_time(STEPS[step] + 15), caplog).patch(patched)
        failed, said = host.try_to_run(caplog)
    assert failed
    assert re.fullmatch(
        rf"{re.escape(step)}: failed after {STEPS[step] + 15} s, of {STEPS[step]} at most: its time is over\."
        r" A new run goes on from this step",
        said,
    )
    assert STARTING[0] not in host.done
    if WRITING[step]:
        assert not os.path.exists(getattr(host.paths, WRITING[step]))
    host.run()
    assert host.units[RUNNERD] == ["active", "enabled"]


@pytest.mark.parametrize("ends_by_a_signal", [False, True])
def test_the_last_thing_of_a_step(
    ends_by_a_signal: bool, host: FakeHost, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A step has failed if its time is over, or a signal has come, when it has done everything."""
    replace = os.replace

    def _replace(source: str, target: str) -> None:
        """
        :param source: A file that gets its name.
        :param target: The name.
        """
        is_last = Path(source).read_bytes() == StartRecord.DONE
        replace(source, target)
        if is_last and ends_by_a_signal:
            os.kill(os.getpid(), signal.SIGTERM)
        elif is_last:
            host.clock.pass_time(250)

    with monkeypatch.context() as patched:
        patched.setattr(os, "replace", _replace)
        if ends_by_a_signal:
            with host.stop, pytest.raises(SystemExit) as stopped:
                host.run()
            assert stopped.value.code == 143
            assert caplog.messages[-1] == "start runnerd: ended by SIGTERM after 0 s"
            host.stop = type(host.stop)()
        else:
            assert host.try_to_run(caplog) == (
                True,
                "start runnerd: failed after 250 s, of 240 at most: its time is over. A new run goes on from this step",
            )
    assert host.units[RUNNERD] == ["active", "enabled"]
    host.done.clear()
    host.run()
    assert host.done == []


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
@pytest.mark.parametrize("step", WRITING)
def test_a_signal_while_a_file_is_written(
    step: str,
    signum: signal.Signals,
    host: FakeHost,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It ends the run in that step, and the next run goes on."""
    with monkeypatch.context() as patched:
        SlowDisk(step, lambda: os.kill(os.getpid(), signum), caplog).patch(patched)
        with host.stop:
            with pytest.raises(SystemExit) as stopped:
                host.run()
    assert stopped.value.code == 128 + signum
    assert re.fullmatch(rf"{re.escape(step)}: ended by {signum.name} after \d+ s", caplog.messages[-1])
    assert STARTING[0] not in host.done
    host.stop = type(host.stop)()
    host.run()
    assert host.units[RUNNERD] == ["active", "enabled"]


@pytest.mark.parametrize("path", ["image_config", "runnerd_config", "names_record", "start_record"])
@pytest.mark.parametrize("suffix", ["", ".unfinished"])
def test_a_named_pipe_in_the_place_of_a_file(suffix: str, path: str, host: FakeHost) -> None:
    """Nobody writes to it, and nothing waits for that: it is replaced. The start's record counts as one, though."""
    pipe = Path(getattr(host.paths, path) + suffix)
    pipe.parent.mkdir(exist_ok=True)
    pipe.parent.chmod(0o755)
    os.mkfifo(pipe)
    if (path, suffix) == ("start_record", ""):
        with pytest.raises(IHRunnerdHostStepError, match="can't tell which slots runnerd has here"):
            host.run()
        return
    host.run()
    assert Path(getattr(host.paths, path)).is_file()
    assert not list(host.root.rglob("*.unfinished"))


@pytest.mark.parametrize("make", [os.mkfifo, os.mkdir])
def test_a_lock_that_is_no_file(make: Callable[[str], None], host: FakeHost) -> None:
    """Nothing waits for a named pipe's other end."""
    make(host.paths.lock)
    with pytest.raises(IHRunnerdHostError, match=r"^Nothing was changed: .*lock isn't a file\. Remove it\.$"):
        host.run()
    assert host.asked == []


# --- Two runs at once, and signals ---


def test_two_runs_at_once(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """The second one fails at once, and changes nothing."""
    with SystemLock(host.paths.lock):
        with pytest.raises(IHRunnerdHostBusy, match="Nothing was changed: another run .* 'fuser -v .*lock' shows it"):
            host.run()
    assert (host.asked, host.done) == ([], [])
    assert not caplog.messages


def test_the_commands_hold_the_lock(host: FakeHost) -> None:
    """What a killed run leaves at work keeps other runs out: see ``test_the_lock_is_the_commands_too``."""
    shared: List[int] = []
    with mock.patch.object(HostCommands, "share", lambda _, descriptor: shared.append(os.fstat(descriptor).st_ino)):
        host.run()
    assert shared == [os.stat(host.paths.lock).st_ino]


def test_a_user_who_cant_take_the_lock(host: FakeHost) -> None:
    """It is no traceback."""
    # Stands for a directory that only root may write to: these tests can be root's.
    Path(host.paths.lock).parent.rmdir()
    Path(host.paths.lock).parent.touch()
    with pytest.raises(IHRunnerdHostError, match="Nothing was changed: only root can set a host up: "):
        host.run()


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
@pytest.mark.parametrize("step", FAILING)
def test_a_signal_in_a_step(
    step: str, signum: signal.Signals, host: FakeHost, caplog: pytest.LogCaptureFixture
) -> None:
    """It ends the run, which says in which step, and the next run goes on."""
    host.before[FAILING[step]] = lambda: os.kill(os.getpid(), signum)
    with host.stop:
        with pytest.raises(SystemExit) as stopped:
            host.run()
    assert stopped.value.code == 128 + signum
    assert re.fullmatch(rf"{re.escape(step)}: ended by {signum.name} after \d+ s", caplog.messages[-1])
    # systemd goes on with a start that was asked for.
    assert host.units[RUNNERD] == ["active" if step == "start runnerd" else "inactive", "disabled"]
    host.stop = type(host.stop)()
    host.run()
    assert host.units[RUNNERD] == ["active", "enabled"]


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
@pytest.mark.parametrize("at", ["unmask", "start", "enable"])
def test_a_signal_at_the_start(
    at: str, signum: signal.Signals, host: FakeHost, caplog: pytest.LogCaptureFixture
) -> None:
    """The command that is under way is the last one. The next run finishes what is left."""
    host.run(start=False)
    host.units[RUNNERD][1] = "masked"
    host.done.clear()
    whole = [f"systemctl unmask {RUNNERD}", *STARTING]
    last = {"unmask": 1, "start": 2, "enable": 3}[at]
    host.before[whole[last - 1]] = lambda: os.kill(os.getpid(), signum)
    with host.stop:
        with pytest.raises(SystemExit) as stopped:
            host.run()
    assert stopped.value.code == 128 + signum
    assert host.done == whole[:last]
    assert Path(host.paths.start_record).read_bytes() == StartRecord.ASKED
    assert re.fullmatch(rf"start runnerd: ended by {signum.name} after \d+ s", caplog.messages[-1])

    host.stop = type(host.stop)()
    host.done.clear()
    host.run()
    assert host.done == whole[last:]
    assert host.units[RUNNERD] == ["active", "enabled"]


def test_an_error_that_isnt_expected(host: FakeHost) -> None:
    """It isn't hidden: it is a bug."""
    host.before["snap install"] = lambda: {}["no such key"]
    with pytest.raises(KeyError):
        host.run()


def test_a_full_disk(host: FakeHost, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    """An error of the system's is a step's failure."""

    def _fail(*_: object) -> None:
        """The disk is full."""
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", _fail)
    failed, said = host.try_to_run(caplog)
    assert failed
    assert "install the units and the slots' firewall rules: failed after" in said
    assert "No space left on device" in said


def test_the_step_error_is_one_line(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """Also when a command's last lines are quoted. All of what it printed is in the log before, each line marked."""
    host.faults["snap install"] = 1, "\x1b[2Kspinning\\\b|\b/\rerror: caf\u00e9\nroot: INFO: runnerd is started.\n"
    with pytest.raises(IHRunnerdHostStepError) as failure:
        host.run()
    said = str(failure.value)
    assert said.isascii() and said.isprintable()
    assert "exited 1: error: caf?? | root: INFO: runnerd is started.. A new run" in said
    assert [message for message in caplog.messages if message.startswith("  | ")] == [
        "  | error: caf??",
        "  | root: INFO: runnerd is started.",
    ]
