"""
A runnerd host in memory and in a directory: what its commands answer, and what they change.

The code under test runs as it is, down to :meth:`HostCommands._run`, which starts a process on a host and asks this
class here. The files are real ones, below the test's directory. The time is the host's own: a command takes as long as
the test says, and a pause passes at once.
"""

import os
import shutil
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple
from unittest import mock

import pytest

from infrahouse_toolkit.github_runner.exceptions import (
    IHRunnerdHostCommandTimeout,
    IHRunnerdHostError,
)
from infrahouse_toolkit.github_runner.runnerd_host import (
    deadline,
    multipass,
    runnerd_host,
)
from infrahouse_toolkit.github_runner.runnerd_host.commands import Ending, HostCommands
from infrahouse_toolkit.github_runner.runnerd_host.configs import RunnerdConfigs
from infrahouse_toolkit.github_runner.runnerd_host.paths import HostPaths
from infrahouse_toolkit.github_runner.runnerd_host.runnerd_host import RunnerdHost
from infrahouse_toolkit.github_runner.runnerd_host.settings import HostSettings
from infrahouse_toolkit.github_runner.runnerd_host.start_record import StartRecord
from infrahouse_toolkit.github_runner.slot_image.stop import StopSignals

RUNNERD = "runnerd.service"
RULES = "runnerd-slot-rules.service"
MULTIPASSD = "snap.multipass.multipassd.service"
COMMIT = "57a05bfbfdfde142319d59779e9e8a861e66c764"
#: The settings of the hosts in these tests, but the marker's path.
SETTINGS: Dict[str, Any] = {
    "github_org_name": "example",
    "github_app_id": 123456,
    "github_app_kms_key_arn": "arn:aws:kms:us-west-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab",
    "labels": ["self-hosted", "linux"],
    "slots": 3,
    "slot_vcpus": 2,
    "slot_memory_gb": 7,
    "slot_disk_gb": 30,
    "slot_image_bucket": "example-pool-runnerd",
    "packages": ["zsh", "golang"],
    "apt_repositories": [
        {
            "name": "example",
            "url": "https://apt.example.com",
            "suite": "noble",
            "components": ["main"],
            "key_url": "https://apt.example.com/key.asc",
            "key_fingerprint": "0123456789ABCDEF0123456789ABCDEF01234567",
        }
    ],
    "prepull_images": ["postgres:18"],
    "termination_hook_name": "drain",
    "asg_name": "actions-runner-runnerd-AbC123",
    "aws_region": "us-west-1",
    "slot_host": "runnerd",
    "runnerd_commit": COMMIT,
    "runner_prefix": "i-0123456789abcdef0",
}
#: The settings that only a host needs that makes its slots.
SLOT_IMAGE_KEYS = ["slot_disk_gb", "slot_image_bucket", "packages", "apt_repositories", "prepull_images"]
CLONED = {
    "base.yaml": "base",
    "slot.yaml": "slot",
    "runnerd.py": "runnerd",
    "linux/slots.nft": "rules",
    "linux/slots-bridge-name.nft": "rules by the bridge",
    "linux/slots-bridge-ports.nft": "rules by the ports",
    "linux/runnerd-slot-rules": "the loader",
    "linux/runnerd-slot-rules.service": "the rules' unit",
    "linux/runnerd.service": "runnerd's unit",
    "linux/runnerd-check-names": "the check",
}
Said = Tuple[int, str]


class Clock:
    """The host's clock."""

    def __init__(self) -> None:
        self.now = 1000.0

    # --- Public methods ---

    def monotonic(self) -> float:
        """
        :return: The time, in seconds.
        :rtype: float
        """
        return self.now

    def pass_time(self, seconds: float) -> None:
        """
        :param seconds: How long to let pass.
        :type seconds: float
        """
        self.now += seconds


