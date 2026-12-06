"""
A stand-in for AWS's ``session-manager-plugin``, for tests: an executable of that name in a directory of its own.

``--version`` prints the version it was given. Any other run writes what it got to a JSON file and exits with the
exit code it was given: its arguments, and the ``AWS_SSM_START_SESSION_RESPONSE`` environment variable (``None``
when unset). It can send ``SIGINT`` to its parent first: a terminal sends Ctrl-C's ``SIGINT`` to the whole
foreground process group, so ``ih-ec2`` gets it too while the plugin runs.
"""

import json
import os
import shlex
import stat
import sys
from pathlib import Path
from typing import Optional

RESPONSE_VARIABLE = "AWS_SSM_START_SESSION_RESPONSE"

_SCRIPT = """
import json
import os
import signal
import sys

if sys.argv[1:] == ["--version"]:
    print({version!r})
    sys.exit({version_exit_code!r})

if {interrupt_parent!r}:
    os.kill(os.getppid(), signal.SIGINT)

with open({record!r}, "w", encoding="utf-8") as record:
    json.dump(
        {{
            "argv": sys.argv[1:],
            "response_variable": os.environ.get({variable!r}),
        }},
        record,
    )
sys.exit({exit_code!r})
"""


class FakePlugin:
    """
    A fake ``session-manager-plugin`` in ``directory``. Put ``directory`` on ``PATH`` to use it.

    :param directory: An empty directory for the executable and its record.
    :param version: What ``--version`` prints.
    :param exit_code: The exit code of a session run.
    :param version_exit_code: The exit code of ``--version``.
    :param interrupt_parent: Send ``SIGINT`` to the parent process before exiting from a session run.
    """

    def __init__(  # pylint: disable=too-many-arguments
        self,
        directory: Path,
        version: str = "1.2.896.0",
        exit_code: int = 0,
        version_exit_code: int = 0,
        interrupt_parent: bool = False,
    ):
        self._directory = directory
        self._record = directory / "record.json"
        script = directory / "fake_plugin.py"
        script.write_text(
            _SCRIPT.format(
                version=version,
                version_exit_code=version_exit_code,
                interrupt_parent=interrupt_parent,
                record=str(self._record),
                variable=RESPONSE_VARIABLE,
                exit_code=exit_code,
            ),
            encoding="utf-8",
        )
        executable = directory / "session-manager-plugin"
        executable.write_text(
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -I {shlex.quote(str(script))} "$@"\n', encoding="utf-8"
        )
        executable.chmod(executable.stat().st_mode | stat.S_IXUSR)

    @property
    def directory(self) -> str:
        """:return: The directory to put on ``PATH``."""
        return str(self._directory)

    @property
    def record(self) -> Optional[dict]:
        """:return: What the last session run got, or ``None`` if the plugin hasn't run a session."""
        if not self._record.exists():
            return None
        return json.loads(self._record.read_text(encoding="utf-8"))

    @property
    def path(self) -> str:
        """:return: The plugin's executable."""
        return os.path.join(self._directory, "session-manager-plugin")
