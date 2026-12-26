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

from infrahouse_toolkit.github_runner.exceptions import IHRunnerdHostCommandTimeout
from infrahouse_toolkit.github_runner.runnerd_host import (
    deadline,
    multipass,
    runnerd_host,
)
from infrahouse_toolkit.github_runner.runnerd_host.commands import HostCommands
from infrahouse_toolkit.github_runner.runnerd_host.paths import HostPaths
from infrahouse_toolkit.github_runner.runnerd_host.runnerd_host import RunnerdHost
from infrahouse_toolkit.github_runner.runnerd_host.settings import HostSettings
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
    ) -> int:
        """Run a command: see :meth:`HostCommands._run`."""
        self._check()
        host = self._host
        host.environments[tuple(argv)] = dict(environment)
        (host.done if stderr is None else host.asked).append(host.short(argv))
        seconds = next((time for words, time in host.seconds.items() if words in host.short(argv)), 0)
        if seconds >= deadline.left:
            host.clock.pass_time(deadline.left)
            raise IHRunnerdHostCommandTimeout(f"{' '.join(argv)} took too long, and was ended")
        host.clock.pass_time(seconds)
        code, said = host.answer(argv)
        (stdout if code == 0 or stderr is None else stderr)(said.encode())
        self._check()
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
        #: What a command that has these words does instead: it exits with that code, and prints that.
        self.faults: Dict[str, Said] = {}
        #: What happens just before a command that has these words. Once.
        self.before: Dict[str, Callable[[], object]] = {}
        #: How long a command takes that has these words, in seconds.
        self.seconds: Dict[str, float] = {}
        self.snaps: Dict[str, str] = {"core22": "base"}
        self.packages: Set[str] = {"git"}
        #: The VMs, and whether they have their snapshot.
        self.vms: Dict[str, bool] = {}
        #: The units' ActiveState and UnitFileState. A unit without a file isn't there.
        self.units: Dict[str, List[str]] = {RUNNERD: ["inactive", "disabled"], RULES: ["inactive", "disabled"]}
        #: The units that systemd has loaded, each with its file's time then.
        self.loaded: Dict[str, int] = {}
        self.multipassd_since = 0.0
        for path in (self.paths.units, self.paths.etc, self.paths.rules_loader, self.paths.lock, self.paths.clone):
            os.makedirs(os.path.dirname(path), exist_ok=True)
        os.makedirs(self.paths.units, exist_ok=True)

    # --- Public properties ---

    @property
    def tree(self) -> Dict[str, Any]:
        """
        :return: Everything in the host's directory, but the command's lock: of a file its content, permissions and
            time, and of a directory its permissions.
        :rtype: dict
        """
        tree: Dict[str, Any] = {}
        for path in sorted(self.root.rglob("*")):
            status = path.lstat()
            if str(path) == self.paths.lock:
                continue
            content = path.read_bytes() if path.is_file() else None
            tree[str(path)] = (status.st_mode, content, status.st_mtime_ns if content is not None else None)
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

    def make_image(self) -> None:
        """Put a slot image on the host that is newer than all it is made from."""
        image = Path(self.paths.image)
        image.parent.mkdir(parents=True, exist_ok=True)
        image.parent.chmod(0o755)
        image.write_text("the image")
        os.utime(image, (2_000_000_000, 2_000_000_000))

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

    def host(self, image_timeout: float = 900) -> RunnerdHost:
        """
        :param image_timeout: How long to wait for another host's image.
        :type image_timeout: float
        :return: The code under test, on this host.
        :rtype: RunnerdHost
        """
        return RunnerdHost(HostSettings(self.settings, "host.json"), self.stop, image_timeout, self.paths)

    def short(self, argv: Sequence[str]) -> str:
        """
        :param argv: A command.
        :type argv: Sequence
        :return: It in words: its program without the directory, and the host's paths without the test's directory.
        :rtype: str
        """
        assert os.path.isabs(argv[0]), argv
        return " ".join([os.path.basename(argv[0]), *argv[1:]]).replace(str(self.root), "")

    # --- Private methods ---

    def _apt_get(self, arguments: List[str]) -> Said:
        """What ``apt-get`` does, as each method below that is named after a program."""
        if "install" in arguments:
            self.packages.update(arguments[arguments.index("install") + 1 :])
        return 0, ""

    def _dpkg_query(self, arguments: List[str]) -> Said:
        return (0, "installed") if arguments[-1] in self.packages else (1, "no packages found matching it")

    def _git(self, arguments: List[str]) -> Said:
        if arguments[0] == "clone":
            self.clone(arguments[-1], "f" * 40)
            return 0, ""
        head = Path(arguments[1]) / ".git/HEAD"
        if arguments[2] == "checkout":
            head.write_text(arguments[-1])
            return 0, ""
        return 0, f"{head.read_text()}\n"

    def _ih_github(self, arguments: List[str]) -> Said:
        assert Path(arguments[arguments.index("--config") + 1]).exists()
        self.make_image()
        return 0, "2026-12-26 00:00:00,000: INFO: the image is there"

    def _multipass(self, arguments: List[str]) -> Said:
        if "--snapshots" not in arguments:
            return 0, "No instances found.\n"
        rows = ["Instance,Snapshot,Parent,Comment"]
        rows += [f'{name},clean,,""' for name, snapshot in self.vms.items() if snapshot]
        return 0, "".join(f"{row}\n" for row in rows)

    def _python3(self, arguments: List[str]) -> Said:
        assert arguments[1:4] == ["build", "--force", "--config"]
        self.vms = {f"runnerd-{number}": True for number in range(1, self.settings["slots"] + 1)}
        return 0, ""

    def _runnerd_check_names(self, _: List[str]) -> Said:
        return 0, "the names are those"

    def _sleep(self, seconds: float) -> None:
        """
        :param seconds: How long to let pass.
        :type seconds: float
        """
        self.stop.check()
        self.clock.pass_time(seconds)

    def _snap(self, arguments: List[str]) -> Said:
        if arguments[0] == "install":
            self.install_multipass()
            self.multipassd_since = self.clock.now
        if arguments[0] == "refresh":
            self.snaps["multipass"] = "held"
        if arguments[0] == "list":
            rows = [f"{name}  1.16.1  15319  latest/stable  canonical**  {notes}" for name, notes in self.snaps.items()]
            return 0, "\n".join(["Name  Version  Rev  Tracking  Publisher  Notes", *rows]) if rows else ""
        return 0, ""

    def _systemctl(self, arguments: List[str]) -> Said:
        if arguments[0] == "daemon-reload":
            self.load_units()
            return 0, ""
        unit = self.units.get(arguments[-1], ["inactive", ""])
        path = Path(self.paths.units, arguments[-1])
        is_there = path.exists() or arguments[-1] == MULTIPASSD
        if arguments[0] == "show":
            load = "loaded" if arguments[-1] in self.loaded or arguments[-1] == MULTIPASSD else "not-found"
            stale = path.exists() and self.loaded.get(arguments[-1]) != path.stat().st_mtime_ns
            since = int(self.multipassd_since * 1_000_000) if arguments[-1] == MULTIPASSD else 0
            return 0, (
                f"ActiveEnterTimestampMonotonic={since}\nActiveState={unit[0] if is_there else 'inactive'}\n"
                f"LoadState={load}\nNeedDaemonReload={'yes' if load == 'loaded' and stale else 'no'}\n"
                f"UnitFileState={unit[1] if is_there else ''}\n"
            )
        if not is_there:
            return 1, f"Unit {arguments[-1]} does not exist"
        if arguments[0] == "start":
            unit[0] = "active"
        else:
            unit[1] = {"enable": "enabled", "unmask": "disabled"}[arguments[0]]
        return 0, ""

    # --- What a host can be, for the tests ---

    def finish_setup(self) -> None:
        """Make it a host that has made its slots, whose runnerd has started and serves."""
        self.run()
        self.asked.clear()
        self.done.clear()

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
