"""
Tests for ``SessionManagerPlugin``: how the toolkit finds and runs AWS's ``session-manager-plugin``, as the AWS CLI
does in ``awscli/customizations/sessionmanager.py``.
"""

import json
import logging
import signal
import subprocess
from unittest import mock

import pytest

from infrahouse_toolkit.aws.exceptions import (
    IHSessionManagerPluginError,
    IHSessionManagerPluginNotFound,
)
from infrahouse_toolkit.aws.ssm_session import SessionManagerPlugin
from infrahouse_toolkit.aws.tests.ssm_session.conftest import (
    INSTANCE_ID,
    REGION,
    START_SESSION_RESPONSE,
)
from infrahouse_toolkit.aws.tests.ssm_session.fake_plugin import RESPONSE_VARIABLE

ENDPOINT_URL = f"https://ssm.{REGION}.amazonaws.com"
PARAMETERS = {"Target": INSTANCE_ID}
# What the plugin gets as the StartSession response: the three fields it reads, as the AWS CLI passes them.
PLUGIN_RESPONSE = {key: START_SESSION_RESPONSE[key] for key in ("SessionId", "TokenValue", "StreamUrl")}


def _run(plugin: SessionManagerPlugin, profile: str = "") -> int:
    """
    Run the plugin for ``START_SESSION_RESPONSE``.

    :param plugin: The plugin.
    :param profile: The profile to pass.
    :return: The plugin's exit status.
    """
    return plugin.run(START_SESSION_RESPONSE, REGION, profile, PARAMETERS, ENDPOINT_URL)


def test_not_on_path(no_plugin):  # pylint: disable=unused-argument
    """Without the plugin on PATH, the error names it and links AWS's install instructions."""
    with pytest.raises(IHSessionManagerPluginNotFound) as err:
        SessionManagerPlugin().check()

    assert "session-manager-plugin" in str(err.value)
    assert SessionManagerPlugin.INSTALL_URL in str(err.value)
    assert SessionManagerPlugin.INSTALL_URL.startswith("https://docs.aws.amazon.com/")


def test_version_fails(make_plugin):
    """A plugin whose --version fails can't be used: the error says what failed, and isn't the not-found error."""
    plugin = make_plugin(version_exit_code=1)

    with pytest.raises(IHSessionManagerPluginError) as err:
        SessionManagerPlugin().check()

    assert not isinstance(err.value, IHSessionManagerPluginNotFound)
    assert plugin.path in str(err.value)
    assert SessionManagerPlugin.INSTALL_URL in str(err.value)


@pytest.mark.parametrize("version", ["1.2.497.0", "1.2.763.0"])
def test_outdated_version_warns(make_plugin, caplog, version):
    """A plugin older than AWS's recommended minimum, 1.2.764.0, works, with a warning to upgrade it."""
    make_plugin(version=version)

    with caplog.at_level(logging.WARNING):
        SessionManagerPlugin().check()

    assert [record.levelno for record in caplog.records] == [logging.WARNING]
    assert version in caplog.text
    assert "1.2.764.0" in caplog.text
    assert SessionManagerPlugin.INSTALL_URL in caplog.text


@pytest.mark.parametrize("version", ["1.2.764.0", "1.3.0.0", " 1.2.896.0 \n", "unknown"])
def test_no_warning(make_plugin, caplog, version):
    """No warning for the recommended minimum or newer, or for a version that can't be read (as the AWS CLI)."""
    make_plugin(version=version)

    with caplog.at_level(logging.WARNING):
        SessionManagerPlugin().check()

    assert not caplog.records


def test_response_in_environment(make_plugin):
    """
    A plugin newer than 1.2.497.0 gets the StartSession response in AWS_SSM_START_SESSION_RESPONSE, and the variable's
    name as its first argument, so the session token isn't in its command line.
    """
    plugin = make_plugin(version="1.2.498.0")

    assert _run(SessionManagerPlugin()) == 0

    assert plugin.record["argv"][0] == RESPONSE_VARIABLE
    assert json.loads(plugin.record["response_variable"]) == PLUGIN_RESPONSE
    assert START_SESSION_RESPONSE["TokenValue"] not in json.dumps(plugin.record["argv"])


