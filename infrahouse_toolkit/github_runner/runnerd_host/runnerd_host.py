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
    IHRunnerdHostNotStarted,
    IHRunnerdHostRefused,
    IHRunnerdHostStepError,
)
from infrahouse_toolkit.github_runner.runnerd_host.commands import HostCommands
from infrahouse_toolkit.github_runner.runnerd_host.deadline import Deadline
from infrahouse_toolkit.github_runner.runnerd_host.multipass import Multipass
from infrahouse_toolkit.github_runner.runnerd_host.paths import HostPaths
from infrahouse_toolkit.github_runner.runnerd_host.settings import HostSettings
from infrahouse_toolkit.github_runner.runnerd_host.steps import HostSteps, Step
from infrahouse_toolkit.github_runner.runnerd_host.unit import SystemdUnit
from infrahouse_toolkit.github_runner.slot_image.stop import StopSignals
from infrahouse_toolkit.lock.exceptions import LockAcquireError
from infrahouse_toolkit.lock.system import SystemLock

LOG = getLogger(__name__)


class HostState(Enum):
    """What a run found on the host, in words for the log."""

    #: runnerd is up. Whatever became of the slots, they are its own.
    UP = "runnerd is up"
    #: A run was killed between runnerd's start and its unit's enabling.
    UP_NOT_ENABLED = "runnerd is up, and its unit isn't enabled yet"
    #: runnerd isn't up, and has never started here. The host lacks slots.
    MISSING = "this host has to make its slots"
    #: runnerd isn't up. The host has all slots, from the slot image, whose file is there.
    MADE = "this host has made its slots"
    #: runnerd isn't up. The host has all slots, and no slot image: they came with the image that it booted.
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
        self._paths = paths
        self._commands = HostCommands(stop)
        self._multipass = Multipass(self._commands, paths, stop)
        self._runnerd = SystemdUnit("runnerd.service", self._commands)
        self._steps = HostSteps(settings, paths, self._commands, self._multipass, image_timeout)

    # --- Public methods ---

    def set_up(self, start: bool = True) -> None:
        """
        Make the slots, if the host has to, and start runnerd. If there is nothing to do, do nothing.

        :param start: Whether to start runnerd in the end.
        :type start: bool
        :raises IHRunnerdHostError: If a step fails, if the host must not be touched, or if it can't be told whether it
            must not.
        :raises SystemExit: If a signal asked for a stop.
        """
        lock = SystemLock(self._paths.lock, blocking=False)
        with ExitStack() as held:
            try:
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
            try:
                self._set_up(start)
            except IHRunnerdHostError as err:
                if not self._is_terminating():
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

    def _is_terminating(self) -> bool:
        """
        :return: Whether the host's drain has begun. It makes its marker first, and then stops runnerd. The Auto Scaling
            group can end the host at any moment then.
        :rtype: bool
        """
        return os.path.lexists(self._settings["terminating_marker"])

    def _look(self, deadline: Deadline) -> HostState:
        """
        Look at the host, and check that it is one to go on with.

        :param deadline: The time it has.
        :type deadline: Deadline
        :return: What was found.
        :rtype: HostState
        :raises IHRunnerdHostNotStarted: If runnerd is stopping, or if a slot is gone since it has started.
        :raises IHRunnerdHostRefused: If the host's image has runnerd, but not every slot.
        :raises IHRunnerdHostSettingsError: If the host needs settings for its slot image that aren't there.
        :raises IHRunnerdHostUnknown: If systemd or Multipass doesn't say.
        """
        unit = self._runnerd.look(deadline)
        if unit.is_up:
            return HostState.UP if unit.is_enabled else HostState.UP_NOT_ENABLED
        if unit.is_stopping:
            raise IHRunnerdHostNotStarted("runnerd isn't started: it is stopping. Run this again once it has ended")
        lacking = self._multipass.lacking(*self._settings.slots, deadline)
        lacks = f"lacks {', '.join(lacking)}, or its snapshot '{self._multipass.SNAPSHOT}'"
        if lacking and unit.has_started:
            raise IHRunnerdHostNotStarted(
                f"runnerd isn't started: this host {lacks}. runnerd has started here before, so nothing makes its "
                f"slots again: replace the host"
            )
        if lacking and os.path.lexists(self._paths.clone) and not os.path.isdir(self._paths.records):
            raise IHRunnerdHostRefused(
                f"this host's image has runnerd, in {self._paths.clone}, but {lacks}. An image has to have every slot "
                f"that the settings ask for, or no runnerd: the host then makes its slots. Nothing was changed"
            )
        if not lacking and not os.path.lexists(self._paths.image):
            return HostState.SHIPPED
        self._settings.check_slot_image()
        return HostState.MISSING if lacking else HostState.MADE

    def _plan(self, state: HostState) -> List[Step]:
        """
        :param state: What was found on the host.
        :type state: HostState
        :return: What is to be done before runnerd's start, in this order.
        :rtype: list
        """
        if state in (HostState.UP, HostState.UP_NOT_ENABLED):
            return []
        if state is not HostState.MISSING:
            return [self._steps.rules(), self._steps.runnerd_config(from_slot_image=state is HostState.MADE)]
        # The order of runnerd's README.
        return [
            *self._steps.before_the_clone(),
            *self._steps.runnerd(),
            self._steps.rules(),
            # Before the first slot: under other names the rules filter nothing.
            self._steps.names(),
            *self._steps.image(),
            self._steps.runnerd_config(from_slot_image=True),
            self._steps.slots(),
        ]

    def _set_up(self, start: bool) -> None:
        """
        Do what :meth:`set_up` does, with the lock.

        :param start: Whether to start runnerd in the end.
        :type start: bool
        """
        if self._is_terminating():
            LOG.info("This host is terminating, and is left alone.")
            return
        state = self._time("look at the host", self.LOOK_SECONDS, self._look)
        steps = self._plan(state)
        if start and state is not HostState.UP:
            steps.append(self._steps.start())
        if not steps:
            LOG.info("There is nothing to do.")
            return
        for step in steps:
            if self._is_terminating():
                LOG.info("This host is terminating, and is left alone.")
                return
            self._time(step.name, step.limit, partial(self._do, step))
        LOG.info("runnerd is started." if start else "runnerd isn't started, since --no-start asks for that.")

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
        except SystemExit:
            LOG.error("%s: ended by %s after %.0f s", name, self._stop.name, deadline.passed)
            raise
        except (IHRunnerdHostCommandError, OSError) as err:
            raise IHRunnerdHostStepError(
                f"{name}: failed after {deadline.passed:.0f} s, of {limit:.0f} at most: {err}. A new run goes on from "
                f"this step"
            ) from err
        except IHRunnerdHostError as err:
            raise IHRunnerdHostStepError(f"{name}: failed after {deadline.passed:.0f} s: {err}") from err
        LOG.info("%s: %s (%.0f s)", name, result, deadline.passed)
        return result
