"""
Tests for ``ih-github runner-slot-image`` (SEC-94): how runnerd is run.
"""

import os
import signal
import sys
from unittest import mock

import pytest

from infrahouse_toolkit.github_runner.slot_image.runnerd import Runnerd
from infrahouse_toolkit.github_runner.slot_image.tests.conftest import (
    FAKE_RUNNERD,
    IMAGE_ID,
    Host,
    Pool,
    alive,
    finish,
    wait_until,
)
from infrahouse_toolkit.github_runner.slot_image.tests.fake_s3 import FakeS3


def test_the_commands(host: Host) -> None:
    """The two commands that runnerd documents, with the config as it was given."""
    assert host.run().exit_code == 0
    assert [run["argv"] for run in host.runs] == [
        [str(FAKE_RUNNERD), "slot-image-id", "--config", str(host.config)],
        [str(FAKE_RUNNERD), "slot-image", "--config", str(host.config), "--output", str(host.output)],
    ]


def test_nothing_of_the_toolkits_environment_reaches_it(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    """The host's Python runs it, without the toolkit's variables, interpreter or umask."""
    for name in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "LD_LIBRARY_PATH", "AWS_PROFILE", "MULTIPASS_SERVER"):
        monkeypatch.setitem(os.environ, name, "/toolkit")
    monkeypatch.delenv("AWS_PROFILE")
    # The interpreter's own variables were read when the tests began: here they are only there to be handed on.
    previous = os.umask(0o077)
    try:
        assert host.run().exit_code == 0
    finally:
        os.umask(previous)
    assert len(host.runs) == 2
    for run in host.runs:
        # What the host's Python and its operating system add is in no way the toolkit's.
        given = {name: run["environment"].get(name) for name in ("HOME", "LANG", "PATH")}
        assert given == {
            "HOME": os.path.expanduser("~"),
            "LANG": "C.UTF-8",
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin",
        }
        assert "/toolkit" not in run["environment"].values()
        assert not [name for name in run["environment"] if name.startswith(("AWS_", "PYTHON"))]
        assert run["prefix"] != sys.prefix
        assert not set(run["path"]) & {path for path in sys.path if "site-packages" in path}
        assert run["umask"] == 0o022


def test_the_hosts_python_runs_it() -> None:
    """Not the interpreter of the toolkit, which is another one in a package."""
    assert Runnerd.PYTHON == "/usr/bin/python3"


def test_its_output_appears_as_it_comes(pool: Pool) -> None:
    """What runnerd prints during the build is in the command's output before the build ends."""
    host = pool.gated_host()
    process = host.start()
    seen = []
    while "runnerd: a line of its log\n" not in seen or "runnerd: building\n" not in seen:
        line = process.stdout.readline()
        assert line, seen
        seen.append(line)
    assert process.poll() is None
    host.gate.touch()
    finish(process)
    assert process.returncode == 0


def test_the_commands_stdin_is_not_its_own(host: Host) -> None:
    """runnerd, and what it runs, can't read what the command was given to read."""
    process = host.start()
    finish(process)
    assert process.returncode == 0
    assert [run["stdin"] for run in host.runs] == ["", ""]


def test_a_host_without_python(host: Host, s3: FakeS3) -> None:
    """The interpreter isn't there: exit 1, and the line names it."""
    with mock.patch.object(Runnerd, "PYTHON", "/missing/python3"):
        result = host.run()
    assert result.exit_code == 1
    assert "Can't run /missing/python3 for runnerd's slot-image-id: No such file" in result.output
    assert not s3.requests


def test_a_host_without_runnerd(host: Host, s3: FakeS3) -> None:
    """The script isn't there: exit 1, and the line says which command failed."""
    result = host.run(runnerd=host.directory / "missing.py")
    assert result.exit_code == 1
    assert "runnerd's slot-image-id for" in result.output.splitlines()[-1]
    assert not s3.requests


def test_an_id_that_does_not_come(pool: Pool, s3: FakeS3) -> None:
    """slot-image-id hangs: it is ended, and the command fails."""
    host = pool.gated_host(gate_id=True)
    with mock.patch.object(Runnerd, "ID_SECONDS", 0.3):
        result = host.run()
    assert result.exit_code == 1
    assert "didn't end in 0.3 seconds." in result.output.splitlines()[-1]
    assert not s3.requests


def test_a_build_that_is_killed(pool: Pool, s3: FakeS3) -> None:
    """runnerd dies of a signal: the line says which, and what runnerd started has ended too."""
    host = pool.gated_host()
    process = host.start()
    wait_until(lambda: host.builds, "the build")
    os.kill(host.builds[0]["pids"][0], signal.SIGKILL)
    output = finish(process)
    assert process.returncode == 1
    assert output.splitlines()[-1].endswith("failed: it died of signal 9.")
    assert not alive(host.builds[0]["pids"][1])
    assert not s3.keys("")


def test_an_id_in_capitals(pool: Pool, s3: FakeS3) -> None:
    """64 hex digits are an ID, whichever case they are in, and the keys have it as it was printed."""
    host = pool.host(id=IMAGE_ID.upper())
    result = host.run()
    assert result.exit_code == 0, result.output
    assert s3.keys("images/") == [f"images/{IMAGE_ID.upper()}.qcow2"]
