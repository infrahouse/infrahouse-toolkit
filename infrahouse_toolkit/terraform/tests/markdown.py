"""A reader of the pipe tables in the comment, so tests can check which value sits under which header."""

from typing import Dict, List


class PipeTable:
    """
    A Markdown pipe table, as ``tabulate(..., tablefmt="pipe")`` prints it.

    :param text: The table: a header row, a separator row, and the rows.
    """

    def __init__(self, text: str):
        lines = text.strip().splitlines()
        self._headers = self._cells(lines[0])
        self._rows = [self._cells(line) for line in lines[2:]]

    @property
    def headers(self) -> List[str]:
        """The header cells, stripped."""
        return self._headers

    @property
    def rows(self) -> List[Dict[str, str]]:
        """Each row as a mapping from a header to the cell under it."""
        return [dict(zip(self._headers, row)) for row in self._rows]

    @staticmethod
    def _cells(line: str) -> List[str]:
        return [cell.strip() for cell in line.strip().strip("|").split("|")]