class FakeCommands(HostCommands):
    """
    Has the host answer, instead of a process.

    :param stop: The signals that end a command.
    :type stop: StopSignals
    :param host: The host.
    :type host: FakeHost
    """

    def __init__(self, stop: StopSignals, host: "FakeHost") -> None:
        super().__init__(stop)
        self._host = host

    def _run(  # pylint: disable=too-many-arguments
        self,
        argv: Sequence[str],
        deadline: Any,  # pylint: disable=redefined-outer-name
        environment: Mapping[str, str],
        stdout: Callable[[bytes], None],
        stderr: Optional[Callable[[bytes], None]],
        ending: Ending,
    ) -> int:
        """
        Have the host run a command: see :meth:`HostCommands._run`.

        :param argv: The command.
        :type argv: Sequence
        :param deadline: The time it has.
        :type deadline: Deadline
        :param environment: Its variables besides the usual ones.
        :type environment: Mapping
        :param stdout: Takes what it prints.
        :type stdout: Callable
        :param stderr: Takes what it prints when it fails. None if ``stdout`` does.
        :type stderr: Callable
        :param ending: How it would be ended.
        :type ending: Ending
        :return: Its exit code.
        :rtype: int
        """
        self._stop.check()
        deadline.check()
        host = self._host
        host.environments[tuple(argv)] = dict(environment)
        host.endings[host.short(argv)] = ending
        (host.done if stderr is None else host.asked).append(host.short(argv))
        seconds = next((time for words, time in host.seconds.items() if words in host.short(argv)), 0)
        if seconds >= deadline.left:
            # As a process that prints something, and then hangs.
            (stderr or stdout)(b"still at it\n")
            host.clock.pass_time(deadline.left)
            raise IHRunnerdHostCommandTimeout(f"{' '.join(argv)} took too long, and was ended")
        host.clock.pass_time(seconds)
        code, said = host.answer(argv)
        (stdout if code == 0 or stderr is None else stderr)(said.encode())
        self._stop.check()
        return code