@pytest.mark.parametrize("version", ["1.2.497.0", "1.1.61.0", "unknown"])
def test_response_in_argument(make_plugin, version):
    """
    A plugin of version 1.2.497.0 or older, or of a version that can't be read, gets the response as its first
    argument, and no AWS_SSM_START_SESSION_RESPONSE.
    """
    plugin = make_plugin(version=version)

    assert _run(SessionManagerPlugin()) == 0

    assert json.loads(plugin.record["argv"][0]) == PLUGIN_RESPONSE
    assert plugin.record["response_variable"] is None


def test_arguments(make_plugin):
    """The plugin's arguments, in the AWS CLI's order: response, region, operation, profile, request, endpoint."""
    plugin = make_plugin()

    _run(SessionManagerPlugin(), profile="example-profile")

    assert plugin.record["argv"] == [
        RESPONSE_VARIABLE,
        REGION,
        "StartSession",
        "example-profile",
        json.dumps(PARAMETERS),
        ENDPOINT_URL,
    ]


@pytest.mark.parametrize("exit_code", [0, 1, 130])
def test_exit_code(make_plugin, exit_code):
    """run() returns the plugin's exit code."""
    make_plugin(exit_code=exit_code)

    assert _run(SessionManagerPlugin()) == exit_code


def test_killed_by_signal(make_plugin):
    """A plugin killed by a signal gives 128 + the signal's number, as a shell reports it, not a negative code."""
    make_plugin()

    with mock.patch.object(subprocess, "call", return_value=-signal.SIGKILL):
        assert _run(SessionManagerPlugin()) == 128 + signal.SIGKILL


def test_user_signals_ignored_while_plugin_runs(make_plugin):
    """
    While the plugin runs, this process ignores SIGINT, SIGQUIT and SIGTSTP, as the AWS CLI does, so that Ctrl-C,
    Ctrl-\\ and Ctrl-Z go to the plugin and the remote shell. Afterwards, the previous handlers are back.
    """
    make_plugin()
    assert set(SessionManagerPlugin.USER_SIGNALS) == {signal.SIGINT, signal.SIGQUIT, signal.SIGTSTP}
    before = {sig: signal.getsignal(sig) for sig in SessionManagerPlugin.USER_SIGNALS}
    during = {}

    def call(*args, **kwargs):  # pylint: disable=unused-argument
        during.update({sig: signal.getsignal(sig) for sig in SessionManagerPlugin.USER_SIGNALS})
        return 0

    with mock.patch.object(subprocess, "call", side_effect=call):
        _run(SessionManagerPlugin())

    assert during == {sig: signal.SIG_IGN for sig in SessionManagerPlugin.USER_SIGNALS}
    assert {sig: signal.getsignal(sig) for sig in SessionManagerPlugin.USER_SIGNALS} == before


def test_ctrl_c_does_not_interrupt_this_process(make_plugin):
    """
    A SIGINT that arrives while the plugin runs, as Ctrl-C sends it to the whole foreground process group, doesn't
    reach this process's handler: the session goes on, and the plugin's exit code is returned.
    """
    make_plugin(interrupt_parent=True, exit_code=0)
    interrupts = []
    previous = signal.signal(signal.SIGINT, lambda signum, frame: interrupts.append(signum))
    try:
        assert _run(SessionManagerPlugin()) == 0
    finally:
        signal.signal(signal.SIGINT, previous)

    assert not interrupts


def test_handlers_restored_when_plugin_cannot_start(make_plugin):
    """When the plugin can't be started, the OSError is raised, and the signal handlers are restored."""
    make_plugin()
    before = {sig: signal.getsignal(sig) for sig in SessionManagerPlugin.USER_SIGNALS}

    with mock.patch.object(subprocess, "call", side_effect=PermissionError(13, "Permission denied")):
        with pytest.raises(PermissionError):
            _run(SessionManagerPlugin())

    assert {sig: signal.getsignal(sig) for sig in SessionManagerPlugin.USER_SIGNALS} == before
