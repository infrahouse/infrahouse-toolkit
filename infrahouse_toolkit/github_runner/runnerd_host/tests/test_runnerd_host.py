"""
Tests for a runnerd host's setup (SEC-94): what a run does on each kind of host, and in which order.
"""

import itertools
import os
import re
import shutil
import signal
import sys
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Set, Tuple
from unittest import mock

import pytest

from infrahouse_toolkit.cli.ih_github.cmd_runnerd_host import cmd_runnerd_host
from infrahouse_toolkit.github_runner.exceptions import (
    IHRunnerdHostBusy,
    IHRunnerdHostError,
    IHRunnerdHostStepError,
)
from infrahouse_toolkit.github_runner.runnerd_host.commands import HostCommands
from infrahouse_toolkit.github_runner.runnerd_host.runnerd_host import (
    HostState,
    RunnerdHost,
)
from infrahouse_toolkit.github_runner.runnerd_host.tests.fake_host import (
    COMMIT,
    MULTIPASSD,
    RULES,
    RUNNERD,
    SLOT_IMAGE_KEYS,
    FakeHost,
)
from infrahouse_toolkit.lock.system import SystemLock

#: What a new host does, in this order. The order is runnerd's README's.
MAKING = [
    "snap wait system seed.loaded",
    "snap install multipass",
    "snap refresh --hold multipass",
    "apt-get --yes -o DPkg::Lock::Timeout=300 install git nftables qemu-utils",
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

#: runnerd's unit: its ActiveState and its UnitFileState. None: it isn't installed.
UNITS: Dict[str, Optional[Tuple[str, str]]] = {
    "not installed": None,
    "never started": ("inactive", "disabled"),
    "stopped": ("inactive", "enabled"),
    "up": ("active", "enabled"),
    "up, not enabled": ("active", "disabled"),
    "crashed": ("activating", "enabled"),
    "stopping": ("deactivating", "enabled"),
    "failed": ("failed", "enabled"),
    "failed at its first start": ("failed", "disabled"),
    "masked": ("inactive", "masked"),
}
NEVER_STARTED = {"not installed", "never started"}
STARTED = {"stopped", "crashed", "failed", "failed at its first start", "masked"}
SLOTS = ["each with its snapshot", "one missing", "one without its snapshot", "Multipass fails", "no Multipass"]
LACKING = {"one missing", "one without its snapshot", "no Multipass"}
BOTH = {True, False}


class Row(NamedTuple):
    """A row of the decision's table: the hosts that it is for, what a run does there, and what it says."""

    units: Set[str]
    slots: Set[str]
    clone: Set[bool]
    records: Set[bool]
    image: Set[bool]
    terminating: Set[bool]
    #: ``nothing``, ``enables``, ``tries to load the rules``, ``starts`` or ``makes the slots``.
    does: str
    #: The run's last line.
    says: str
    fails: bool = False

    def hosts(self) -> Iterator[Tuple[Any, ...]]:
        """
        :return: The hosts that it is for.
        :rtype: Iterator
        """
        return itertools.product(*self[:6])


TABLE = {
    "terminating": Row(
        set(UNITS), set(SLOTS), BOTH, BOTH, BOTH, {True}, "nothing", "This host is terminating, and is left alone."
    ),
    "up": Row({"up"}, set(SLOTS), BOTH, BOTH, BOTH, {False}, "nothing", "There is nothing to do."),
    "up, not enabled": Row(
        {"up, not enabled"}, set(SLOTS), BOTH, BOTH, BOTH, {False}, "enables", "runnerd is started."
    ),
    "stopping": Row(
        {"stopping"},
        set(SLOTS),
        BOTH,
        BOTH,
        BOTH,
        {False},
        "nothing",
        "look at the host: failed after 0 s: runnerd isn't started: it is stopping. Run this again once it has ended",
        fails=True,
    ),
    "can't tell": Row(
        NEVER_STARTED | STARTED,
        {"Multipass fails"},
        BOTH,
        BOTH,
        BOTH,
        {False},
        "nothing",
        "look at the host: failed after 117 s: can't tell whether this host has its slots: multipass list --snapshots"
        " fails for 117 s: .*/snap/bin/multipass list --snapshots --format csv exited 2: list failed \\|"
        " cannot connect to the multipass socket",
        fails=True,
    ),
    "has its slots": Row(
        {"never started"} | STARTED,
        {"each with its snapshot"},
        BOTH,
        BOTH,
        BOTH,
        {False},
        "starts",
        "runnerd is started.",
    ),
    "has slots, and no units": Row(
        {"not installed"},
        {"each with its snapshot"},
        BOTH,
        BOTH,
        BOTH,
        {False},
        "tries to load the rules",
        "load the slots' firewall rules: failed after 0 s, of 60 at most: .*systemctl enable runnerd-slot-rules.service"
        " exited 1: Unit runnerd-slot-rules.service does not exist. A new run goes on from this step",
        fails=True,
    ),
    "has lost a slot": Row(
        STARTED,
        LACKING,
        BOTH,
        BOTH,
        BOTH,
        {False},
        "nothing",
        "look at the host: failed after 0 s: runnerd isn't started: this host lacks (runnerd-1, runnerd-2, )?runnerd-3,"
        " or its snapshot 'clean'. runnerd has started here before, so nothing makes its slots again: replace the host",
        fails=True,
    ),
    "has too few slots from its image": Row(
        NEVER_STARTED,
        LACKING,
        {True},
        {False},
        BOTH,
        {False},
        "nothing",
        "look at the host: failed after 0 s: this host's image has runnerd, in .*/root/runnerd, but lacks (runnerd-1,"
        " runnerd-2, )?runnerd-3, or its snapshot 'clean'. An image has to have every slot that the settings ask for,"
        " or no runnerd: the host then makes its slots. Nothing was changed",
        fails=True,
    ),
    "has to make its slots": Row(
        NEVER_STARTED, LACKING, {True}, {True}, BOTH, {False}, "makes the slots", "runnerd is started."
    ),
    "has nothing yet": Row(
        NEVER_STARTED, LACKING, {False}, BOTH, BOTH, {False}, "makes the slots", "runnerd is started."
    ),
}


def _prepare(host: FakeHost, unit: str, slots: str, clone: bool, records: bool, image: bool, terminating: bool) -> None:
    """Make the host one of the table's."""
    if clone:
        host.clone()
    if records:
        os.makedirs(host.paths.records)
    if image:
        host.make_image()
    if terminating:
        host.marker.parent.mkdir(parents=True)
        host.marker.touch()
    if UNITS[unit] is not None:
        for name in (RUNNERD, RULES):
            Path(host.paths.units, name).write_text(name)
        host.units[RUNNERD] = list(UNITS[unit])
        host.load_units()
    if slots != "no Multipass":
        host.give_slots(1, 2)
        if slots != "one missing":
            host.give_slots(3, snapshot=slots != "one without its snapshot")
        if slots == "Multipass fails":
            host.faults["multipass list"] = 2, "list failed\ncannot connect to the multipass socket"


def _outcome(host: FakeHost, caplog: pytest.LogCaptureFixture, **options: Any) -> Tuple[bool, str]:
    """
    :param host: The host.
    :param caplog: The log.
    :param options: Options of the run.
    :return: Whether a run fails there, and its last line.
    """
    caplog.clear()
    try:
        host.run(**options)
    except IHRunnerdHostError as err:
        return True, str(err)
    return False, caplog.messages[-1]


@pytest.mark.parametrize("name", TABLE)
def test_decision(name: str, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """What a run does on each host that there can be, and what it says."""
    caplog.set_level("INFO")
    row = TABLE[name]
    for number, case in enumerate(row.hosts()):
        root = tmp_path / str(number)
        root.mkdir()
        host = FakeHost(root)
        _prepare(host, *case)
        before = host.tree

        failed, said = _outcome(host, caplog)

        assert (failed, bool(re.fullmatch(row.says, said))) == (row.fails, True), (case, said)
        if row.does == "nothing":
            assert (host.done, host.tree) == ([], before), case
        elif row.does == "enables":
            assert (host.done, host.tree) == ([f"systemctl enable {RUNNERD}"], before), case
        elif row.does == "tries to load the rules":
            assert (host.done, host.tree) == ([f"systemctl enable {RULES}"], before), case
        elif row.does == "starts":
            assert not [done for done in host.done if RUNNERD not in done and RULES not in done], case
            is_enabled = UNITS[case[0]] is not None and UNITS[case[0]][1] == "enabled"
            assert [done for done in host.done if RUNNERD in done and "unmask" not in done] == (
                STARTING[:1] if is_enabled else STARTING
            ), case
            assert ("slot.yaml" in Path(host.paths.runnerd_config).read_text()) == case[4], case
        else:
            assert host.done[-3:] == [MAKING[-1], *STARTING], case
            assert host.vms == {"runnerd-1": True, "runnerd-2": True, "runnerd-3": True}, case
        if row.does in ("starts", "makes the slots"):
            assert host.units[RUNNERD] == ["active", "enabled"], case
        shutil.rmtree(root)


def test_the_table_has_each_host_once() -> None:
    """No host is in no row, or in two."""
    hosts = [host for row in TABLE.values() for host in row.hosts()]
    everything = itertools.product(UNITS, SLOTS, BOTH, BOTH, BOTH, BOTH)
    assert len(hosts) == len(set(hosts))
    assert set(hosts) == set(everything)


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
    assert _outcome(host, caplog, start=False) == (False, "There is nothing to do.")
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
    failed, said = _outcome(host, caplog)
    assert failed
    assert re.fullmatch(
        rf"{re.escape(step)}: failed after \d+ s, of {STEPS[step]} at most: .*exited 3: one \| all is lost\. "
        r"A new run goes on from this step",
        said,
    ), said
    began = [message[: -len(": begins")] for message in caplog.messages if message.endswith(": begins")]
    assert began == list(STEPS)[: list(STEPS).index(step) + 1]
    first = [done for done in host.done if FAILING[step] not in done]
    assert first == [done for done in [*MAKING, *STARTING] if done in first]
    assert host.units[RUNNERD] == ["inactive", "disabled"]

    host.faults.clear()
    host.done.clear()
    host.run()
    again = {"snap wait system seed.loaded", *(done for done in MAKING if "git " in done and step == "clone runnerd")}
    again |= {f"systemctl enable {RULES}"} if RULES in FAILING[step] else set()
    assert set(first) & set(host.done) <= again
    assert host.units[RUNNERD] == ["active", "enabled"]
    assert sorted({*first, *host.done}) == sorted([*MAKING, *STARTING])


@pytest.mark.parametrize("step", FAILING)
def test_a_step_that_runs_out_of_time(step: str, host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """It ends the run, which says which step it was, and after how long."""
    host.seconds[FAILING[step]] = 100_000
    failed, said = _outcome(host, caplog)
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
    failed, said = _outcome(host, caplog)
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
    plan = host.host()._plan(HostState.MISSING)  # pylint: disable=protected-access
    assert [(step.name, step.limit) for step in plan] == list(STEPS.items())[1:-1]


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
    failed, said = _outcome(host, caplog)
    assert failed and "has 'stop' job queued" in said
    assert host.done == STARTING[:1]


def test_the_start_looks_for_the_slots_itself(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """A slot that is gone since the run looked at the host keeps runnerd from starting."""
    host.run(start=False)
    looks = []

    def _look() -> None:
        """The second look for the slots is the start's."""
        looks.append(1)
        if len(looks) == 2:
            host.vms["runnerd-2"] = False
        host.before["multipass list --snapshots"] = _look

    host.before["multipass list --snapshots"] = _look
    host.done.clear()
    failed, said = _outcome(host, caplog)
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
    failed, said = _outcome(host, caplog)
    assert failed and "start runnerd: failed after 0 s: runnerd isn't started: it is stopping." in said
    assert host.done == []


def test_slots_arent_made_once_runnerd_has_started(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """Somebody has started it since the run began."""

    def _start() -> None:
        """runnerd is started, and its unit enabled."""
        host.units[RUNNERD] = ["active", "enabled"]

    host.before["runner-slot-image"] = _start
    failed, said = _outcome(host, caplog)
    assert failed and "runnerd has started since this run began, so nothing makes its slots again" in said
    assert not [done for done in host.done if "build" in done]


@pytest.mark.parametrize("state", ["inactive", "failed", "activating"])
def test_a_start_that_comes_to_nothing(state: str, host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """The unit is enabled only if runnerd has started, and a runnerd that has ended at once is no success."""
    host.run(start=False)
    host.done.clear()
    host.faults["systemctl start --job-mode=fail"] = 0, ""
    host.before["systemctl start --job-mode=fail"] = lambda: host.units[RUNNERD].__setitem__(0, state)
    failed, said = _outcome(host, caplog)
    assert failed and ("systemd has skipped it" if state == "inactive" else f"runnerd is {state} right after") in said
    assert host.done == (STARTING[:1] if state == "inactive" else STARTING)


def test_a_mask_is_taken_off(host: FakeHost) -> None:
    """As Puppet's own start does."""
    host.run(start=False)
    host.units[RUNNERD][1] = "masked"
    host.done.clear()
    host.run()
    assert host.done == [f"systemctl unmask {RUNNERD}", *STARTING]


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
    assert changed == {host.paths.etc, host.paths.runnerd_config}
    assert "slot.yaml" not in Path(host.paths.runnerd_config).read_text()


def test_the_five_keys(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """A host that makes its slots needs them, and so does one that has made them. Nothing is changed without them."""
    settings = dict(host.settings)
    for key in SLOT_IMAGE_KEYS:
        del host.settings[key]
    before = host.tree
    failed, said = _outcome(host, caplog)
    assert failed and all(f"it has no {key}" in said for key in SLOT_IMAGE_KEYS)
    assert (host.done, host.tree) == ([], before)

    slim, host.settings = host.settings, settings
    host.run(start=False)
    host.settings = slim
    failed, said = _outcome(host, caplog)
    assert failed and "it has no slot_disk_gb" in said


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
    assert _outcome(host, caplog)[0]
    host.faults.clear()
    host.done.clear()
    host.settings["runnerd_commit"] = "a" * 40
    host.run()
    assert Path(host.paths.clone, ".git/HEAD").read_text() == "a" * 40
    assert [done for done in host.done if "clone" in done]


def test_a_new_revision_of_multipass(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """The names are checked again for a Multipass that they weren't checked for."""
    host.faults["runner-slot-image"] = 1, "no"
    assert _outcome(host, caplog)[0]
    host.done.clear()
    assert _outcome(host, caplog)[0]
    assert "runnerd-check-names" not in host.done
    os.remove(host.paths.multipass_revision)
    os.symlink("15320", host.paths.multipass_revision)
    assert _outcome(host, caplog)[0]
    assert "runnerd-check-names" in host.done


@pytest.mark.parametrize("newer", ["image_config", "base_yaml", "script"])
def test_an_image_older_than_what_it_is_made_from(newer: str, host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """The host gets another one."""
    host.faults["runnerd.py build"] = 1, "no"
    assert _outcome(host, caplog)[0]
    host.done.clear()
    assert _outcome(host, caplog)[0]
    assert not [done for done in host.done if "runner-slot-image" in done]
    os.utime(getattr(host.paths, newer), (2_000_000_000, 2_000_000_000))
    host.before["runner-slot-image"] = lambda: os.utime(getattr(host.paths, newer), (1, 1))
    assert _outcome(host, caplog)[0]
    assert [done for done in host.done if "runner-slot-image" in done]


def test_a_changed_file_of_the_clone(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """A run after one that failed installs it again, and loads the unit again."""
    host.faults["runnerd.py build"] = 1, "no"
    assert _outcome(host, caplog)[0]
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
    apt = [done for done in host.done if done.startswith("apt-get")]
    assert [done.split()[-1] for done in apt] == ["qemu-utils", "update", "qemu-utils"]


def test_needrestart_is_suspended(host: FakeHost) -> None:
    """Otherwise it would restart multipassd after an install."""
    host.run()
    environments = [given for argv, given in host.environments.items() if argv[0].endswith("apt-get")]
    assert environments == [{"DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_SUSPEND": "1"}]


# --- A host that is terminating ---


@pytest.mark.parametrize("command", ["snap install", "runnerd.py build", "--job-mode=fail"])
@pytest.mark.parametrize("code", [0, 1])
def test_a_drain_that_begins_during_the_run(
    code: int, command: str, host: FakeHost, caplog: pytest.LogCaptureFixture
) -> None:
    """The step that is under way is the last one, however it ends, and the run doesn't fail."""

    def _drain() -> None:
        """The drain makes its marker."""
        host.marker.parent.mkdir(parents=True)
        host.marker.touch()

    host.before[command] = _drain
    if code:
        host.faults[command] = code, "no"
    host.run()
    assert command in host.done[-1] or host.done[-1] == STARTING[-1]
    if code or command != "--job-mode=fail":
        assert "This host is terminating, and is left alone." in caplog.messages[-1]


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
    os.makedirs(host.paths.lock)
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
    if step == "start runnerd":
        # A start is finished: the unit of a runnerd that has started is enabled.
        assert host.units[RUNNERD] == ["active", "enabled"]
        return
    assert re.fullmatch(rf"{re.escape(step)}: ended by {signum.name} after \d+ s", caplog.messages[-1])
    assert host.units[RUNNERD] == ["inactive", "disabled"]
    host.stop = type(host.stop)()
    host.run()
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
    failed, said = _outcome(host, caplog)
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
