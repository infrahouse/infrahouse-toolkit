"""
Tests for ``ih-github runner-slot-image`` (SEC-94): SIGTERM and Ctrl-C, in each step.

Each test signals the test's own process, in which the command runs, or a host's process.
"""

import os
import signal
import time
from typing import Any, Callable, Dict
from unittest import mock

import pytest

from infrahouse_toolkit.github_runner.slot_image.runnerd import Runnerd
from infrahouse_toolkit.github_runner.slot_image.stop import StopSignals
from infrahouse_toolkit.github_runner.slot_image.tests.conftest import (
    IMAGE,
    IMAGE_ID,
    IMAGE_KEY,
    LOCK_KEY,
    OLD_IMAGE,
    PART_SIZE,
    Host,
    Pool,
    alive,
    finish,
    wait_until,
)
from infrahouse_toolkit.github_runner.slot_image.tests.fake_s3 import Fault

SIGNALS = pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT], ids=["sigterm", "ctrl-c"])


@pytest.fixture(name="handlers_are_restored", autouse=True)
def _handlers_are_restored():
    """After the command, the signals' handlers are the ones that were there before."""
    before = [signal.getsignal(signum) for signum in StopSignals.SIGNALS]
    yield
    assert [signal.getsignal(signum) for signum in StopSignals.SIGNALS] == before


def _assert_stopped(host: Host, s3, result: Any, signum: int = signal.SIGTERM) -> None:
    """The run ended with the signal's exit code, and left nothing: no process, no file, no upload and no lock."""
    assert result.exit_code == 128 + signum, result.output
    assert f"Stopped by {signal.Signals(signum).name}" in result.output.splitlines()[-1]
    assert not [pid for run in host.runs for pid in run["pids"] if alive(pid)]
    assert not s3.uploads
    assert not s3.keys("locks/")
    assert host.files == ["slot.qcow2"]


def _signal_during_a_request(signum: int = signal.SIGTERM) -> Callable[[], None]:
    """What a :class:`Fault` calls to signal the process while S3 handles the request."""

    def _signal() -> None:
        os.kill(os.getpid(), signum)
        # The handler runs in the main thread, which is to have had the time for it when the answer comes.
        time.sleep(0.2)

    return _signal


@SIGNALS
@pytest.mark.parametrize("step", ["slot-image-id", "slot-image"])
def test_while_runnerd_runs(pool: Pool, s3, signum: int, step: str):
    """runnerd ends, with what it started, and removes its own unfinished file. The lock is released."""
    host = pool.gated_host(gate_id=True) if step == "slot-image-id" else pool.gated_host()
    host.output.write_bytes(OLD_IMAGE)
    host.signal_on(lambda: [run for run in host.runs if run["argv"][1] == step], signum)
    _assert_stopped(host, s3, host.run(), signum)
    assert host.output.read_bytes() == OLD_IMAGE


def test_a_runnerd_that_does_not_end(pool: Pool, s3):
    """runnerd and what it started ignore Ctrl-C: they are killed."""
    host = pool.gated_host(stubborn=True)
    host.signal_on(lambda: host.builds)
    with mock.patch.object(Runnerd, "END_SECONDS", 0.3):
        result = host.run()
    assert result.exit_code == 143
    assert not [pid for run in host.runs for pid in run["pids"] if alive(pid)]
    assert not s3.keys("locks/")


@SIGNALS
def test_while_it_waits(host: Host, s3, signum: int):
    """A host that waits ends at once, and leaves the other host's lock alone."""
    s3.put(LOCK_KEY, b"another host's")
    host.signal_on(lambda: s3.operations("locks/").count("PutObject") > 2, signum)
    result = host.run()
    assert result.exit_code == 128 + signum
    assert s3.keys("locks/") == [LOCK_KEY]
    assert not host.files


@SIGNALS
@pytest.mark.parametrize("operation", ["CreateMultipartUpload", "UploadPart", "CompleteMultipartUpload"])
def test_while_it_uploads(host: Host, s3, operation: str, signum: int):
    """The upload is aborted, whatever part of it the signal comes in, unless S3 ended it already."""
    s3.faults.append(Fault(operation, times=1, then=_signal_during_a_request(signum)))
    _assert_stopped(host, s3, host.run(), signum)
    assert s3.keys("images/") == ([IMAGE_KEY] if operation == "CompleteMultipartUpload" else [])


