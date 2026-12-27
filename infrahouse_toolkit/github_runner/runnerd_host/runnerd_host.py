"""
Sets a runnerd host up: its slots, then runnerd.
"""

import os
from contextlib import ExitStack
from enum import Enum
from functools import partial
from logging import getLogger
from typing import Callable, List

from infrahouse_toolkit.github_runner.exceptions import (
    IHRunnerdHostBusy,
    IHRunnerdHostCommandError,
    IHRunnerdHostError,
    IHRunnerdHostFileError,
    IHRunnerdHostNotStarted,
    IHRunnerdHostRefused,
    IHRunnerdHostSettingsError,
    IHRunnerdHostStepError,
    IHRunnerdHostTerminating,
)
from infrahouse_toolkit.github_runner.runnerd_host.commands import HostCommands
from infrahouse_toolkit.github_runner.runnerd_host.configs import RunnerdConfigs
from infrahouse_toolkit.github_runner.runnerd_host.deadline import Deadline
from infrahouse_toolkit.github_runner.runnerd_host.drain import Drain
from infrahouse_toolkit.github_runner.runnerd_host.files import HostFiles
from infrahouse_toolkit.github_runner.runnerd_host.multipass import Multipass
from infrahouse_toolkit.github_runner.runnerd_host.paths import HostPaths
from infrahouse_toolkit.github_runner.runnerd_host.settings import HostSettings
from infrahouse_toolkit.github_runner.runnerd_host.start_record import (
    RunnerdUnit,
    StartRecord,
)
from infrahouse_toolkit.github_runner.runnerd_host.steps import HostSteps, Step
from infrahouse_toolkit.github_runner.slot_image.stop import StopSignals
from infrahouse_toolkit.lock.exceptions import LockAcquireError
from infrahouse_toolkit.lock.system import SystemLock

LOG = getLogger(__name__)


class HostState(Enum):
    """What a run found on the host, in words for the log."""

    #: runnerd is up. Whatever became of the slots, they are its own.
    UP = "runnerd is up"
    #: A run of this command has started runnerd, and ended before it had enabled its unit.
    UP_NOT_ENABLED = "runnerd is up, and its unit isn't enabled yet"
    #: runnerd isn't up, and may have started here before. The host has all slots.
    STARTED = "runnerd has started here before, and this host has its slots"
    #: runnerd isn't up, and has never started here. The host lacks slots.
    MISSING = "this host has to make its slots"
    #: runnerd has never started here. The host has all slots, from the slot image, whose file is there.
    MADE = "this host has made its slots"
    #: runnerd has never started here. The host has all slots, and no slot image: they came with the image that it
    #: booted.
    SHIPPED = "this host's image came with its slots"

    def __str__(self) -> str:
        """
        :return: It in words.
        :rtype: str
        """
        return self.value


