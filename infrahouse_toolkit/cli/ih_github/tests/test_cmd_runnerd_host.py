"""
Tests for ``ih-github runnerd-host`` (SEC-94): its options, its exit codes and its log. What it does is tested in
``infrahouse_toolkit/github_runner/runnerd_host/tests``, and on Ubuntu with systemd in ``tests/runnerd_host``.
"""

import inspect
import json
import os
import re
import signal
import sys
from pathlib import Path
from typing import Any, List
from unittest import mock

import click
import pytest
from click.testing import CliRunner, Result

from infrahouse_toolkit.cli.ih_github import ih_github
from infrahouse_toolkit.cli.ih_github.cmd_runnerd_host import (
    RunnerdHost,
    cmd_runnerd_host,
)
from infrahouse_toolkit.github_runner.exceptions import IHRunnerdHostError
from infrahouse_toolkit.github_runner.runnerd_host.settings import HostSettings
from infrahouse_toolkit.github_runner.runnerd_host.tests.fake_host import SETTINGS

GOOD = {**SETTINGS, "terminating_marker": "/var/lib/runnerd-drain/terminating"}


class Command:
    """
    ``ih-github runnerd-host``.

    :param settings: Its settings file.
    :type settings: Path
    """

    def __init__(self, settings: Path) -> None:
        self.settings = settings

    # --- Public methods ---

    def run(self, *arguments: Any) -> Result:
        """
        :param arguments: Its arguments besides the settings file.
        :type arguments: Any
        :return: The result.
        :rtype: Result
        """
        # Click 8.1 mixes stderr into stdout unless mix_stderr=False; click 8.2 removed the argument and keeps them
        # apart.
        split = {"mix_stderr": False} if "mix_stderr" in inspect.signature(CliRunner.__init__).parameters else {}
        words = ["runnerd-host", "--settings", str(self.settings), *(str(argument) for argument in arguments)]
        return CliRunner(**split).invoke(ih_github, words)


@pytest.fixture(name="command")
def _command(tmp_path: Path) -> Command:
    """
    :param tmp_path: The test's directory.
    :return: The command, with settings that are right.
    """
    path = tmp_path / "host.json"
    path.write_text(json.dumps(GOOD), encoding="utf-8")
    return Command(path)


def test_defaults() -> None:
    """Every option has one, and none comes from an environment variable."""
    options = [param for param in cmd_runnerd_host.params if isinstance(param, click.Option)]
    assert {param.name: param.default for param in options} == {
        "settings_path": "/etc/runnerd/host.json",
        "start": True,
        "image_timeout": 900,
    }
    assert {param.envvar for param in options} == {None}


@pytest.mark.parametrize(
    "arguments, start, timeout", [([], True, 900), (["--no-start"], False, 900), (["--image-timeout", "60"], True, 60)]
)
def test_the_options(arguments: List[str], start: bool, timeout: float, command: Command) -> None:
    """They reach the code that does the work."""
    with mock.patch.object(RunnerdHost, "__init__", return_value=None) as made:
        with mock.patch.object(RunnerdHost, "set_up") as set_up:
            assert command.run(*arguments).exit_code == 0
    assert made.call_args.args[2] == timeout
    set_up.assert_called_once_with(start)


@pytest.mark.parametrize("timeout", ["-1", "nan", "inf", "soon"])
def test_a_wrong_option(timeout: str, command: Command) -> None:
    """It is click's error."""
    assert command.run("--image-timeout", timeout).exit_code == 2


@pytest.mark.parametrize("content", [b"{", b"[]", b"{}", None])
def test_wrong_settings(content: Any, command: Command) -> None:
    """They end the run with one line on stderr, before anything is looked at."""
    command.settings.unlink()
    if content is not None:
        command.settings.write_bytes(content)
    result = command.run()
    assert (result.exit_code, result.stdout) == (1, "")
    assert re.fullmatch(r"\S+ \S+ ERROR: [^\n]+ The settings file [^\n]+\.\n", result.stderr), result.stderr


def test_a_run_that_fails(command: Command) -> None:
    """Its last line is the error, with no traceback and in ASCII."""
    error = IHRunnerdHostError("clone runnerd: failed after 3 s: caf\u00e9\nno")
    with mock.patch.object(RunnerdHost, "set_up", side_effect=error):
        result = command.run()
    assert result.exit_code == 1
    assert result.stderr.endswith("clone runnerd: failed after 3 s: caf?? | no\n")
    assert result.stderr.count("\n") == 1


@pytest.mark.parametrize("signum, code", [(signal.SIGTERM, 143), (signal.SIGINT, 130)])
def test_a_signal(signum: signal.Signals, code: int, command: Command) -> None:
    """It ends the run with the shell's code for it."""

    def _signal(self: RunnerdHost, _: bool) -> None:
        """Get the signal at work."""
        os.kill(os.getpid(), signum)
        self._stop.check()  # pylint: disable=protected-access

    with mock.patch.object(RunnerdHost, "set_up", _signal):
        assert command.run().exit_code == code


def test_a_bug_is_no_failure_that_is_expected(command: Command) -> None:
    """It has its traceback."""
    with mock.patch.object(RunnerdHost, "set_up", side_effect=KeyError("bug")):
        assert isinstance(command.run().exception, KeyError)


# --- The page ---


def test_the_page_has_every_setting() -> None:
    """The one who writes the file has only the page to go by."""
    page = sys.modules[cmd_runnerd_host.callback.__module__].__doc__
    tables = re.findall(r"^       \* - ``(\w+)``$", page, re.MULTILINE)
    assert tables == [
        "github_org_name",
        "github_app_id",
        "github_app_kms_key_arn",
        "labels",
        "slots",
        "slot_vcpus",
        "slot_memory_gb",
        "aws_region",
        "slot_host",
        "runner_prefix",
        "runnerd_commit",
        "terminating_marker",
        "slot_disk_gb",
        "slot_image_bucket",
        "packages",
        "apt_repositories",
        "prepull_images",
    ]
    assert tables == [*HostSettings.RULES, *HostSettings.SLOT_IMAGE_RULES]
    assert all(key in cmd_runnerd_host.help for key in tables)


def test_the_page_has_an_example() -> None:
    """It is one that the command takes."""
    page = sys.modules[cmd_runnerd_host.callback.__module__].__doc__
    example = json.loads(re.search(r"code-block:: json\n\n(.*?)\n\n", page, re.DOTALL)[1])
    HostSettings(example, "the page").check(for_slot_image=True)
