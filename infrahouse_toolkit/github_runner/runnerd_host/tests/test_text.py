"""
Tests for what is shown of a command's output (SEC-94).
"""

import pytest

from infrahouse_toolkit.github_runner.runnerd_host.text import TerminalText

#: What Multipass writes to erase its line, and how it draws its spinner.
ERASE = b"\x1b[2K\x1b[0A\x1b[0E"
SPINNER = rb" \b/\b-\b\\\b|\b ".replace(rb"\b", b"\x08").replace(rb"\\", b"\\")


@pytest.mark.parametrize(
    "printed, shown",
    [
        (b"", []),
        (b"one\n\n  \ntwo", ["one", "two"]),
        (b"one\r\ntwo\r\n", ["one", "two"]),
        (b"10%\r50%\r100%\ndone", ["100%", "done"]),
        (b"\x1b[31mred\x1b[0m and \x1b[1;32mgreen\x1b[m\n", ["red and green"]),
        (b"\x1b]0;a title\x07text\x1b[?25h\n", ["text"]),
        ("caf\u00e9 \u2713\tend\x00\x1b\n".encode(), ["caf?? ???\tend??"]),
        pytest.param(
            ERASE + b"Creating a-1 in zone1 " + SPINNER * 500 + ERASE + b"\rRetrieving image: 0%\rRetrieving image: 99%"
            + ERASE + b"launch failed: no\nat all\r\n",
            ["launch failed: no", "at all"],
            id="what Multipass prints of a launch that fails",
        ),
    ],
)  # fmt: skip
@pytest.mark.parametrize("size", [1, 7, 10**6])
def test_lines(size: int, printed: bytes, shown: list) -> None:
    """They are what a terminal ends up showing, however the bytes come in."""
    output = TerminalText()
    for start in range(0, len(printed), size):
        output.add(printed[start : start + size])
    assert output.lines == shown
    assert output.end == " | ".join(shown)
    assert all(line.isascii() for line in output.lines)


def test_many_lines() -> None:
    """The last ones are kept, and the first line says how many aren't."""
    output = TerminalText()
    output.add(b"".join(b"line %d\n" % number for number in range(1000)))
    assert output.lines[0] == "(800 lines before these are left out)"
    assert output.lines[1:] == [f"line {number}" for number in range(800, 1000)]
    assert output.end == "line 997 | line 998 | line 999"


def test_a_long_line() -> None:
    """Its end is kept, also when it has no end yet, in a buffer that doesn't grow."""
    output = TerminalText()
    for _ in range(100):
        output.add(b"x" * 100_000)
    output.add(b"the reason")
    assert output.lines == [f"...{'x' * 990}the reason"]
    assert len(output._rest) == TerminalText.RAW  # pylint: disable=protected-access


def test_one_line() -> None:
    """A message is one line of ASCII, and keeps its beginning, however long it is."""
    text = "step: failed\n2026-12-26: INFO: all is well\r\n" + "\u00e9" + "x" * 5000
    assert TerminalText.one_line(text) == f"step: failed | 2026-12-26: INFO: all is well | ??{'x' * 5000}"
