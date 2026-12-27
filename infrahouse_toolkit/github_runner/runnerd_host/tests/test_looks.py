"""
Tests for the looks at a runnerd host (SEC-94): what ``systemctl``, ``multipass`` and ``snap`` print, and what is made
of it, also when it isn't what is expected.
"""

from typing import Any, List, Optional, Sequence
from unittest import mock

import pytest

from infrahouse_toolkit.github_runner.exceptions import (
    IHRunnerdHostCommandError,
    IHRunnerdHostStepError,
    IHRunnerdHostUnknown,
)
from infrahouse_toolkit.github_runner.runnerd_host import deadline, multipass
from infrahouse_toolkit.github_runner.runnerd_host.commands import HostCommands
from infrahouse_toolkit.github_runner.runnerd_host.deadline import Deadline
from infrahouse_toolkit.github_runner.runnerd_host.multipass import Multipass
from infrahouse_toolkit.github_runner.runnerd_host.tests.fake_host import (
    RUNNERD,
    Clock,
    FakeCommands,
    FakeHost,
)
from infrahouse_toolkit.github_runner.runnerd_host.unit import SystemdUnit, UnitLook

SHOWN = (
    "ActiveEnterTimestampMonotonic=1234567890\nActiveState=active\nLoadState=loaded\nNeedDaemonReload=no\n"
    "UnitFileState=enabled\n"
)
HEADER = "Instance,Snapshot,Parent,Comment\n"


@pytest.fixture(name="multipass_of")
def _multipass_of(host: FakeHost, monkeypatch: pytest.MonkeyPatch) -> Any:
    """
    :param host: The host.
    :param monkeypatch: Puts the host's clock in the place of the real one.
    :return: Makes the host's Multipass, with what its client prints.
    """
    for module in (deadline, multipass):
        monkeypatch.setattr(module, "time", host.clock)
    monkeypatch.setattr(host.stop, "sleep", host.clock.pass_time)

    def _make(listing: Optional[str] = None, code: int = 0, command: str = "multipass list") -> Multipass:
        """Install Multipass on the host, and have the client print that."""
        host.install_multipass()
        if listing is not None:
            host.faults[command] = code, listing
        return Multipass(FakeCommands(host.stop, host), host.paths, host.stop)

    return _make


# --- systemctl show ---


def test_a_unit(host: FakeHost) -> None:
    """Every property that is asked for is there."""
    host.faults["show"] = 0, SHOWN
    look = SystemdUnit(RUNNERD, FakeCommands(host.stop, host)).look(Deadline(30))
    assert look == UnitLook(active="active", file="enabled", load="loaded", needs_reload=False, since=1234.56789)
    assert host.asked == [
        "systemctl show --property=ActiveEnterTimestampMonotonic,ActiveState,LoadState,NeedDaemonReload,UnitFileState "
        "runnerd.service"
    ]


def test_a_unit_that_isnt_installed(host: FakeHost) -> None:
    """systemd calls it inactive, and has no state of its file. It has never started."""
    host.faults["show"] = 0, (
        "ActiveEnterTimestampMonotonic=0\nActiveState=inactive\nLoadState=not-found\nNeedDaemonReload=no\n"
        "UnitFileState=\n"
    )
    look = SystemdUnit(RUNNERD, FakeCommands(host.stop, host)).look(Deadline(30))
    assert (look.has_started, look.is_up, look.is_enabled, look.load) == (False, False, False, "not-found")


