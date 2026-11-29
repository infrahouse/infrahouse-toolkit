"""
Module for :py:class:`TFStatus`, Terraform plan run status class.
"""

import binascii
import json
import logging
import re
from base64 import b64decode, b64encode
from collections import namedtuple
from difflib import unified_diff

from tabulate import tabulate

from infrahouse_toolkit import DEFAULT_OPEN_ENCODING
from infrahouse_toolkit.terraform.backends.tfbackend import TFBackend

# What a plan does, by action: either a count or a list of resource addresses for each. ``import_`` is named so
# because ``import`` is a keyword. ``import_`` and ``forget`` default to None, unknown: a comment from a version of
# ih-plan that didn't count them, for one, has only add, change and destroy.
RunResult = namedtuple("RunResult", "add change destroy import_ forget", defaults=(None, None))
RunOutput = namedtuple("RunOutput", "stdout stderr")

LOG = logging.getLogger()

RE_NO_COLOR = r"""
    \x1B  # ESC
    (?:   # 7-bit C1 Fe (except CSI)
        [@-Z\\-_]
    |     # or [ for CSI, followed by a control sequence
        \[
        [0-?]*  # Parameter bytes
        [ -/]*  # Intermediate bytes
        [@-~]   # Final byte
    )
"""


def decolor(text: str) -> str:
    """Remove ANSI escape sequences that color console output."""
    if text:
        ansi_escape = re.compile(RE_NO_COLOR, re.VERBOSE)
        return ansi_escape.sub("", text)

    return text


def strip_lines(src: str, pattern: str) -> str:
    """
    Remove lines starting with a string ``pattern``.

    :param src: Input text
    :type src: str
    :param pattern: A string. When a line in the input text starts with this string - skip it.
    :type pattern: str
    :return: Stripped text.
    :rtype: str
    """
    return (
        "\n".join([x for x in src.splitlines() if not x.startswith(pattern)]) + ("\n" if src[-1] == "\n" else "")
        if src
        else src
    )


