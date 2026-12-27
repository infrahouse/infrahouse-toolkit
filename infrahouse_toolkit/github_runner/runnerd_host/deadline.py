"""
The time that a step has.
"""

import time

from infrahouse_toolkit.github_runner.exceptions import IHRunnerdHostCommandTimeout


class Deadline:
    """
    A limit that began to run when this was made, on a clock that no change of the host's time moves.

    :param seconds: The limit.
    :type seconds: float
    """

    def __init__(self, seconds: float) -> None:
        self._seconds = seconds
        self._began = time.monotonic()

    # --- Public properties ---

    @property
    def left(self) -> float:
        """
        :return: How many seconds are left: zero once the time is over.
        :rtype: float
        """
        return max(0.0, self._seconds - self.passed)

    @property
    def passed(self) -> float:
        """
        :return: How many seconds have passed.
        :rtype: float
        """
        return time.monotonic() - self._began

    # --- Public methods ---

    def check(self) -> None:
        """
        Go on, unless the time is over.

        :raises IHRunnerdHostCommandTimeout: If it is.
        """
        if self.left == 0:
            raise IHRunnerdHostCommandTimeout("its time is over")

    def within(self, seconds: float) -> "Deadline":
        """
        :param seconds: The limit of a part of the step.
        :type seconds: float
        :return: That limit from now on, or what is left of this one if that is less.
        :rtype: Deadline
        """
        return Deadline(min(seconds, self.left))
