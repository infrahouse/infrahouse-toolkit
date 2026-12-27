"""
What a host's commands print, made fit for the run's own output: ASCII, and as a terminal would end up showing it.
"""

import re
from collections import deque
from typing import Deque, List


class TerminalText:
    """
    The output of one command, which can be of any length and hold any bytes.

    Multipass draws a spinner and counts percentages, also into a pipe, and the reason of a failure comes at the end of
    that one long line. So of each line this keeps what a terminal would end up showing. It is ASCII, with a ``?`` for
    any other byte: Puppet, which runs without a locale, fails a command that prints another one, and hides what it
    printed.

    It keeps the last :attr:`LINES` lines, and the last :attr:`WIDTH` characters of each. The reason of a failure is at
    the end.
    """

    #: How many lines it keeps.
    LINES = 200
    #: How many characters of a line it keeps.
    WIDTH = 1000
    #: How many lines a message quotes.
    END = 3
    #: How many bytes of a line without an end it keeps. What a terminal shows of the line is at its end.
    RAW = 64 * 1024

    _ERASE_LINE = re.compile(rb"\x1b\[2K")
    #: A control sequence, such as a color or a move of the cursor, and a title for the window.
    _SEQUENCE = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
    #: A character, and the backspace that makes room for the next one.
    _OVERWRITTEN = re.compile(rb"[^\x08]\x08")
    _ASCII = bytes(byte if byte == 0x09 or 0x20 <= byte < 0x7F else ord("?") for byte in range(256))

    def __init__(self) -> None:
        self._kept: Deque[str] = deque(maxlen=self.LINES)
        self._count = 0
        self._rest = b""

    # --- Public properties ---

    @property
    def end(self) -> str:
        """
        :return: The last lines that aren't empty, :attr:`END` at most, as one line. The reason of a failure is there.
        :rtype: str
        """
        return " | ".join(self.lines[-self.END :])

    @property
    def lines(self) -> List[str]:
        """
        :return: The lines that aren't empty. If there were too many to keep, the first one says how many are left out.
        :rtype: list
        """
        lines = list(self._kept)
        rest = self._cut(self._rest)
        if rest:
            lines.append(rest)
        left_out = self._count - len(self._kept)
        return [f"({left_out} lines before these are left out)", *lines] if left_out else lines

    # --- Public methods ---

    def add(self, data: bytes) -> None:
        """
        :param data: What the command printed next. It can end anywhere, also in the middle of a character.
        :type data: bytes
        """
        *lines, rest = (self._rest + data).split(b"\n")
        self._rest = rest[-self.RAW :]
        for line in lines:
            shown = self._cut(line)
            if shown:
                self._kept.append(shown)
                self._count += 1

    @classmethod
    def one_line(cls, text: str) -> str:
        """
        :param text: Any text, such as a message that quotes a command or a file.
        :type text: str
        :return: It in one line of ASCII, however long it is.
        :rtype: str
        """
        lines = [cls._shown(line) for line in text.encode("utf-8", errors="replace").split(b"\n")]
        return " | ".join(filter(None, lines))

    # --- Private methods ---

    @classmethod
    def _cut(cls, line: bytes) -> str:
        """
        :param line: A line, without its end.
        :type line: bytes
        :return: What a terminal ends up showing of it: the last :attr:`WIDTH` characters.
        :rtype: str
        """
        shown = cls._shown(line)
        return shown if len(shown) <= cls.WIDTH else f"...{shown[-cls.WIDTH:]}"

    @classmethod
    def _shown(cls, line: bytes) -> str:
        """
        :param line: A line, without its end.
        :type line: bytes
        :return: What a terminal ends up showing of it.
        :rtype: str
        """
        line = cls._SEQUENCE.sub(b"", cls._ERASE_LINE.sub(b"\r", line))
        line = cls._OVERWRITTEN.sub(b"", line).replace(b"\x08", b"")
        return line.rstrip(b"\r").rpartition(b"\r")[2].translate(cls._ASCII).decode("ascii").rstrip()
