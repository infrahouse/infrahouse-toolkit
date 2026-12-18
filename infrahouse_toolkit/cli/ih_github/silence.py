"""
A block of code in which no log record is made.
"""

import logging
from types import TracebackType
from typing import Optional, Type


class NoLogging:  # pylint: disable=too-few-public-methods
    """
    A context manager: while its block runs, no log record is made, by any logger, at any level up to CRITICAL. A call
    of a logger does nothing then, whatever the logger's own level, and whatever handlers it or its parents have. The
    earlier setting of :func:`logging.disable` is back when the block ends, by a return or by an exception.

    ``ih-github runner-app-token`` reads its options and asks for the runner App's token in such blocks: its stdout is
    the token's alone, ``setup_logging()`` sends INFO records to stdout, and at DEBUG PyGithub logs GitHub's answers,
    the token among them, and botocore logs KMS's.

    :func:`logging.disable` is the process's, so a block silences every thread while it runs.
    """

    def __init__(self) -> None:
        self._earlier = logging.NOTSET

    def __enter__(self) -> None:
        """
        Turn every logger off, and keep the earlier setting.
        """
        self._earlier = logging.root.manager.disable
        logging.disable(logging.CRITICAL)

    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc: Optional[BaseException],
        traceback: Optional[TracebackType],
    ) -> None:
        """
        Put the earlier setting back. An exception raised in the block goes on.

        :param exc_type: The class of the exception that ended the block, if one did.
        :param exc: That exception.
        :param traceback: Its traceback.
        """
        logging.disable(self._earlier)
