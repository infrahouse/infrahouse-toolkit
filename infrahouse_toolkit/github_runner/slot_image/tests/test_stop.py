"""
Tests for ``ih-github runner-slot-image`` (SEC-94): SIGTERM and Ctrl-C, in each step.

Each test signals the test's own process, in which the command runs, or a host's process.
"""

import os
import signal
import threading
import time
from typing import Any, Callable, Dict, Iterator
from unittest import mock

import pytest
from click.testing import Result

from infrahouse_toolkit.github_runner.slot_image.runnerd import Runnerd
from infrahouse_toolkit.github_runner.slot_image.stop import StopSignals
from infrahouse_toolkit.github_runner.slot_image.tests.conftest import (
    IMAGE,
    IMAGE_ID,
    IMAGE_KEY,
    LOCK_KEY,
    OLD_IMAGE,
    PART_SIZE,
    PATIENCE,
    Host,
    Pool,
    alive,
    finish,
    wait_until,
)
from infrahouse_toolkit.github_runner.slot_image.tests.fake_s3 import FakeS3, Fault

SIGNALS = pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT], ids=["sigterm", "ctrl-c"])


@pytest.fixture(name="handlers_are_restored", autouse=True)
def _handlers_are_restored() -> Iterator[None]:
    """
    Check that the signals' handlers are the ones that were there before, after the command.

    :return: Nothing: the fixture has no value.
    :rtype: Iterator
    """
    before = [signal.getsignal(signum) for signum in StopSignals.SIGNALS]
    yield
    assert [signal.getsignal(signum) for signum in StopSignals.SIGNALS] == before


def _assert_stopped(host: Host, s3: FakeS3, result: Result, signum: int = signal.SIGTERM) -> None:
    """
    Check that the run ended with the signal's exit code, and left nothing: no process, no file, no upload and no lock.

    :param host: The host, which has an output.
    :type host: Host
    :param s3: The stand-in for S3.
    :type s3: FakeS3
    :param result: The run's result.
    :type result: Result
    :param signum: The signal.
    :type signum: int
    """
    assert result.exit_code == 128 + signum, result.output
    assert f"Stopped by {signal.Signals(signum).name}" in result.output.splitlines()[-1]
    assert not [pid for run in host.runs for pid in run["pids"] if alive(pid)]
    assert not s3.uploads
    assert not s3.keys("locks/")
    assert host.files == ["slot.qcow2"]


def _is_noticed(signum: int, seconds: float) -> bool:
    """
    Wait until the command, which runs in this process, has noticed a signal.

    :param signum: The signal.
    :type signum: int
    :param seconds: For how long.
    :type seconds: float
    :return: Whether it has.
    :rtype: bool
    """
    # The signal's handler is a method of the command's own object.
    stop: StopSignals = signal.getsignal(signum).__self__
    until = time.monotonic() + seconds
    while not stop.requested and time.monotonic() < until:
        time.sleep(0.005)
    return stop.requested


def _signal_during_a_request(signum: int = signal.SIGTERM) -> Callable[[], None]:
    """
    :param signum: The signal.
    :type signum: int
    :return: What a :class:`Fault` calls to signal the process while S3 handles the request.
    :rtype: Callable
    """

    def _signal() -> None:
        """Signal the process."""
        os.kill(os.getpid(), signum)
        # The handler runs in the main thread, which is to have had the time for it when the answer comes. While that
        # waits for the answer itself, it may only notice the signal then.
        _is_noticed(signum, seconds=1)

    return _signal


@SIGNALS
@pytest.mark.parametrize("step", ["slot-image-id", "slot-image"])
def test_while_runnerd_runs(pool: Pool, s3: FakeS3, signum: int, step: str) -> None:
    """runnerd ends, with what it started, and removes its own unfinished file. The lock is released."""
    host = pool.gated_host(gate_id=True) if step == "slot-image-id" else pool.gated_host()
    host.output.write_bytes(OLD_IMAGE)
    host.signal_on(lambda: [run for run in host.runs if run["argv"][1] == step], signum)
    _assert_stopped(host, s3, host.run(), signum)
    assert host.output.read_bytes() == OLD_IMAGE