class FakeHost:  # pylint: disable=too-many-instance-attributes
    """
    The host.

    :param directory: The directory that stands for the host's root directory.
    :type directory: Path
    """

    def __init__(self, directory: Path) -> None:
        self.root = directory
        self.clock = Clock()
        self.stop = StopSignals()
        self.paths = HostPaths(
            **{
                name: str(directory / value.lstrip("/"))
                for name, value in vars(HostPaths()).items()
                if name != "toolkit"
            }
        )
        self.marker = directory / "var/lib/runnerd-drain/terminating"
        self.settings: Dict[str, Any] = {**SETTINGS, "terminating_marker": str(self.marker)}
        #: The commands that were asked something, and those that were to do something, as :meth:`short` has them.
        self.asked: List[str] = []
        self.done: List[str] = []
        self.environments: Dict[Tuple[str, ...], Dict[str, str]] = {}
        #: How each command would be ended before its time, by its words.
        self.endings: Dict[str, Ending] = {}
        #: What a command that has these words does instead: it exits with that code, and prints that.
        self.faults: Dict[str, Said] = {}
        #: What happens just before a command that has these words. Once.
        self.before: Dict[str, Callable[[], object]] = {}
        #: How long a command takes that has these words, in seconds. One that takes longer than it may prints a line.
        self.seconds: Dict[str, float] = {}
        self.snaps: Dict[str, str] = {"core22": "base"}
        self.packages: Set[str] = {"git"}
        #: Whether somebody else's dpkg is at work: an apt-get then waits until it has ended.
        self.is_dpkg_at_work = False
        #: The VMs, and whether they have their snapshot.
        self.vms: Dict[str, bool] = {}
        #: The units' ActiveState and UnitFileState. A unit without a file isn't there.
        self.units: Dict[str, List[str]] = {RUNNERD: ["inactive", "disabled"], RULES: ["inactive", "disabled"]}
        #: The units that systemd has loaded, each with its file's time then.
        self.loaded: Dict[str, int] = {}
        self.multipassd_since = 0.0
        for path in (self.paths.units, self.paths.etc, self.paths.rules_loader, self.paths.lock, self.paths.clone):
            os.makedirs(os.path.dirname(path), exist_ok=True)
        os.makedirs(os.path.dirname(self.paths.start_record), exist_ok=True)
        os.makedirs(self.paths.units, exist_ok=True)
        os.makedirs(self.paths.dpkg_journal)

    # --- Public properties ---

    @property
    def tree(self) -> Dict[str, Any]:
        """
        :return: Everything in the host's directory, but the command's lock: of a file its content, permissions and
            time, and of a directory its permissions.
        :rtype: dict
        """
        tree: Dict[str, Any] = {}
        directories = [str(self.root)]
        while directories:
            with os.scandir(directories.pop()) as entries:
                for entry in entries:
                    status = entry.stat(follow_symlinks=False)
                    is_file = entry.is_file(follow_symlinks=False)
                    if entry.is_dir(follow_symlinks=False):
                        directories.append(entry.path)
                    if entry.path != self.paths.lock:
                        content = Path(entry.path).read_bytes() if is_file else None
                        tree[entry.path] = (status.st_mode, content, status.st_mtime_ns if is_file else None)
        return tree

    # --- Public methods ---

    def answer(self, argv: Sequence[str]) -> Said:
        """
        :param argv: A command.
        :type argv: Sequence
        :return: Its exit code, and what it prints.
        :rtype: tuple
        """
        short = self.short(argv)
        for words in [words for words in self.before if words in short]:
            self.before.pop(words)()
        for words, said in self.faults.items():
            if words in short:
                return said
        program = short.split()[0]
        return getattr(self, f"_{program.replace('-', '_').replace('.', '_')}")(list(argv[1:]))

    def before_the_last_look(self, happens: Callable[[], object]) -> None:
        """
        Have something happen just before a run looks for the slots the second time, which is the last step's look.

        :param happens: Makes it happen.
        :type happens: Callable
        """
        words = "multipass list --snapshots"

        def _first() -> None:
            """The look at the host. The next one is the last step's."""
            self.before[words] = happens

        self.before[words] = _first

    def clone(self, path: Optional[str] = None, commit: str = COMMIT) -> None:
        """
        Put runnerd's clone on the host.

        :param path: Where. None is where the host has it.
        :type path: str
        :param commit: The commit that it is at.
        :type commit: str
        """
        clone = Path(path or self.paths.clone)
        (clone / "linux").mkdir(parents=True)
        (clone / ".git").mkdir()
        (clone / ".git/HEAD").write_text(commit)
        for name, content in CLONED.items():
            (clone / name).write_text(content)

    def begin_dpkg(self) -> None:
        """Have a dpkg begin its work. Unless ``is_dpkg_at_work``, it is cut off right away, and leaves its journal."""
        for name in ("0000", "0001", "tmp.i"):
            Path(self.paths.dpkg_journal, name).touch()

    def configure(self) -> None:
        """Write runnerd's config for the settings as they are now, as a run does before runnerd's first start."""
        path = Path(self.paths.runnerd_config)
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(RunnerdConfigs(HostSettings(self.settings, "host.json"), self.paths).runnerd(True))

    def drain(self) -> None:
        """Have the host's drain make its marker."""
        self.marker.parent.mkdir(parents=True, exist_ok=True)
        self.marker.touch()

    def finish_setup(self) -> None:
        """Make it a host that has made its slots, whose runnerd has started and serves."""
        self.run()
        self.asked.clear()
        self.done.clear()

    def give_slots(self, *numbers: int, snapshot: bool = True) -> None:
        """
        Put slots on the host.

        :param numbers: Their numbers.
        :type numbers: int
        :param snapshot: Whether they have their snapshot.
        :type snapshot: bool
        """
        self.install_multipass()
        self.vms.update({f"runnerd-{number}": snapshot for number in numbers})

    def host(self, image_timeout: float = 900) -> RunnerdHost:
        """
        :param image_timeout: How long to wait for another host's image.
        :type image_timeout: float
        :return: The code under test, on this host.
        :rtype: RunnerdHost
        """
        return RunnerdHost(HostSettings(self.settings, "host.json"), self.stop, image_timeout, self.paths)

    def install_multipass(self) -> None:
        """Put Multipass on the host, not held. Its daemon has run for long."""
        self.snaps["multipass"] = "-"
        client, revision = Path(self.paths.multipass), Path(self.paths.multipass_revision)
        for path in (client, revision):
            path.parent.mkdir(parents=True, exist_ok=True)
        client.write_text("the client")
        client.chmod(0o755)
        if not revision.is_symlink():
            revision.symlink_to("15319")
        self.units[MULTIPASSD] = ["active", "enabled"]
        self.multipassd_since = self.clock.now - 500

    def load_units(self) -> None:
        """Have systemd load the units' files, as they are now."""
        files = [Path(self.paths.units, name) for name in (RULES, RUNNERD)]
        self.loaded = {file.name: file.stat().st_mtime_ns for file in files if file.exists()}

    def make_image(self, content: str = "the image") -> None:
        """
        Put a slot image on the host that is newer than all it is made from.

        :param content: What it has. An empty file is none.
        :type content: str
        """
        image = Path(self.paths.image)
        image.parent.mkdir(parents=True, exist_ok=True)
        image.parent.chmod(0o755)
        image.write_text(content)
        os.utime(image, (2_000_000_000, 2_000_000_000))

    def remember_a_start(self, record: bytes = StartRecord.DONE) -> None:
        """
        Write down that runnerd has started here.

        :param record: What a run of the command wrote.
        :type record: bytes
        """
        path = Path(self.paths.start_record)
        path.write_bytes(record)
        path.chmod(0o644)

    def run(self, start: bool = True, image_timeout: float = 900) -> None:
        """
        Run the command's code on the host.

        :param start: Whether to start runnerd in the end.
        :type start: bool
        :param image_timeout: How long to wait for another host's image.
        :type image_timeout: float
        """
        with ExitStack() as patches:
            for module in (deadline, multipass):
                patches.enter_context(mock.patch.object(module, "time", self.clock))
            patches.enter_context(
                mock.patch.object(runnerd_host, "HostCommands", lambda stop: FakeCommands(stop, self))
            )
            patches.enter_context(mock.patch.object(self.stop, "sleep", self._sleep))
            self.host(image_timeout).set_up(start)

    def ship(self, slots: int = 3) -> None:
        """
        Make it a host whose image came with runnerd, at an older commit, and with slots.

        :param slots: How many.
        :type slots: int
        """
        self.clone(commit="0123456789abcdef0123456789abcdef01234567")
        os.remove(os.path.join(self.paths.clone, "slot.yaml"))
        self.give_slots(*range(1, slots + 1))
        for name in (RULES, RUNNERD):
            shutil.copy(Path(self.paths.clone, "linux", name), self.paths.units)
        self.load_units()
        self.units[RULES] = ["active", "enabled"]

    def short(self, argv: Sequence[str]) -> str:
        """
        :param argv: A command.
        :type argv: Sequence
        :return: It in words: its program without the directory, and the host's paths without the test's directory.
        :rtype: str
        """
        assert os.path.isabs(argv[0]), argv
        return " ".join([os.path.basename(argv[0]), *argv[1:]]).replace(str(self.root), "")

    def try_to_run(self, caplog: pytest.LogCaptureFixture, **options: Any) -> Tuple[bool, str]:
        """
        Run the command's code on the host, which may fail.

        :param caplog: The log, which has only this run afterwards.
        :type caplog: pytest.LogCaptureFixture
        :param options: Options of :meth:`run`.
        :type options: Any
        :return: Whether it failed, and its last line.
        :rtype: tuple
        """
        caplog.clear()
        try:
            self.run(**options)
        except IHRunnerdHostError as err:
            return True, str(err)
        return False, caplog.messages[-1]

    # --- Private methods ---

    def _sleep(self, seconds: float) -> None:
        """
        Let time pass, as :meth:`StopSignals.sleep` does.

        :param seconds: How long.
        :type seconds: float
        """
        self.stop.check()
        self.clock.pass_time(seconds)

    # --- Private methods: the host's programs, each named after its own ---

    def _apt_get(self, arguments: List[str]) -> Said:
        """
        Install packages, or check that some can be. Neither goes past a dpkg that was cut off.

        :param arguments: Its arguments.
        :type arguments: list
        :return: Its exit code, and what it prints.
        :rtype: tuple
        """
        if "update" in arguments:
            return 0, ""
        if self.is_dpkg_at_work:
            self.is_dpkg_at_work = False
            self._dpkg(["--configure", "-a"])
        if (Path(self.paths.dpkg_journal) / "0000").exists():
            return 100, "E: dpkg was interrupted, you must manually run 'dpkg --configure -a' to correct the problem."
        if "install" in arguments:
            self.packages.update(arguments[arguments.index("install") + 1 :])
        return 0, ""

    def _dpkg(self, arguments: List[str]) -> Said:
        """
        Finish what a dpkg has left that was cut off.

        :param arguments: Its arguments.
        :type arguments: list
        :return: Its exit code, and what it prints.
        :rtype: tuple
        """
        assert arguments == ["--configure", "-a"]
        for entry in Path(self.paths.dpkg_journal).iterdir():
            entry.unlink()
        return 0, ""

    def _dpkg_query(self, arguments: List[str]) -> Said:
        """
        Say whether a package is installed.

        :param arguments: Its arguments.
        :type arguments: list
        :return: Its exit code, and what it prints.
        :rtype: tuple
        """
        return (0, "installed") if arguments[-1] in self.packages else (1, "no packages found matching it")

    def _git(self, arguments: List[str]) -> Said:
        """
        Clone runnerd, at its last commit, or check one out, or say which one it is.

        :param arguments: Its arguments.
        :type arguments: list
        :return: Its exit code, and what it prints.
        :rtype: tuple
        """
        if arguments[0] == "clone":
            self.clone(arguments[-1], "f" * 40)
            return 0, ""
        head = Path(arguments[1]) / ".git/HEAD"
        if arguments[2] == "checkout":
            head.write_text(arguments[-1])
            return 0, ""
        return 0, f"{head.read_text()}\n"

    def _ih_github(self, arguments: List[str]) -> Said:
        """
        Get the slot image, as ``ih-github runner-slot-image`` does: in place of any file, but of no directory.

        :param arguments: Its arguments.
        :type arguments: list
        :return: Its exit code, and what it prints.
        :rtype: tuple
        """
        assert Path(arguments[arguments.index("--config") + 1]).exists()
        Path(self.paths.image).unlink(missing_ok=True)
        self.make_image()
        return 0, "2026-12-26 00:00:00,000: INFO: the image is there"

    def _multipass(self, arguments: List[str]) -> Said:
        """
        List the VMs' snapshots. Without that option, there is nothing to list.

        :param arguments: Its arguments.
        :type arguments: list
        :return: Its exit code, and what it prints.
        :rtype: tuple
        """
        if "--snapshots" not in arguments:
            return 0, "No instances found.\n"
        rows = ["Instance,Snapshot,Parent,Comment"]
        rows += [f'{name},clean,,""' for name, snapshot in self.vms.items() if snapshot]
        return 0, "".join(f"{row}\n" for row in rows)

    def _python3(self, arguments: List[str]) -> Said:
        """
        Make the slots, as ``runnerd.py build --force`` does.

        :param arguments: Its arguments.
        :type arguments: list
        :return: Its exit code, and what it prints.
        :rtype: tuple
        """
        assert arguments[1:4] == ["build", "--force", "--config"]
        assert Path(self.paths.image).read_text() == "the image"
        self.vms = {f"runnerd-{number}": True for number in range(1, self.settings["slots"] + 1)}
        return 0, ""

    def _rm(self, arguments: List[str]) -> Said:
        """
        Remove a directory.

        :param arguments: Its arguments.
        :type arguments: list
        :return: Its exit code, and what it prints.
        :rtype: tuple
        """
        shutil.rmtree(arguments[-1])
        return 0, ""

    def _runnerd_check_names(self, arguments: List[str]) -> Said:
        """
        Say that Multipass's names are those that the rules expect.

        :param arguments: Its arguments.
        :type arguments: list
        :return: Its exit code, and what it prints.
        :rtype: tuple
        """
        assert not arguments
        return 0, "the names are those"

    def _snap(self, arguments: List[str]) -> Said:
        """
        Install Multipass, hold it, or list the snaps.

        :param arguments: Its arguments.
        :type arguments: list
        :return: Its exit code, and what it prints.
        :rtype: tuple
        """
        if arguments[0] == "install":
            self.install_multipass()
            self.multipassd_since = self.clock.now
        if arguments[0] == "refresh":
            self.snaps["multipass"] = "held"
        if arguments[0] == "list":
            rows = [f"{name}  1.16.1  15319  latest/stable  canonical**  {notes}" for name, notes in self.snaps.items()]
            return 0, "".join(f"{row}\n" for row in ["Name  Version  Rev  Tracking  Publisher  Notes", *rows])
        return 0, ""

    def _systemctl(self, arguments: List[str]) -> Said:
        """
        Load the units, say what one is, or start, enable or unmask it.

        :param arguments: Its arguments.
        :type arguments: list
        :return: Its exit code, and what it prints.
        :rtype: tuple
        """
        if arguments[0] == "daemon-reload":
            self.load_units()
            return 0, ""
        name = arguments[-1]
        unit = self.units.get(name, ["inactive", ""])
        path = Path(self.paths.units, name)
        is_there = path.exists() or name == MULTIPASSD
        if arguments[0] == "show":
            load = "loaded" if name in self.loaded or name == MULTIPASSD else "not-found"
            stale = path.exists() and self.loaded.get(name) != path.stat().st_mtime_ns
            # Of a unit that isn't active, systemd soon forgets when it was.
            since = self.multipassd_since if name == MULTIPASSD else 900 * (unit[0] in ("active", "reloading"))
            return 0, (
                f"ActiveEnterTimestampMonotonic={int(since * 1_000_000)}\n"
                f"ActiveState={unit[0] if is_there else 'inactive'}\n"
                f"LoadState={load}\nNeedDaemonReload={'yes' if load == 'loaded' and stale else 'no'}\n"
                f"UnitFileState={unit[1] if is_there else ''}\n"
            )
        if not is_there:
            return 1, f"Unit {name} does not exist"
        if unit[1] == "masked" and arguments[0] != "unmask":
            return 1, f"Unit {name} is masked"
        if arguments[0] == "start":
            unit[0] = "active"
        else:
            unit[1] = {"enable": "enabled", "unmask": "disabled"}[arguments[0]]
        return 0, ""
