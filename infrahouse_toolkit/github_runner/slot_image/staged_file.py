"""
A file that gets its name only when it is whole.
"""

import os
import secrets
from types import TracebackType
from typing import BinaryIO, Optional, Type


class StagedFile:
    """
    A new file beside the output, which gets the output's name in one step once it is whole.

    It is created exclusively, under a name that no other run has, ``<output>.<8 hex digits>.download``: so it is never
    a file or a link that was there before. Leaving the ``with`` block removes it, unless it was published.

    :param output: The name that the file is to have.
    :type output: str
    """

    #: The mode of the published file. Multipass's daemon opens it, and may run as another user.
    MODE = 0o644

    def __init__(self, output: str) -> None:
        self._output = output
        self._path = f"{output}.{secrets.token_hex(4)}.download"
        self._published = False
        self._file: Optional[BinaryIO] = None

    def __enter__(self) -> "StagedFile":
        """
        Create the file, empty.

        :return: The object itself.
        :rtype: StagedFile
        :raises OSError: If the file can't be created.
        """
        self._file = os.fdopen(os.open(self._path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "w+b")
        return self

    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc_value: Optional[BaseException],
        exc_traceback: Optional[TracebackType],
    ) -> None:
        """
        Close the file, and remove it unless it was published.

        :param exc_type: The class of the exception that ended the block, if one did.
        :type exc_type: type
        :param exc_value: The exception.
        :type exc_value: BaseException
        :param exc_traceback: Its traceback.
        :type exc_traceback: TracebackType
        """
        try:
            if not self._published:
                os.unlink(self._path)
        finally:
            self._file.close()

    # --- Public properties ---

    @property
    def file(self) -> BinaryIO:
        """
        :return: The file, open for writing and reading, inside the ``with`` block.
        :rtype: BinaryIO
        """
        return self._file

    # --- Public methods ---

    def publish(self) -> None:
        """
        Give the file the output's name, in place of a file that has it. Its bytes are on the disk before that.

        :raises OSError: If the file can't be written to the end, or can't get the name. The output is untouched.
        """
        self._file.flush()
        os.fchmod(self._file.fileno(), self.MODE)
        os.fsync(self._file.fileno())
        os.replace(self._path, self._output)
        self._published = True
