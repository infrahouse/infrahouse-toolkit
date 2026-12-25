"""
What infrahouse-core's lock logs, made fit for the command's log.
"""

import logging
from types import TracebackType
from typing import Optional, Type

from infrahouse_core.aws.s3_lock import S3Lock

from infrahouse_toolkit.github_runner.slot_image.failure import S3Failure


class LockLog(logging.Filter):
    """
    Changes what core's lock logs while the ``with`` block runs:

    - No text that came from S3 is in it. Of an error that S3 answered, core logs the whole ``repr()``, S3's message in
      it. Here it is what :class:`S3Failure` says. To name another holder, core quotes the lock's content, which is
      whatever somebody wrote there. Here it is left out.
    - A lock that is lost is a warning, not an error: the host has its image, or goes on to get it.

    The rest is as core logs it: that the lock was taken and released, and each renewal that failed. Core's messages are
    recognized by their format strings, as :class:`infrahouse_toolkit.aws.remote_command.CoreLogFilter` does it. If a
    version of core logs others, their text arguments are left out, whatever they are, and the tests of this class fail.
    """

    #: Core's messages whose last argument quotes the lock's content, and what is logged without that argument.
    QUOTING = {
        "Took the lock %s as %s: it was expired, written %g s ago by %s": (
            "Took the lock %s as %s: its last holder's lease was over, and it was written %g s ago"
        ),
        "Lost the lock %s: %s": "Lost the lock %s",
        "Didn't release the lock %s: %s": "Didn't release the lock %s: it isn't this host's any more",
        "The lease of the lock %s was over when its release looked at it: %s": (
            "The lease of the lock %s was over when its release looked at it"
        ),
    }
    #: Core's messages with a text argument that is this host's own: its name for itself as a holder, and the region.
    OWN = frozenset({"Took the lock %s as %s: it was free", "Created an S3 client of the lock %s in %s region"})
    #: What stands for a text argument of any other message.
    LEFT_OUT = "(left out)"

    def __enter__(self) -> "LockLog":
        """
        Begin to change what core's lock logs, in any thread.

        :return: The object itself.
        :rtype: LockLog
        """
        self._logger.addFilter(self)
        return self

    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc_value: Optional[BaseException],
        exc_traceback: Optional[TracebackType],
    ) -> None:
        """
        Leave core's log as it is again.

        :param exc_type: The class of the exception that ended the block, if one did.
        :type exc_type: type
        :param exc_value: The exception.
        :type exc_value: BaseException
        :param exc_traceback: Its traceback.
        :type exc_traceback: TracebackType
        """
        self._logger.removeFilter(self)

    # --- Public methods ---

    def filter(self, record: logging.LogRecord) -> bool:
        """
        Change a record in place.

        :param record: A record of core's lock.
        :type record: LogRecord
        :return: True: none is dropped.
        :rtype: bool
        """
        if record.msg in self.QUOTING:
            record.msg, record.args = self.QUOTING[record.msg], record.args[:-1]
        elif record.msg not in self.OWN:
            record.args = tuple(self.LEFT_OUT if isinstance(arg, str) else arg for arg in record.args)
        record.args = tuple(S3Failure(arg) if isinstance(arg, BaseException) else arg for arg in record.args)
        if record.levelno > logging.WARNING:
            record.levelno, record.levelname = logging.WARNING, logging.getLevelName(logging.WARNING)
        return True

    # --- Private properties ---

    @property
    def _logger(self) -> logging.Logger:
        """
        :return: The logger of core's lock.
        :rtype: Logger
        """
        return logging.getLogger(S3Lock.__module__)