class TFStatus:
    """
    :py:class:`TFStatus` represents a result of a ``terraform plan`` run.
    It includes outputs (both stdout and stderr) and a summary of changes -
    how many resources are going to be created/changed/destroyed.

    Credit for emojis https://emojicombos.com/
    """

    # pylint: disable=too-many-instance-attributes,too-many-arguments

    # Every action: its field in RunResult, its marker and its label, in the order of Terraform's Plan line, "1 to
    # import, 2 to add, 3 to change, 4 to destroy". Forget, which only OpenTofu's Plan line counts, comes last, as
    # there.
    _ACTIONS = (
        ("import_", "🔵", "Import"),
        ("add", "🟢", "Add"),
        ("change", "🟡", "Change"),
        ("destroy", "🔴", "Destroy"),
        ("forget", "🟣", "Forget"),
    )
    # The actions that get a column only when the plan has some, the way Terraform prints "N to import" only then.
    # A plan that only adds, changes and destroys renders as it did before ih-plan counted imports and forgets.
    _OPTIONAL_ACTIONS = ("import_", "forget")
    # The order of the rows in the table of affected resources: as before imports and forgets were listed, then those.
    _ROW_ORDER = ("add", "change", "destroy", "import_", "forget")

    # Probably counts could be calculated from
    # affected_resources, but it's optional.
    def __init__(
        self,
        backend: TFBackend,
        success: bool,
        run_result: RunResult,
        run_output: RunOutput,
        affected_resources: RunResult = None,
    ):
        self.backend = backend
        self.success = success
        self.add = run_result.add
        self.change = run_result.change
        self.destroy = run_result.destroy
        self.import_ = run_result.import_
        self.forget = run_result.forget
        self.stdout = run_output.stdout
        self.stderr = run_output.stderr
        self.affected_resources = affected_resources

    @property
    def comment(self):
        """Serialize the status as a comment text eligible to be posted on GitHub."""
        return (
            f"\n# State **`{self.backend.id}`**\n"
            + f"## Affected resources counts\n\n{self.summary_counts}\n"
            + (f"## Affected resources by action\n\n{self.summary_resources}\n" if self.affected_resources else "")
            + f"""<details>\n<summary>STDOUT</summary>\n\n```\n{self._short_stdout or "no output"}\n```\n</details>\n"""
            + f"""<details><summary><i>metadata</i></summary>\n\n```\n{self.metadata}\n```\n</details>"""
        )

    @property
    def metadata(self):
        """
        Produces a base64 encoded string with a dictionary that can be used
        to create the same instance of the class.
        """
        return b64encode(str(self).encode(DEFAULT_OPEN_ENCODING)).decode(DEFAULT_OPEN_ENCODING)

    @property
    def summary_counts(self):
        """
        Credit for tabulate:
        https://stackoverflow.com/questions/9535954/printing-lists-as-tabular-data

        :return: Formatted table.
        """
        columns = [
            (marker, label, getattr(self, action))
            for action, marker, label in self._ACTIONS
            if action not in self._OPTIONAL_ACTIONS or getattr(self, action)
        ]
        rows = [
            ["✅" if self.success else "❌"]
            + [count if self.success and count is not None else "❔" for _, _, count in columns]
        ]
        return tabulate(
            rows,
            headers=["Success"]
            + [
                f"{marker if self.success and count is not None and count > 0 else ''} {label}"
                for marker, label, count in columns
            ],
            colalign=("right",),
            tablefmt="pipe",
        )

    @property
    def summary_resources(self):
        """
        Produces a string with a table that lists all added/modified/deleted resources.

        A resource has one row, with a marker for each of its actions: a replaced resource is added and destroyed, an
        imported one can also be changed.
        """
        if all(
            (
                self.affected_resources,
                self.affected_resources.add is not None,
                self.affected_resources.change is not None,
                self.affected_resources.destroy is not None,
            )
        ):
            actions_by_address = {}
            for action in self._ROW_ORDER:
                for address in getattr(self.affected_resources, action) or []:
                    actions_by_address.setdefault(address, set()).add(action)
            rows = [
                ["".join(marker for action, marker, _ in self._ACTIONS if action in actions), f"`{address}`"]
                for address, actions in actions_by_address.items()
            ]
            return (
                tabulate(
                    rows,
                    headers=["Action", "Resources"],
                    colalign=("center",),
                    tablefmt="pipe",
                )
                if rows
                else ""
            )

        return "No affected resources"

    @property
    def _short_stdout(self):
        if self.stdout is None:
            return None
        output = decolor(self.stdout).splitlines()
        result_lines = []
        trigger_lines = [
            "Terraform has compared your real infrastructure against your configuration",
            "Terraform used the selected providers to generate the following execution",
        ]

        def _match(candidate):
            for trigger in trigger_lines:
                if candidate.startswith(trigger):
                    return True
            return False

        idx = 0
        # Find beginning of output we want to preserve
        while idx < len(output):
            if _match(output[idx]):
                break
            idx += 1

        # Save the rest of output
        while idx < len(output):
            result_lines.append(output[idx])
            if "~ user_data" in output[idx]:
                try:
                    parts = output[idx].split()
                    before = b64decode(parts[3].strip('"')).decode()
                    after = (
                        "(known after apply)"
                        if parts[5].strip('"') == "(known"
                        else b64decode(parts[5].strip('"')).decode()
                    )
                    result_lines.append("userdata changes:")
                    for diff_line in unified_diff(
                        before.splitlines(), after.splitlines(), fromfile="before", tofile="after", lineterm=""
                    ):
                        result_lines.append(diff_line)
                    result_lines.append("EOF userdata changes.")
                except (UnicodeDecodeError, binascii.Error) as err:
                    LOG.warning("Failed to decode userdata: %s", err)
            idx += 1

        if result_lines:
            return "\n".join(result_lines)
        return "\n".join(output)

    def __eq__(self, other):
        return all(
            getattr(self, x) == getattr(other, x)
            for x in self.__dict__
            if x not in ["affected_resources", "stdout", "stderr"]
        )

    def __repr__(self):
        return json.dumps(
            {
                self.backend.id: {
                    "success": self.success,
                    "add": self.add,
                    "change": self.change,
                    "destroy": self.destroy,
                    "import": self.import_,
                    "forget": self.forget,
                }
            }
        )