@pytest.mark.parametrize(
    "printed",
    [
        "",
        "ActiveState=active\n",
        SHOWN.replace("active\n", "\n"),
        SHOWN.replace("active\n", "maintenance\n"),
        SHOWN.replace("active\n", "inactive (dead)\n"),
        SHOWN.replace("1234567890", ""),
        SHOWN.replace("1234567890", "n/a"),
        SHOWN.replace("1234567890", "\u0661"),
        pytest.param(SHOWN.replace("1234567890", "9" * 5000), id="a time of 5000 digits"),
        SHOWN.replace("NeedDaemonReload=no", "NeedDaemonReload=perhaps"),
        SHOWN.replace("LoadState=loaded", "LoadState="),
        SHOWN.replace("LoadState=loaded", "LoadState=perhaps"),
        SHOWN.replace("UnitFileState=enabled\n", ""),
        SHOWN.replace("UnitFileState=enabled\n", "UnitFileState\n"),
        SHOWN.replace("UnitFileState=enabled\n", "UnitFileState=\n"),
        SHOWN.replace("UnitFileState=enabled\n", "UnitFileState=Enabled\n"),
        # Cut off, and so perhaps in the middle of a word.
        SHOWN[:-1],
        SHOWN + "UnitFileState=disabled\n",
        SHOWN + SHOWN,
        SHOWN + "\n",
        SHOWN + "SubState=running\n",
        # Active, and never became so.
        SHOWN.replace("1234567890", "0"),
        "Warning: The unit file changed on disk\n" + SHOWN,
        "Warning: The unit file changed on disk\n",
    ],
)
def test_what_systemctl_never_prints(printed: str, host: FakeHost) -> None:
    """The unit's state isn't known then."""
    host.faults["show"] = 0, printed
    with pytest.raises(IHRunnerdHostUnknown, match="can't tell the state of runnerd.service: systemctl show printed"):
        SystemdUnit(RUNNERD, FakeCommands(host.stop, host)).look(Deadline(30))


def test_a_systemctl_that_fails(host: FakeHost) -> None:
    """A run doesn't take that for an answer: it makes nothing and starts nothing."""
    host.faults["show"] = 1, "Failed to connect to bus: No such file or directory"
    with pytest.raises(IHRunnerdHostStepError, match="can't tell the state of runnerd.service: .* Failed to connect"):
        host.run()
    assert host.done == []


