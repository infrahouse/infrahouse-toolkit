"""
The steps of a runnerd host's setup.
"""

import os
import signal
from dataclasses import dataclass
from functools import partial
from logging import getLogger
from typing import Callable, List, Optional

from infrahouse_toolkit.github_runner.exceptions import (
    IHRunnerdHostCommandError,
    IHRunnerdHostCommandTimeout,
    IHRunnerdHostFileError,
    IHRunnerdHostNotStarted,
)
from infrahouse_toolkit.github_runner.runnerd_host.clone import RunnerdClone
from infrahouse_toolkit.github_runner.runnerd_host.commands import Ending, HostCommands
from infrahouse_toolkit.github_runner.runnerd_host.configs import RunnerdConfigs
from infrahouse_toolkit.github_runner.runnerd_host.deadline import Deadline
from infrahouse_toolkit.github_runner.runnerd_host.drain import Drain
from infrahouse_toolkit.github_runner.runnerd_host.files import HostFiles
from infrahouse_toolkit.github_runner.runnerd_host.multipass import SNAP, Multipass
from infrahouse_toolkit.github_runner.runnerd_host.paths import HostPaths
from infrahouse_toolkit.github_runner.runnerd_host.settings import HostSettings
from infrahouse_toolkit.github_runner.runnerd_host.start_record import (
    RunnerdUnit,
    StartRecord,
)
from infrahouse_toolkit.github_runner.runnerd_host.unit import SYSTEMCTL, SystemdUnit

LOG = getLogger(__name__)

APT_GET = "/usr/bin/apt-get"
#: A host that has just booted may be upgrading its packages. With these, apt-get waits until that has ended.
APT_WAITS = ("-o", "DPkg::Lock::Timeout=300")
DPKG = "/usr/bin/dpkg"
DPKG_QUERY = "/usr/bin/dpkg-query"
PYTHON = "/usr/bin/python3"


@dataclass(frozen=True)
class Step:
    """
    One step of the setup.
    """

    #: What it does, for the log.
    name: str
    #: The time it has, its guard included, in seconds.
    limit: float
    #: Does it.
    make: Callable[[Deadline], None]
    #: Whether the host has what it makes. It is asked before the step, which then does nothing, and after it, when it
    #: has to be true. None: the step's command does nothing by itself if there is nothing to do.
    is_made: Optional[Callable[[Deadline], bool]] = None