def test_while_a_part_is_sent(host: Host, s3):
    """The parts that are under way end with the signal: botocore doesn't send them again."""
    s3.faults.append(Fault("UploadPart", status=500, times=1, then=_signal_during_a_request()))
    _assert_stopped(host, s3, host.run())
    # The 4 parts of the image, and none of them twice.
    assert s3.operations("images/").count("UploadPart") <= 4


def test_after_the_last_part(host: Host, s3):
    """All parts are sent when the signal comes: the upload is aborted, not finished."""
    s3.faults.append(Fault("UploadPart", after=3, times=1, then=_signal_during_a_request()))
    _assert_stopped(host, s3, host.run())
    assert s3.operations("images/").count("UploadPart") == 4
    assert "CompleteMultipartUpload" not in s3.operations("images/")


def test_a_download_ends_with_the_signal(host: Host, s3):
    """The parts that aren't under way yet are never asked for."""
    parts = 200
    s3.put_image(IMAGE_ID, os.urandom(parts * PART_SIZE))
    s3.faults.append(Fault("GetObject", times=1, then=_signal_during_a_request()))
    s3.faults.append(Fault("GetObject", then=lambda: time.sleep(0.05)))
    result = host.run()
    assert result.exit_code == 143
    assert not host.files
    assert s3.operations("images/").count("GetObject") < parts / 2


@SIGNALS
def test_while_it_downloads(host: Host, s3, signum: int):
    """The command's own file is removed, and the output is as it was."""
    s3.put_image(IMAGE_ID, IMAGE)
    host.output.write_bytes(OLD_IMAGE)
    s3.faults.append(Fault("GetObject", times=1, then=_signal_during_a_request(signum)))
    _assert_stopped(host, s3, host.run(), signum)
    assert host.output.read_bytes() == OLD_IMAGE


@pytest.mark.parametrize("operation", ["PutObject", "DeleteObject"], ids=["taken", "released"])
def test_while_the_lock_is_taken_or_released(host: Host, s3, operation: str):
    """No lock is left behind by a signal that comes while S3 handles the request for it, or its release."""
    host.output.write_bytes(OLD_IMAGE)
    s3.faults.append(Fault(operation, prefix="locks/", times=1, then=_signal_during_a_request()))
    _assert_stopped(host, s3, host.run())
    assert len(host.builds) == (0 if operation == "PutObject" else 1)


def test_the_next_host_goes_on_at_once(pool: Pool, s3):
    """A builder is stopped while another host waits: that one builds, and no lease has passed."""
    first, second = pool.gated_host(), pool.host()
    builder = first.start()
    wait_until(lambda: first.builds, "the first build")
    waiter = second.start()
    wait_until(lambda: s3.operations("locks/").count("PutObject") > 5, "a wait")
    builder.send_signal(signal.SIGTERM)
    output = finish(builder)
    assert builder.returncode == 143, output
    began = time.monotonic()
    output = finish(waiter)
    assert waiter.returncode == 0, output
    assert time.monotonic() - began < 10
    assert len(second.builds) == 1
    assert s3.objects[IMAGE_KEY].body == IMAGE


def test_the_first_signal_counts():
    """A second signal changes neither the exit code nor the clean-up that is under way."""
    with StopSignals() as stop:
        stop.check()
        os.kill(os.getpid(), signal.SIGTERM)
        with pytest.raises(SystemExit) as first:
            stop.sleep(5)
        os.kill(os.getpid(), signal.SIGINT)
        with pytest.raises(SystemExit) as second:
            stop.sleep(5)
    assert (first.value.code, second.value.code, stop.name) == (143, 143, "SIGTERM")


def test_a_handler_that_python_did_not_install():
    """The default takes the place of a handler that Python can't give back."""
    with mock.patch("infrahouse_toolkit.github_runner.slot_image.stop.signal.signal", return_value=None) as install:
        with StopSignals():
            install.reset_mock()
    assert install.call_args_list == [mock.call(signum, signal.SIG_DFL) for signum in StopSignals.SIGNALS]
