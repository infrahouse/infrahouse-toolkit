"""
What the libraries under a call to S3 log, kept out of the command's log.
"""

import logging
from types import TracebackType
from typing import Dict, Optional, Type


class LibraryLog:  # pylint: disable=too-few-public-methods
    """
    Turns off what boto3 and the libraries under it log while the ``with`` block runs, in any thread. They quote S3's
    answers: s3transfer logs the traceback of an error, S3's message in it, at DEBUG, botocore a header that it can't
    read, as a warning, and urllib3 a header that is none, as a warning too, which needs no ``--debug`` to be seen.

    Nothing that the command needs is lost: what a call failed with is in the error that it raises, and
    :class:`infrahouse_toolkit.github_runner.slot_image.failure.S3Failure` tells it. infrahouse-core's lock has a filter
    of its own, :class:`infrahouse_toolkit.github_runner.slot_image.lock_log.LockLog`.
    """

    #: The loggers. The level of each holds for the ones below it, which have none of their own.
    LIBRARIES = ("boto3", "botocore", "s3transfer", "urllib3")

    def __init__(self) -> None:
        self._levels: Dict[str, int] = {}

    def __enter__(self) -> "LibraryLog":
        """
        Turn the loggers off, and keep their levels.

        :return: The object itself.
        :rtype: LibraryLog
        """
        for name in self.LIBRARIES:
            logger = logging.getLogger(name)
            self._levels[name] = logger.level
            logger.setLevel(logging.CRITICAL + 1)
        return self

    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc_value: Optional[BaseException],
        exc_traceback: Optional[TracebackType],
    ) -> None:
        """
        Give the loggers their levels back.

        :param exc_type: The class of the exception that ended the block, if one did.
        :type exc_type: type
        :param exc_value: The exception.
        :type exc_value: BaseException
        :param exc_traceback: Its traceback.
        :type exc_traceback: TracebackType
        """
        for name, level in self._levels.items():
            logging.getLogger(name).setLevel(level)