class RunnerdHost:  # pylint: disable=too-few-public-methods,too-many-instance-attributes
    """
    A host that is to run runnerd.

    :param settings: Its settings.
    :type settings: HostSettings
    :param stop: The signals that end the run, inside their ``with`` block.
    :type stop: StopSignals
    :param image_timeout: How long to wait for another host's slot image, in seconds.
    :type image_timeout: float
    :param paths: Where the host has things.
    :type paths: HostPaths
    """

    #: How long the look at the host may take, in seconds: 30 for systemd's answer, and 120 for Multipass's.
    LOOK_SECONDS = 150

    def __init__(
        self, settings: HostSettings, stop: StopSignals, image_timeout: float, paths: HostPaths = HostPaths()
    ) -> None:
        self._settings = settings
        self._stop = stop
        self._image_timeout = image_timeout
        self._paths = paths
        self._files = HostFiles(stop)
        self._commands = HostCommands(stop)
        self._multipass = Multipass(self._commands, paths, stop)
        self._configs = RunnerdConfigs(settings, paths)
        self._start_record = StartRecord(paths.start_record, self._files)
        self._runnerd = RunnerdUnit(self._commands, self._start_record)

    # --- Public methods ---

    def set_up(self, start: bool = True) -> None:
        """
        Make the slots, if the host has to, and start runnerd. If there is nothing to do, do nothing.

        :param start: Whether to start runnerd in the end.
        :type start: bool
        :raises IHRunnerdHostError: If the settings are wrong, if a step fails, if the host must not be touched, or if
            it can't be told whether it must not.
        :raises SystemExit: If a signal asked for a stop.
        """
        self._settings.check_for_look()
        lock = SystemLock(self._paths.lock, blocking=False)
        with ExitStack() as held:
            try:
                if HostFiles.exists(self._paths.lock) and not os.path.isfile(self._paths.lock):
                    # The opening of a named pipe would wait for ever.
                    raise IHRunnerdHostError(f"Nothing was changed: {self._paths.lock} isn't a file. Remove it.")
                held.enter_context(lock)
            except LockAcquireError as err:
                raise IHRunnerdHostBusy(
                    f"Nothing was changed: another run of this command is at work on this host, or a command that a "
                    f"killed run has left. 'fuser -v {self._paths.lock}' shows it."
                ) from err
            except OSError as err:
                raise IHRunnerdHostError(f"Nothing was changed: only root can set a host up: {err}.") from err
            # A run that is killed leaves its command, which goes on. The lock is that command's too.
            self._commands.share(lock.fileno())
            drain = Drain(self._settings["terminating_marker"])
            try:
                self._set_up(start, drain)
            except IHRunnerdHostTerminating:
                LOG.info("This host is terminating, and is left alone.")
            except IHRunnerdHostError as err:
                if not drain.has_begun:
                    raise
                LOG.info("This host is terminating, and is left alone. It ended this run: %s", err)

    # --- Private methods ---

    def _do(self, step: Step, deadline: Deadline) -> str:
        """
        Do a step, unless the host has what it makes.

        :param step: The step.
        :type step: Step
        :param deadline: The time it has.
        :type deadline: Deadline
        :return: What came of it, for the log.
        :rtype: str
        :raises IHRunnerdHostCommandError: If it fails.
        """
        if step.is_made is not None and step.is_made(deadline):
            return "nothing to do"
        step.make(deadline)
        if step.is_made is not None and not step.is_made(deadline):
            raise IHRunnerdHostCommandError("it succeeded, but the host doesn't have what it makes")
        return "done"

    def _look(self, deadline: Deadline) -> HostState:
        """
        Look at the host, and check that it is one to go on with, and that its settings are right for it.

        :param deadline: The time it has.
        :type deadline: Deadline
        :return: What was found.
        :rtype: HostState
        :raises IHRunnerdHostSettingsError: If a setting is missing or wrong that this host needs. If the look failed
            too, the message begins with why.
        :raises IHRunnerdHostError: If the host is one to leave alone, or doesn't say what it is: see :meth:`_state`.
        """
        try:
            state = self._state(deadline)
        except (IHRunnerdHostError, OSError) as err:
            # Wrong settings are to be mended in any case, and a run that names them last would be one run too many.
            try:
                self._settings.check()
            except IHRunnerdHostSettingsError as wrong:
                raise IHRunnerdHostSettingsError(f"{err}. {wrong}") from err
            raise
        self._settings.check(for_slot_image=state in (HostState.MISSING, HostState.MADE))
        return state

    def _plan(self, state: HostState, start: bool) -> List[Step]:
        """
        :param state: What was found on the host.
        :type state: HostState
        :param start: Whether to start runnerd in the end.
        :type start: bool
        :return: What is to be done, in this order.
        :rtype: list
        """
        steps = HostSteps(
            self._settings, self._paths, self._files, self._commands, self._multipass, self._image_timeout
        )
        starting = [steps.start()] if start else []
        if state is HostState.UP:
            return []
        if state is HostState.UP_NOT_ENABLED:
            return [steps.enabling()] if start else []
        if state is HostState.STARTED:
            # What runnerd ran with stays as it is. Its unit requires the rules', so systemd loads those first.
            return starting
        if state in (HostState.MADE, HostState.SHIPPED):
            return [steps.rules(), steps.runnerd_config(from_slot_image=state is HostState.MADE), *starting]
        # The order of runnerd's README.
        return [
            *steps.before_the_clone(),
            *steps.runnerd(),
            steps.rules(),
            # Before the first slot: under other names the rules filter nothing.
            steps.names(),
            *steps.image(),
            steps.runnerd_config(from_slot_image=True),
            steps.slots(),
            *starting,
        ]

    def _set_up(self, start: bool, drain: Drain) -> None:
        """
        Do what :meth:`set_up` does, with the lock.

        :param start: Whether to start runnerd in the end.
        :type start: bool
        :param drain: The host's drain.
        :type drain: Drain
        :raises IHRunnerdHostTerminating: If it has begun.
        """
        drain.check()
        state = self._time("look at the host", self.LOOK_SECONDS, self._look)
        steps = self._plan(state, start)
        if not steps:
            LOG.info("There is nothing to do.")
            return
        for step in steps:
            drain.check()
            self._time(step.name, step.limit, partial(self._do, step))
        LOG.info("runnerd is started." if start else "runnerd isn't started, since --no-start asks for that.")

    def _state(self, deadline: Deadline) -> HostState:
        """
        :param deadline: The time it has.
        :type deadline: Deadline
        :return: What the host is.
        :rtype: HostState
        :raises IHRunnerdHostNotStarted: If runnerd is stopping, or if a slot is gone since it has started.
        :raises IHRunnerdHostRefused: If the host's image has runnerd, but not every slot.
        :raises IHRunnerdHostUnknown: If systemd or Multipass doesn't say, or runnerd's config, once it has started.
        """
        unit = self._runnerd.look(deadline)
        if unit.is_up:
            return HostState.UP_NOT_ENABLED if self._start_record.lacks_enabling(unit, deadline) else HostState.UP
        if unit.is_stopping:
            raise IHRunnerdHostNotStarted("runnerd isn't started: it is stopping. Run this again once it has ended")
        has_started = unit.has_started or self._start_record.is_there
        # Once runnerd has started, it goes on with the config it has: other settings name other slots, not its own.
        lacking = self._multipass.lacking(*(self._configs if has_started else self._settings).slots, deadline)
        lacks = f"lacks {', '.join(lacking)}, or its snapshot '{self._multipass.SNAPSHOT}'"
        if has_started and lacking:
            raise IHRunnerdHostNotStarted(
                f"runnerd isn't started: this host {lacks}. runnerd has started here before, so nothing makes its "
                f"slots again: replace the host"
            )
        if has_started:
            return HostState.STARTED
        if lacking and HostFiles.exists(self._paths.clone) and not os.path.isdir(self._paths.records):
            raise IHRunnerdHostRefused(
                f"this host's image has runnerd, in {self._paths.clone}, but {lacks}. An image has to have every slot "
                f"that the settings ask for, or no runnerd: the host then makes its slots. Nothing was changed"
            )
        if lacking:
            return HostState.MISSING
        # An empty file, say, is no image, as in the step that gets one.
        return HostState.MADE if HostFiles.has_content(self._paths.image) else HostState.SHIPPED

    def _time(self, name: str, limit: float, work: Callable[[Deadline], object]) -> object:
        """
        Do a part of the run in the time that it has, and log when it begins and when it ends.

        :param name: What it does.
        :type name: str
        :param limit: The time it has, in seconds.
        :type limit: float
        :param work: Does it.
        :type work: Callable
        :return: What came of it.
        :rtype: object
        :raises IHRunnerdHostStepError: If it fails.
        :raises SystemExit: If a signal asked for a stop.
        """
        LOG.info("%s: begins", name)
        deadline = Deadline(limit)
        try:
            self._stop.check()
            result = work(deadline)
            # What came of it doesn't count if the time was over by then, or if a signal has come.
            self._stop.check()
            deadline.check()
        except SystemExit:
            LOG.error("%s: ended by %s after %.0f s", name, self._stop.name, deadline.passed)
            raise
        except IHRunnerdHostTerminating:
            raise
        except (IHRunnerdHostCommandError, IHRunnerdHostFileError, OSError) as err:
            raise IHRunnerdHostStepError(
                f"{name}: failed after {deadline.passed:.0f} s, of {limit:.0f} at most: {err}. A new run goes on from "
                f"this step"
            ) from err
        except IHRunnerdHostError as err:
            raise IHRunnerdHostStepError(f"{name}: failed after {deadline.passed:.0f} s: {err}") from err
        LOG.info("%s: %s (%.0f s)", name, result, deadline.passed)
        return result