class HostSteps:  # pylint: disable=too-many-instance-attributes
    """
    The steps, by what they make. The order is :class:`RunnerdHost`'s.

    Each one goes by what it makes, as the host has it. So a run after one that failed does only what is left.

    :param settings: The host's settings, checked for what it is.
    :type settings: HostSettings
    :param paths: Where the host has things.
    :type paths: HostPaths
    :param files: Reads and writes the host's files.
    :type files: HostFiles
    :param commands: Runs the steps' commands.
    :type commands: HostCommands
    :param multipass: The host's Multipass.
    :type multipass: Multipass
    :param image_timeout: How long to wait for another host's slot image, in seconds.
    :type image_timeout: float
    """

    PACKAGES = ("git", "nftables", "qemu-utils")
    #: How long dpkg may go on when its command is ended, in seconds. The packages take it about four on a new host.
    DPKG_SECONDS = 60
    #: What the slot image's step may take after its wait, in seconds: the image's ID (60), runnerd's build, which ends
    #: by itself within 3540, and the upload or the download (900).
    IMAGE_SECONDS = 4500
    #: How large a file of runnerd's clone may be that the host gets, in bytes.
    FILE_BYTES = 1024 * 1024
    #: How long the slots may take. ``runnerd.py build`` ends by itself within 2040 s, and Multipass is asked before
    #: and after it.
    SLOTS_SECONDS = 2400

    def __init__(  # pylint: disable=too-many-arguments
        self,
        settings: HostSettings,
        paths: HostPaths,
        files: HostFiles,
        commands: HostCommands,
        multipass: Multipass,
        image_timeout: float,
    ) -> None:
        self._settings = settings
        self._paths = paths
        self._files = files
        self._commands = commands
        self._multipass = multipass
        self._image_timeout = image_timeout
        self._clone = RunnerdClone(paths.clone, settings["runnerd_commit"], commands)
        self._configs = RunnerdConfigs(settings, paths)
        self._start_record = StartRecord(paths.start_record, files)
        self._runnerd = RunnerdUnit(commands, self._start_record)
        self._rules = SystemdUnit("runnerd-slot-rules.service", commands)
        self._drain = Drain(settings["terminating_marker"])

    # --- Public methods ---

    def before_the_clone(self) -> List[Step]:
        """
        :return: The host's records, Multipass and the packages.
        :rtype: list
        """
        return [
            # First, since it says that the clone is the host's own, and not its image's.
            self._directory("make the directory of the host's records", self._paths.records),
            # Not `cloud-init status --wait`: on a host this runs in cloud-init, which would wait for itself.
            Step("wait for snapd", 300, self._command(SNAP, "wait", "system", "seed.loaded")),
            Step(
                "install the Multipass snap",
                900,
                self._command(SNAP, "install", "multipass"),
                lambda deadline: self._multipass.notes(deadline) is not None,
            ),
            # A refresh restarts multipassd, and with it runnerd.
            Step(
                "hold the Multipass snap",
                60,
                self._command(SNAP, "refresh", "--hold", "multipass"),
                lambda deadline: "held" in (self._multipass.notes(deadline) or []),
            ),
            Step("wait for multipassd", 360, lambda deadline: self._multipass.wait_for_daemon(300, deadline)),
            Step("install the packages", 600, self._install_packages, self._has_packages),
        ]

    def enabling(self) -> Step:
        """
        :return: The enabling of runnerd's unit, for a run that ended between runnerd's start and that.
        :rtype: Step
        """
        return Step("enable runnerd's unit", 90, self._enable)

    def image(self) -> List[Step]:
        """
        :return: The slot image, and what it is made from.
        :rtype: list
        """
        return [
            self._file("write image.json", self._paths.image_config, self._configs.image(os.cpu_count() or 1)),
            self._directory("make the slot image's directory", os.path.dirname(self._paths.image)),
            Step(
                "get the slot image",
                self._image_timeout + self.IMAGE_SECONDS,
                self._command(
                    self._paths.toolkit,
                    "runner-slot-image",
                    "--bucket",
                    self._settings["slot_image_bucket"],
                    "--region",
                    self._settings["aws_region"],
                    "--config",
                    self._paths.image_config,
                    "--output",
                    self._paths.image,
                    "--runnerd",
                    self._paths.script,
                    "--timeout",
                    f"{self._image_timeout:g}",
                ),
                self._has_image,
            ),
        ]

    def names(self) -> Step:
        """
        :return: The check of the names that Multipass gives its bridge and the slots' ports. Under others the slots'
            firewall rules filter nothing.
        :rtype: Step
        """
        return Step("check Multipass's names", 600, self._check_names, self._has_checked_names)

    def rules(self) -> Step:
        """
        :return: The slots' firewall rules, loaded now and at each boot.
        :rtype: Step
        """
        return Step("load the slots' firewall rules", 60, self._load_rules, self._has_rules)

    def runnerd(self) -> List[Step]:
        """
        :return: runnerd's clone, and what the host has from it: the slots' firewall rules, their loader and the units.
        :rtype: list
        """
        return [
            Step("clone runnerd", 360, self._clone.make, self._clone.is_there),
            Step("install the units and the slots' firewall rules", 30, self._install_files, self._has_files),
            Step("load the units", 60, self._command(SYSTEMCTL, "daemon-reload"), self._has_units),
        ]

    def runnerd_config(self, from_slot_image: bool) -> Step:
        """
        :param from_slot_image: Whether the host's slots are made from the slot image.
        :type from_slot_image: bool
        :return: runnerd's config.
        :rtype: Step
        """
        return self._file("write runnerd.json", self._paths.runnerd_config, self._configs.runnerd(from_slot_image))

    def slots(self) -> Step:
        """
        :return: The slots.
        :rtype: Step
        """
        return Step("make the slots", self.SLOTS_SECONDS, self._make_slots, self._has_slots)

    def start(self) -> Step:
        """
        :return: The look for the slots and runnerd's start.
        :rtype: Step
        """
        return Step("start runnerd", 240, self._start)

    # --- Private methods ---

    def _check_names(self, deadline: Deadline) -> None:
        """
        :param deadline: The time it has.
        :type deadline: Deadline
        """
        # What the check says holds for the Multipass that it asked. It leaves nothing to see, so that is written down.
        revision = self._multipass.revision
        self._commands.do(os.path.join(self._paths.clone, "linux", "runnerd-check-names"), deadline=deadline)
        self._files.write(self._paths.names_record, f"{revision}\n".encode(), 0o644, deadline)

    def _command(self, *argv: str) -> Callable[[Deadline], None]:
        """
        :param argv: A command.
        :type argv: str
        :return: A step that runs it, and nothing else.
        :rtype: Callable
        """
        return lambda deadline: self._commands.do(*argv, deadline=deadline)

    def _directory(self, name: str, path: str) -> Step:
        """
        :param name: The step's name.
        :type name: str
        :param path: A directory.
        :type path: str
        :return: The step that makes it.
        :rtype: Step
        """
        return Step(
            name,
            30,
            lambda deadline: self._files.make_directory(path, 0o755, deadline),
            lambda deadline: self._files.has_directory(path, 0o755, deadline),
        )

    def _enable(self, deadline: Deadline) -> None:
        """
        Enable runnerd's unit, which has been started: at the host's next boot, runnerd starts by itself.

        :param deadline: The time it has.
        :type deadline: Deadline
        :raises IHRunnerdHostNotStarted: If runnerd isn't up, or if its unit isn't enabled in the end.
        """
        unit = self._runnerd.look(deadline)
        if unit.active == "inactive":
            raise IHRunnerdHostNotStarted(
                "runnerd isn't started: systemd has skipped it, or it has stopped. See 'systemctl status runnerd'"
            )
        if not unit.is_enabled:
            self._runnerd.do("enable", deadline=deadline)
            unit = self._runnerd.look(deadline)
            if not unit.is_enabled:
                raise IHRunnerdHostNotStarted(
                    f"runnerd's unit isn't enabled after 'systemctl enable': systemd calls it {unit.file or 'absent'}"
                )
        self._start_record.finish(deadline)
        if not unit.is_up:
            raise IHRunnerdHostNotStarted(
                f"runnerd is {unit.active} right after its start. See 'journalctl -u runnerd'"
            )

    def _file(self, name: str, path: str, content: bytes) -> Step:
        """
        :param name: The step's name.
        :type name: str
        :param path: A file of runnerd's configuration.
        :type path: str
        :param content: What it is to have.
        :type content: bytes
        :return: The step that writes it.
        :rtype: Step
        """

        def _write(deadline: Deadline) -> None:
            """
            Write the file, and make its directory first.

            :param deadline: The time it has.
            :type deadline: Deadline
            """
            self._files.make_directory(self._paths.etc, 0o755, deadline)
            self._files.write(path, content, 0o644, deadline)

        return Step(name, 30, _write, lambda deadline: self._files.has(path, content, 0o644, deadline))

    def _finish_dpkg(self, do: Callable[..., None]) -> None:
        """
        Finish what a dpkg has left that was cut off. If none was, this does nothing.

        :param do: Runs a command in the step's time, with the variables that the packages' scripts need.
        :type do: Callable
        """
        try:
            # No SIGINT: dpkg would die of it.
            do(DPKG, "--configure", "-a", ending=Ending(self.DPKG_SECONDS))
        except IHRunnerdHostCommandTimeout:
            raise
        except IHRunnerdHostCommandError as err:
            # It can't finish a package of which it has a half only. It has done the rest then, and the install gets
            # that package anew.
            LOG.warning("%s", err)

    def _from_clone(self) -> List[tuple]:
        """
        :return: The files that the host has from runnerd's clone: each with its content and its permissions.
        :rtype: list
        """
        files = []
        for path, mode in [
            (os.path.join(self._paths.etc, "slots.nft"), 0o644),
            (os.path.join(self._paths.etc, "slots-bridge-name.nft"), 0o644),
            (os.path.join(self._paths.etc, "slots-bridge-ports.nft"), 0o644),
            (self._paths.rules_loader, 0o755),
            (os.path.join(self._paths.units, self._rules.name), 0o644),
            (os.path.join(self._paths.units, self._runnerd.name), 0o644),
        ]:
            source = os.path.join(self._paths.clone, "linux", os.path.basename(path))
            files.append((path, self._files.read(source, self.FILE_BYTES), mode))
        return files

    def _has_checked_names(self, deadline: Deadline) -> bool:
        """
        :param deadline: The time it has.
        :type deadline: Deadline
        :return: Whether the check has passed for the Multipass that the host has now.
        :rtype: bool
        """
        return self._files.has(self._paths.names_record, f"{self._multipass.revision}\n".encode(), 0o644, deadline)

    def _has_files(self, deadline: Deadline) -> bool:
        """
        :param deadline: The time it has.
        :type deadline: Deadline
        :return: Whether the host has the clone's files.
        :rtype: bool
        """
        return all(self._files.has(*file, deadline) for file in self._from_clone())

    def _has_image(self, _: Deadline) -> bool:
        """
        :param _: The time it has.
        :type _: Deadline
        :return: Whether the host's slot image is newer than all it is made from. It gets its name once it is whole.
            Whatever else has its name, such as an empty file, is no image, and is replaced by one.
        :rtype: bool
        :raises IHRunnerdHostFileError: If a directory is there: no file can take its place.
        """
        image = self._paths.image
        if os.path.isdir(image) and not os.path.islink(image):
            raise IHRunnerdHostFileError(f"{image} is a directory, where the slot image has to be. Remove it")
        if not HostFiles.has_content(image):
            return False
        written = os.stat(image).st_mtime_ns
        inputs = (self._paths.image_config, self._paths.base_yaml, self._paths.script)
        return all(written > os.stat(path).st_mtime_ns for path in inputs)

    def _has_packages(self, deadline: Deadline) -> bool:
        """
        :param deadline: The time it has.
        :type deadline: Deadline
        :return: Whether the packages are installed, and no dpkg was cut off. It does more once they are: one that was
            cut off then has every apt-get on the host refuse to work, and leaves the packages installed.
        :rtype: bool
        """
        # 1 is dpkg-query's code for a package that it doesn't know. Its failures are 2.
        query = (DPKG_QUERY, "--show", "--showformat=${db:Status-Status}")
        if any(
            self._commands.ask(*query, package, deadline=deadline, answers=(0, 1)).stdout != "installed"
            for package in self.PACKAGES
        ):
            return False
        if not any(name.isdigit() for name in os.listdir(self._paths.dpkg_journal)):
            return True
        # A dpkg may be at work right now. apt-get waits until it has ended. It exits 100 if one was cut off.
        return self._commands.ask(APT_GET, *APT_WAITS, "check", deadline=deadline, answers=(0, 100)).code == 0

    def _has_rules(self, deadline: Deadline) -> bool:
        """
        :param deadline: The time it has.
        :type deadline: Deadline
        :return: Whether the rules' unit is up, and enabled.
        :rtype: bool
        """
        unit = self._rules.look(deadline)
        return unit.is_up and unit.is_enabled

    def _has_slots(self, deadline: Deadline) -> bool:
        """
        :param deadline: The time it has.
        :type deadline: Deadline
        :return: Whether the host has every slot, each with its snapshot.
        :rtype: bool
        """
        return not self._multipass.lacking(*self._configs.slots, deadline)

    def _has_units(self, deadline: Deadline) -> bool:
        """
        :param deadline: The time it has.
        :type deadline: Deadline
        :return: Whether systemd has loaded both units, as their files are now.
        :rtype: bool
        """
        looks = [unit.look(deadline) for unit in (self._rules, self._runnerd)]
        return all(look.load == "loaded" and not look.needs_reload for look in looks)

    def _install_files(self, deadline: Deadline) -> None:
        """
        :param deadline: The time it has.
        :type deadline: Deadline
        """
        self._files.make_directory(self._paths.etc, 0o755, deadline)
        for file in self._from_clone():
            self._files.write(*file, deadline)

    def _install_packages(self, deadline: Deadline) -> None:
        """
        :param deadline: The time it has.
        :type deadline: Deadline
        """
        environment = {
            "DEBIAN_FRONTEND": "noninteractive",
            # needrestart, which apt runs after an install, restarts what uses a library that was upgraded: multipassd
            # too.
            "NEEDRESTART_SUSPEND": "1",
        }
        do = partial(self._commands.do, deadline=deadline, environment=environment)
        # On SIGINT, apt-get lets its dpkg finish what it is at. If none is at work, it ends at once.
        ending = Ending(self.DPKG_SECONDS, signal.SIGINT)
        install = partial(do, APT_GET, "--yes", *APT_WAITS, "install", *self.PACKAGES, ending=ending)
        try:
            install()
        except IHRunnerdHostCommandTimeout:
            raise
        except IHRunnerdHostCommandError:
            # If a dpkg was cut off, an earlier run's or anybody's, apt-get refuses to work until that is finished.
            self._finish_dpkg(do)
            # An image comes with lists of packages that are old, or with none.
            do(APT_GET, "update")
            install()

    def _load_rules(self, deadline: Deadline) -> None:
        """
        :param deadline: The time it has.
        :type deadline: Deadline
        """
        self._rules.do("enable", deadline=deadline)
        self._rules.do("start", deadline=deadline)

    def _make_slots(self, deadline: Deadline) -> None:
        """
        :param deadline: The time it has.
        :type deadline: Deadline
        :raises IHRunnerdHostNotStarted: If somebody has started runnerd since the run began.
        """
        if self._runnerd.look(deadline).has_started:
            raise IHRunnerdHostNotStarted("runnerd has started since this run began, so nothing makes its slots again")
        # --force: without it, runnerd takes a slot that exists for a built one, also one that a build which failed has
        # left without its snapshot. No job has run here, so all slots are made anew.
        self._commands.do(
            PYTHON, self._paths.script, "build", "--force", "--config", self._paths.runnerd_config, deadline=deadline
        )

    def _start(self, deadline: Deadline) -> None:
        """
        Look for the slots that runnerd's config names. If the host has every one, start runnerd and enable its unit.
        Nothing that was seen earlier lets it start.

        :param deadline: The time it has.
        :type deadline: Deadline
        :raises IHRunnerdHostNotStarted: If runnerd is stopping, if the host lacks a slot, or if runnerd isn't up after
            its start.
        :raises IHRunnerdHostTerminating: If the host's drain has begun. It may have done so during the look, which can
            take minutes.
        :raises IHRunnerdHostUnknown: If systemd, Multipass or runnerd's config doesn't say.
        """
        unit = self._runnerd.look(deadline)
        if unit.is_up:
            # It has started since the look at the host: by somebody else, or by itself after a crash.
            if self._start_record.lacks_enabling(unit, deadline):
                self._enable(deadline)
            return
        if unit.is_stopping:
            raise IHRunnerdHostNotStarted("runnerd isn't started: it is stopping. Run this again once it has ended")
        lacking = self._multipass.lacking(*self._configs.slots, deadline)
        if lacking:
            raise IHRunnerdHostNotStarted(
                f"runnerd isn't started: this host lacks {', '.join(lacking)}, or its snapshot "
                f"'{self._multipass.SNAPSHOT}'"
            )
        self._drain.check()
        # From here on runnerd may start, whatever becomes of this run. If its unit is enabled, nothing is left to do
        # after that, and the record is there for good.
        if not (unit.is_enabled and self._start_record.is_there):
            self._start_record.ask(deadline)
        if unit.is_masked:
            self._runnerd.do("unmask", deadline=deadline)
        self._drain.check()
        # A stop may have begun since the look: systemd then refuses the start, which would otherwise wait for the
        # stop's end, with nobody to look for the slots.
        self._runnerd.do("start", "--job-mode=fail", deadline=deadline)
        self._enable(deadline)