def test_a_runnerd_that_does_not_end(pool: Pool, s3: FakeS3) -> None:
    """runnerd and what it started ignore Ctrl-C: they are killed."""
    host = pool.gated_host(stubborn=True)
    host.signal_on(lambda: host.builds)
    with mock.patch.object(Runnerd, "END_SECONDS", 0.3):
        result = host.run()
    assert result.exit_code == 143
    assert not [pid for run in host.runs for pid in run["pids"] if alive(pid)]
    assert not s3.keys("locks/")


@SIGNALS
def test_while_it_waits(host: Host, s3: FakeS3, signum: int) -> None:
    """A host that waits ends at once, and leaves the other host's lock alone."""
    s3.put(LOCK_KEY, b"another host's")
    host.signal_on(lambda: s3.operations("locks/").count("PutObject") > 2, signum)
    result = host.run()
    assert result.exit_code == 128 + signum
    assert s3.keys("locks/") == [LOCK_KEY]
    assert not host.files


@SIGNALS
@pytest.mark.parametrize("operation", ["CreateMultipartUpload", "UploadPart", "CompleteMultipartUpload"])
def test_while_it_uploads(host: Host, s3: FakeS3, operation: str, signum: int) -> None:
    """The upload is aborted, whatever part of it the signal comes in, unless S3 ended it already."""
    s3.faults.append(Fault(operation, times=1, then=_signal_during_a_request(signum)))
    _assert_stopped(host, s3, host.run(), signum)
    assert s3.keys("images/") == ([IMAGE_KEY] if operation == "CompleteMultipartUpload" else [])


def test_while_a_part_is_sent(host: Host, s3: FakeS3) -> None:
    """The parts that are under way end with the signal: botocore doesn't send them again."""
    s3.faults.append(Fault("UploadPart", status=500, times=1, then=_signal_during_a_request()))
    _assert_stopped(host, s3, host.run())
    # The 4 parts of the image, and none of them twice.
    assert s3.operations("images/").count("UploadPart") <= 4


@SIGNALS
@pytest.mark.parametrize("fault", [{"status": 503, "code": "SlowDown"}, {"drop": True}], ids=["503", "no-answer"])
@pytest.mark.parametrize("operation", ["CreateMultipartUpload", "UploadPart", "CompleteMultipartUpload"])
def test_an_upload_is_not_tried_again(
    host: Host, s3: FakeS3, operation: str, fault: Dict[str, Any], signum: int
) -> None:
    """A request of the upload fails while the signal comes. botocore would send it again: nothing is published."""
    s3.faults.append(Fault(operation, times=1, then=_signal_during_a_request(signum), **fault))
    _assert_stopped(host, s3, host.run(), signum)
    assert not s3.keys("images/")
    sent = s3.operations("images/")
    assert sent.count(operation) <= (4 if operation == "UploadPart" else 1)
    assert sent.count("AbortMultipartUpload") == (0 if operation == "CreateMultipartUpload" else 1)