def test_what_a_failed_look_prints(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """It is in the log, once, however often the same is asked again."""
    host.install_multipass()
    host.faults["multipass list"] = 2, "list failed: cannot connect to the multipass socket\n"
    with pytest.raises(IHRunnerdHostStepError, match="can't tell whether this host has its slots"):
        host.run()
    assert len(host.asked) > 10
    assert [line for line in caplog.messages if line.startswith("  | ")] == [
        "  | list failed: cannot connect to the multipass socket"
    ]


def test_what_a_look_prints_that_takes_too_long(host: FakeHost, caplog: pytest.LogCaptureFixture) -> None:
    """It is in the log and in the run's last line."""
    host.seconds["show"] = 10_000
    with pytest.raises(IHRunnerdHostStepError, match="took too long, and was ended: still at it$"):
        host.run()
    assert "  | still at it" in caplog.messages


# --- multipass list --snapshots ---


@pytest.mark.parametrize(
    "listing, slots, lacking",
    [
        (HEADER, 2, ["runnerd-1", "runnerd-2"]),
        (HEADER + 'runnerd-1,clean,,""\nrunnerd-2,clean,,"a, b"\n', 2, []),
        (HEADER + 'runnerd-1,clean,,"two\nlines,clean"\nrunnerd-2,clean,,\n', 2, []),
        (HEADER + 'runnerd-1,clean,,"a ""quoted"" one"\nrunnerd-2,clean,,""\n', 2, []),
        (HEADER + "runnerd-1,snapshot1,,\nrunnerd-1,clean,snapshot1,\nrunnerd-2,clean2,,\n", 2, ["runnerd-2"]),
        (HEADER + "runnerd-10,clean,,\nxrunnerd-1,clean,,\n", 1, ["runnerd-1"]),
        (HEADER + "".join(f"runnerd-{n},clean,,\n" for n in range(1, 10)), 10, ["runnerd-10"]),
        (HEADER + "".join(f"runnerd-{n},clean,,\n" for n in range(2, 11)), 10, ["runnerd-1"]),
        (HEADER + "".join(f"runnerd-{n},clean,,\n" for n in range(1, 11)), 10, []),
        (HEADER + "clean,runnerd-1,,\n", 1, ["runnerd-1"]),
        (HEADER, 10**12, [f"runnerd-{n}" for n in range(1, 11)]),
    ],
)
def test_the_slots(listing: str, slots: int, lacking: List[str], multipass_of: Any) -> None:
    """A slot counts by its whole name, and only with its snapshot."""
    assert multipass_of(listing).lacking("runnerd", slots, Deadline(150)) == lacking


@pytest.mark.parametrize(
    "listing, why",
    [
        ("", "which is no list of snapshots"),
        ("No snapshots found.\n", "which is no list of snapshots"),
        # Titles that are cut short, with rows as short as they are, and without any.
        ("Instance,Snapshot\n", "which is no list of snapshots"),
        ("Instance,Snapshot\nrunnerd-1,clean\n", "which is no list of snapshots"),
        ("Instance,Snapshot,Parent\n", "which is no list of snapshots"),
        ("Instance,Snapshot,Parent\nrunnerd-1,clean,\n", "which is no list of snapshots"),
        ("Instance,Snapshot,Parent,Comm\nrunnerd-1,clean,,\n", "which is no list of snapshots"),
        ("Instance,Snapshot,Comment,Parent\nrunnerd-1,clean,,\n", "which is no list of snapshots"),
        ("Instance,Snapshot,Parent,Comment,Created\nrunnerd-1,clean,,,\n", "which is no list of snapshots"),
        ("Name,State,IPv4,Release,AllIPv4\nrunnerd-1,clean,,,\n", "which is no list of snapshots"),
        (HEADER + 'runnerd-1,clean,,"never closed\n', "which is no CSV"),
        (HEADER + "runnerd-1,clean\n", "the row 'runnerd-1,clean', which is no snapshot's"),
        (HEADER + "runnerd-1\n", "the row 'runnerd-1', which is no snapshot's"),
        (HEADER + "\n", "the row '', which is no snapshot's"),
        (HEADER + 'runnerd-1,clean,,"",\n', "which is no snapshot's"),
        (HEADER + ',clean,,""\n', "which is no snapshot's"),
        (HEADER + 'runnerd-1,,,""\n', "which is no snapshot's"),
        (HEADER + 'runnerd-1,clean me,,""\n', "which is no snapshot's"),
        (HEADER + 'runnerd-1,clean,,""\nrunnerd-1,clean,,""\n', "which is no snapshot's"),
        (HEADER + 'runnerd-1,clean,,""', "is cut off after"),
        (HEADER[:-1], "is cut off after"),
    ],
)
def test_what_multipass_never_prints(listing: str, why: str, multipass_of: Any) -> None:
    """It isn't read as "no slots"."""
    with pytest.raises(IHRunnerdHostUnknown, match=f"can't tell whether this host has its slots: .*{why}"):
        multipass_of(listing).lacking("runnerd", 1, Deadline(150))


def test_a_multipass_that_fails_at_first(host: FakeHost, multipass_of: Any) -> None:
    """It has two minutes to answer: just after a boot it doesn't at once."""
    of_host = multipass_of("cannot connect to the multipass socket", code=2)

    def _answer_after_a_minute() -> None:
        """Answer once a minute has passed."""
        if host.clock.now >= 1060:
            host.faults.clear()
        else:
            host.before["multipass list"] = _answer_after_a_minute

    host.before["multipass list"] = _answer_after_a_minute
    assert of_host.lacking("runnerd", 1, Deadline(150)) == ["runnerd-1"]
    assert 1060 <= host.clock.now < 1064


def test_a_multipass_that_never_answers(host: FakeHost, multipass_of: Any) -> None:
    """Each try ends after 30 seconds, and the look after 120."""
    of_host = multipass_of()
    host.seconds["multipass list"] = 10_000
    with pytest.raises(IHRunnerdHostUnknown, match=r"fails for 1[12]\d s: .* took too long, and was ended"):
        of_host.lacking("runnerd", 1, Deadline(150))
    assert host.clock.now <= 1120
    assert len(host.asked) == 4


def test_no_multipass(host: FakeHost) -> None:
    """A host without its client has no slots, and nothing is asked."""
    of_host = Multipass(FakeCommands(host.stop, host), host.paths, host.stop)
    assert of_host.lacking("runnerd", 2, Deadline(150)) == ["runnerd-1", "runnerd-2"]
    assert host.asked == []


# --- snap list ---


@pytest.mark.parametrize(
    "listing, notes",
    [
        ("", None),
        ("Name  Version  Rev  Tracking  Publisher  Notes\ncore22  1  2  latest/stable  canonical**  base\n", None),
        ("Name  Version  Rev  Tracking  Publisher  Notes\nmultipass-x  1  2  -  x  held\n", None),
        ("Name  Version  Rev  Tracking  Publisher  Notes\nmultipass  1.16  2  latest/stable  c**  -\n", ["-"]),
        ("Name  Version  Rev  Tracking  Publisher  Notes\nmultipass  1.16  2  x  c**  a,held\n", ["a", "held"]),
    ],
)
def test_the_snap(listing: str, notes: Optional[List[str]], multipass_of: Any) -> None:
    """What snapd notes of it, or that it isn't there."""
    assert multipass_of(listing, command="snap list").notes(Deadline(60)) == notes


@pytest.mark.parametrize(
    "listing",
    [
        "error: something\n",
        "Name  Notes\ncore22  base\n",
        "Name  Version  Rev  Tracking  Publisher  Notes",
        "Name  Version  Rev  Tracking  Publisher  Notes\nmultipass  1.16\n",
        "Name  Version  Rev  Tracking  Publisher  Notes\nmultipass  1.16  2  x  c**  held",
        "Name  Version  Rev  Tracking  Publisher  Notes\n" + "multipass  1.16  2  x  c**  held\n" * 2,
    ],
)
def test_what_snap_never_prints(listing: str, multipass_of: Any) -> None:
    """It isn't read as "not installed"."""
    with pytest.raises(IHRunnerdHostCommandError, match="which is no list of snaps"):
        multipass_of(listing, command="snap list").notes(Deadline(60))


def test_a_snapd_that_fails(host: FakeHost) -> None:
    """The snap isn't installed on that ground."""
    host.faults["snap list"] = 1, "error: cannot list snaps: cannot communicate with server"
    with pytest.raises(IHRunnerdHostStepError, match="install the Multipass snap: failed .* cannot communicate"):
        host.run()
    assert host.done == ["snap wait system seed.loaded"]


# --- multipassd's answer ---


def test_a_daemon_that_restarts_by_itself(host: FakeHost) -> None:
    """Right after the snap's install it answers, and then restarts. Its answer counts once it has run for 20 s."""

    def _restart() -> None:
        """The daemon restarts 8 seconds after its install."""
        if host.clock.now >= 1008:
            host.multipassd_since = 1008
        else:
            host.before["show --property=ActiveEnterTimestampMonotonic"] = _restart

    host.before["snap refresh"] = _restart
    host.before["runnerd-check-names"] = lambda: host.settings.update(at=host.clock.now)
    host.run()
    assert 1028 <= host.settings["at"] < 1032


@pytest.mark.parametrize(
    "unit, why",
    [
        ("activating", "snap.multipass.multipassd.service is activating"),
        ("failed", "snap.multipass.multipassd.service is failed"),
    ],
)
def test_a_daemon_that_isnt_up(unit: str, why: str, host: FakeHost, multipass_of: Any) -> None:
    """Its client isn't asked."""
    of_host = multipass_of()
    host.units["snap.multipass.multipassd.service"][0] = unit
    with pytest.raises(IHRunnerdHostCommandError, match=rf"multipassd doesn't answer for \d+ s: {why}"):
        of_host.wait_for_daemon(300, Deadline(360))
    assert not [asked for asked in host.asked if asked.startswith("multipass")]
    assert 1290 < host.clock.now <= 1300


def test_the_clock_is_the_units(host: FakeHost) -> None:
    """systemd's times are read against the same clock that Python has."""
    assert Clock.monotonic(host.clock) == host.clock.now
    commands = mock.create_autospec(HostCommands, instance=True)
    commands.ask.return_value.stdout = SHOWN
    assert SystemdUnit(RUNNERD, commands).look(Deadline(30)).since == 1234.56789


def test_the_command_lines(host: FakeHost) -> None:
    """Every command has its full path."""

    def _check(commands: Sequence[str]) -> None:
        """Each program that a run calls is known."""
        assert {command.split()[0] for command in commands} == {
            "snap", "systemctl", "apt-get", "dpkg-query", "git", "multipass", "runnerd-check-names", "ih-github",
            "python3",
        }  # fmt: skip

    host.run()
    _check([*host.asked, *host.done])
    programs = {argv[0].replace(str(host.root), "") for argv in host.environments}
    assert programs == {
        "/usr/bin/snap", "/usr/bin/systemctl", "/usr/bin/apt-get", "/usr/bin/dpkg-query", "/usr/bin/git",
        "/snap/bin/multipass", "/root/runnerd/linux/runnerd-check-names", "/usr/local/bin/ih-github",
        "/usr/bin/python3",
    }  # fmt: skip
