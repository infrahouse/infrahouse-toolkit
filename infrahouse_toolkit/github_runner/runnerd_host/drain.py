"""
The drain of a runnerd host, before its Auto Scaling group ends it.
"""

from infrahouse_toolkit.github_runner.exceptions import (
    IHRunnerdHostTerminating,
    IHRunnerdHostUnknown,
)
from infrahouse_toolkit.github_runner.runnerd_host.files import HostFiles


class Drain:
    """
    The host's drain, which isn't this command's. It makes its marker first, and then stops runnerd. The Auto Scaling
    group can end the host at any moment then.

    :param marker: The path of its marker.
    :type marker: str
    """

    def __init__(self, marker: str) -> None:
        self._marker = marker

    # --- Public properties ---

    @property
    def has_begun(self) -> bool:
        """
        :return: Whether it has.
        :rtype: bool
        :raises IHRunnerdHostUnknown: If the system doesn't say.
        """
        try:
            return HostFiles.exists(self._marker)
        except OSError as err:
            raise IHRunnerdHostUnknown(f"can't tell whether this host is terminating: {err}") from err

    # --- Public methods ---

    def check(self) -> None:
        """
        Go on, unless the drain has begun.

        :raises IHRunnerdHostTerminating: If it has.
        """
        if self.has_begun:
            raise IHRunnerdHostTerminating("this host is terminating")