@pytest.mark.parametrize("size", [100, len(IMAGE)], ids=["one-part", "parts"])
@pytest.mark.parametrize("fault", [{"status": 503, "code": "SlowDown"}, {"drop": True}], ids=["503", "no-answer"])
def test_a_download_is_not_tried_again(host: Host, s3: FakeS3, fault: Dict[str, Any], size: int) -> None:
    """The same for the bytes of the image."""
    s3.put_image(IMAGE_ID, IMAGE[:size])
    host.output.write_bytes(OLD_IMAGE)
    s3.faults.append(Fault("GetObject", times=1, then=_signal_during_a_request(), **fault))
    _assert_stopped(host, s3, host.run())
    assert s3.operations().count("GetObject") <= -(-size // PART_SIZE)
    assert host.output.read_bytes() == OLD_IMAGE


def test_the_clean_up_is_tried_again(host: Host, s3: FakeS3) -> None:
    """The abort and the release of the lock go on after the signal, also when S3 fails them once."""
    s3.faults.append(Fault("UploadPart", times=1, then=_signal_during_a_request()))
    s3.faults.append(Fault("AbortMultipartUpload", status=503, code="SlowDown", times=1))
    s3.faults.append(Fault("DeleteObject", prefix="locks/", status=503, code="SlowDown", times=1))
    result = host.run()
    _assert_stopped(host, s3, result)
    assert s3.operations().count("AbortMultipartUpload") == 2
    assert s3.operations().count("DeleteObject") == 2
    assert "WARNING" not in result.output


@pytest.mark.parametrize("held", [False, True], ids=["free", "expired"])
def test_a_lock_whose_answer_is_lost(host: Host, s3: FakeS3, held: bool) -> None:
    """S3 gives this host the lock while the signal comes, and the answer is lost: the lock is still released."""
    host.output.write_bytes(OLD_IMAGE)
    if held:
        s3.put(LOCK_KEY, b"another host's")
        s3.pass_time(62)
    s3.faults.append(
        Fault("PutObject", prefix="locks/", after=int(held), times=1, lost=True, then=_signal_during_a_request())
    )
    _assert_stopped(host, s3, host.run())
    assert s3.operations("locks/")[-1] == "DeleteObject"
    assert s3.operations("images/") == ["HeadObject"]
    assert not host.builds
    assert host.output.read_bytes() == OLD_IMAGE


@SIGNALS
@pytest.mark.parametrize("fault", [{}, {"lost": True}], ids=["answered", "lost"])
def test_an_upload_that_was_already_whole(host: Host, s3: FakeS3, fault: Dict[str, Any], signum: int) -> None:
    """S3 publishes the image while the signal comes: it stays there, and its end isn't asked for again."""
    s3.faults.append(Fault("CompleteMultipartUpload", times=1, then=_signal_during_a_request(signum), **fault))
    _assert_stopped(host, s3, host.run(), signum)
    assert s3.objects[IMAGE_KEY].body == IMAGE
    assert s3.operations().count("CompleteMultipartUpload") == 1


def test_after_the_last_part(host: Host, s3: FakeS3) -> None:
    """All parts are sent when the signal comes: the upload is aborted, not finished."""
    s3.faults.append(Fault("UploadPart", after=3, times=1, then=_signal_during_a_request()))
    _assert_stopped(host, s3, host.run())
    assert s3.operations("images/").count("UploadPart") == 4
    assert "CompleteMultipartUpload" not in s3.operations("images/")


def test_a_download_ends_with_the_signal(host: Host, s3: FakeS3) -> None:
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
@pytest.mark.parametrize("operation", ["GetObject", "UploadPart"], ids=["download", "upload"])
def test_a_signal_that_the_main_thread_does_not_get(pool: Pool, s3: FakeS3, operation: str, signum: int) -> None:
    """Nothing wakes the main thread: another one gets the signal, and no part ends before the command noticed it."""
    parts = 200
    size = parts * PART_SIZE
    host = pool.host(image="0" * (size // 1000))
    host.output.write_bytes(OLD_IMAGE)
    if operation == "GetObject":
        s3.put_image(IMAGE_ID, os.urandom(size))
    noticed = []
    until = time.monotonic() + 10

    def _hold() -> None:
        """Keep the command waiting for the answer."""
        noticed.append(_is_noticed(signum, until - time.monotonic()))

    def _signal_and_hold() -> None:
        """Signal the thread that this runs in, one of the stand-in's, once the main thread has begun to wait."""
        time.sleep(0.5)
        signal.pthread_kill(threading.get_ident(), signum)
        _hold()

    s3.faults.append(Fault(operation, times=1, then=_signal_and_hold))
    s3.faults.append(Fault(operation, then=_hold))
    _assert_stopped(host, s3, host.run(), signum)
    assert noticed and all(noticed)
    assert s3.operations().count(operation) < parts / 2
    assert not s3.keys("images/") or operation == "GetObject"


@SIGNALS
def test_while_it_downloads(host: Host, s3: FakeS3, signum: int) -> None:
    """The command's own file is removed, and the output is as it was."""
    s3.put_image(IMAGE_ID, IMAGE)
    host.output.write_bytes(OLD_IMAGE)
    s3.faults.append(Fault("GetObject", times=1, then=_signal_during_a_request(signum)))
    _assert_stopped(host, s3, host.run(), signum)
    assert host.output.read_bytes() == OLD_IMAGE


@pytest.mark.parametrize("published", [True, False], ids=["there", "missing"])
@pytest.mark.parametrize(
    "fault",
    [{}, {"status": 403, "code": "AccessDenied"}, {"status": 409}, {"status": 503}, {"drop": True}],
    ids=["", "403", "409", "503", "no-answer"],
)
def test_while_it_looks(host: Host, s3: FakeS3, published: bool, fault: Dict[str, Any]) -> None:
    """The host does nothing with S3's answer to the look, whatever it is: that look is its only request."""
    host.output.write_bytes(OLD_IMAGE)
    if published:
        s3.put_image(IMAGE_ID, IMAGE)
    s3.faults.append(Fault("HeadObject", times=1, then=_signal_during_a_request(), **fault))
    _assert_stopped(host, s3, host.run())
    assert s3.operations() == ["HeadObject"]
    assert host.output.read_bytes() == OLD_IMAGE


@pytest.mark.parametrize("published", [True, False], ids=["there", "missing"])
def test_while_it_looks_under_the_lock(host: Host, s3: FakeS3, published: bool) -> None:
    """The lock is released, and the image is neither downloaded nor built."""
    host.output.write_bytes(OLD_IMAGE)
    signal_now = _signal_during_a_request()

    def _publish_and_signal() -> None:
        """Another host publishes the image just before the signal, or nobody does."""
        if published:
            s3.put_image(IMAGE_ID, IMAGE)
        signal_now()

    s3.faults.append(Fault("HeadObject", after=1, times=1, then=_publish_and_signal))
    _assert_stopped(host, s3, host.run())
    assert s3.operations("images/") == ["HeadObject", "HeadObject"]
    assert not host.builds
    assert host.output.read_bytes() == OLD_IMAGE


@pytest.mark.parametrize("fault", [{}, {"status": 503}, {"drop": True}], ids=["", "503", "no-answer"])
def test_while_a_download_begins(host: Host, s3: FakeS3, fault: Dict[str, Any]) -> None:
    """s3transfer looks for the image before it asks for its bytes: after a signal it does neither again."""
    s3.put_image(IMAGE_ID, IMAGE)
    host.output.write_bytes(OLD_IMAGE)
    s3.faults.append(Fault("HeadObject", after=1, times=1, then=_signal_during_a_request(), **fault))
    _assert_stopped(host, s3, host.run())
    assert s3.operations() == ["HeadObject", "HeadObject"]
    assert host.output.read_bytes() == OLD_IMAGE


def test_while_a_download_goes_to_the_disk(host: Host, s3: FakeS3) -> None:
    """The image is whole and verified when the signal comes: it doesn't take the place of an older one any more."""
    s3.put_image(IMAGE_ID, IMAGE)
    host.output.write_bytes(OLD_IMAGE)
    with mock.patch(
        "infrahouse_toolkit.github_runner.slot_image.staged_file.os.fsync",
        side_effect=lambda _descriptor: os.kill(os.getpid(), signal.SIGTERM),
    ):
        result = host.run()
    _assert_stopped(host, s3, result)
    assert host.output.read_bytes() == OLD_IMAGE


@pytest.mark.parametrize("operation", ["PutObject", "DeleteObject"], ids=["taken", "released"])
def test_while_the_lock_is_taken_or_released(host: Host, s3: FakeS3, operation: str) -> None:
    """No lock is left behind by a signal that comes while S3 handles the request for it, or its release."""
    host.output.write_bytes(OLD_IMAGE)
    s3.faults.append(Fault(operation, prefix="locks/", times=1, then=_signal_during_a_request()))
    _assert_stopped(host, s3, host.run())
    assert len(host.builds) == (0 if operation == "PutObject" else 1)


def test_the_next_host_goes_on_at_once(pool: Pool, s3: FakeS3) -> None:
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


def test_the_first_signal_counts() -> None:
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


def test_work_in_another_thread() -> None:
    """The main thread notices a signal that the work's thread got, and has what the work returned or raised."""

    def _work(what: str) -> str:
        """Get the signal, and wait for the main thread to notice it."""
        signal.pthread_kill(threading.get_ident(), signal.SIGTERM)
        assert _is_noticed(signal.SIGTERM, PATIENCE)
        return what

    with StopSignals() as stop:
        assert stop.run(_work, what="done") == "done"
        with pytest.raises(SystemExit) as stopped:
            stop.run(stop.check)
        # The wait for the work ends with an error of this class too, every time that it isn't over.
        with pytest.raises(TimeoutError, match="the work's own"):
            stop.run(mock.Mock(side_effect=TimeoutError("the work's own")))
    assert stopped.value.code == 143


def test_a_handler_that_python_did_not_install() -> None:
    """The default takes the place of a handler that Python can't give back."""
    with mock.patch("infrahouse_toolkit.github_runner.slot_image.stop.signal.signal", return_value=None) as install:
        with StopSignals():
            install.reset_mock()
    assert install.call_args_list == [mock.call(signum, signal.SIG_DFL) for signum in StopSignals.SIGNALS]
