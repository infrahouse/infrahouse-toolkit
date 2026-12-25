"""
Tests for ``ih-github runner-slot-image`` (SEC-94): how long a host waits for another one's image.

The command's clock is the test's here: a pause moves it, and a request does only when the test says so.
"""

from typing import Iterator
from unittest import mock

import pytest

from infrahouse_toolkit.github_runner.slot_image.runner_slot_image import (
    RunnerSlotImage,
)
from infrahouse_toolkit.github_runner.slot_image.tests.conftest import (
    IMAGE,
    IMAGE_ID,
    IMAGE_KEY,
    LOCK_KEY,
    OLD_IMAGE,
    Host,
)
from infrahouse_toolkit.github_runner.slot_image.tests.fake_s3 import FakeS3, Fault


class Clock:
    """
    What the command's modules have in the place of ``time``.
    """

    def __init__(self) -> None:
        self.now = 0.0

    # --- Public methods ---

    def monotonic(self) -> float:
        """
        :return: The time on this clock, in seconds.
        :rtype: float
        """
        return self.now

    def sleep(self, seconds: float) -> None:
        """
        Move the clock forward, at once.

        :param seconds: By how much.
        :type seconds: float
        """
        self.now += seconds


@pytest.fixture(name="clock")
def _clock() -> Iterator[Clock]:
    """
    :return: The command's clock.
    :rtype: Iterator
    """
    clock = Clock()
    package = "infrahouse_toolkit.github_runner.slot_image"
    with mock.patch(f"{package}.runner_slot_image.time", clock), mock.patch(f"{package}.stop.time", clock):
        yield clock


def test_waits_as_long_as_the_timeout(host: Host, s3: FakeS3, clock: Clock) -> None:
    """Another host has the lock and publishes nothing: the host asks until the time is over, and not longer."""
    s3.put(LOCK_KEY, b"another host's")
    host.output.write_bytes(OLD_IMAGE)
    asked = []
    s3.faults.append(Fault("PutObject", prefix="locks/", then=lambda: asked.append(clock.now)))
    result = host.run(timeout=1.01)
    assert result.exit_code == 1
    assert clock.now == pytest.approx(1.01)
    # The pause is 0.05 seconds in these tests: 0, 0.05, ..., 1. The last one is only as long as the time that is left.
    assert asked == [pytest.approx(0.05 * number) for number in range(21)]
    last = result.output.splitlines()[-1]
    assert f"No other host published s3://{s3.bucket}/{IMAGE_KEY} in the 1.01 seconds that this one waits." in last
    assert last.endswith(f"The last try: The lock s3://{s3.bucket}/{LOCK_KEY} is another host's.")
    assert host.output.read_bytes() == OLD_IMAGE
    assert not host.builds
    assert s3.keys("locks/") == [LOCK_KEY]


@pytest.mark.usefixtures("clock")
def test_failures_are_counted_in_a_row(host: Host, s3: FakeS3) -> None:
    """A try that S3 answered ends the count: a host that waits for long meets more failures than it may in a row."""
    s3.put(LOCK_KEY, b"another host's")
    for after in range(0, 2 * RunnerSlotImage.TRIES, 2):
        s3.faults.append(Fault("PutObject", prefix="locks/", status=500, times=1, after=after))
    result = host.run(timeout=1)
    assert result.exit_code == 1
    assert result.output.count("Trying again.") == RunnerSlotImage.TRIES
    assert "No other host published" in result.output


@pytest.mark.parametrize("fault", [{"status": 500}, {"status": 409, "code": "ConditionalRequestConflict"}, {}])
def test_a_slow_request_for_the_lock(host: Host, s3: FakeS3, clock: Clock, fault: dict) -> None:
    """The time runs out while S3 answers, whatever the answer: no new try begins, though the lock is free by then."""
    s3.put(LOCK_KEY, b"another host's")

    def _answer_late() -> None:
        """The answer comes after the deadline. If it isn't an error, it is that the lock is held."""
        clock.sleep(0.22)
        if fault:
            del s3.objects[LOCK_KEY]

    s3.faults.append(Fault("PutObject", prefix="locks/", after=1, times=1, then=_answer_late, **fault))
    result = host.run(timeout=0.1)
    assert result.exit_code == 1
    assert "No other host published" in result.output.splitlines()[-1]
    assert not host.builds
    assert s3.operations("images/") == ["HeadObject", "HeadObject"]
    assert s3.operations("locks/").count("PutObject") == 2


@pytest.mark.parametrize("published", [False, True], ids=["missing", "there"])
def test_a_slow_look(host: Host, s3: FakeS3, clock: Clock, published: bool) -> None:
    """The time runs out during a look: the host doesn't ask for the lock, but it takes an image that is there."""
    s3.put(LOCK_KEY, b"another host's")

    def _answer_late() -> None:
        """The other host is done, or gone, by the time that the answer comes."""
        clock.sleep(5)
        del s3.objects[LOCK_KEY]
        if published:
            s3.put_image(IMAGE_ID, IMAGE)

    s3.faults.append(Fault("HeadObject", after=1, times=1, then=_answer_late))
    result = host.run(timeout=1)
    assert result.exit_code == (0 if published else 1), result.output
    assert host.output.exists() == published
    assert not host.builds
    assert s3.operations("locks/").count("PutObject") == 1


def test_a_lock_that_comes_late(host: Host, s3: FakeS3, clock: Clock) -> None:
    """The time runs out while S3 gives this host the lock: it is released, and the host doesn't even look."""
    s3.put(LOCK_KEY, b"another host's")
    host.output.write_bytes(OLD_IMAGE)

    def _answer_late() -> None:
        """The other host is gone by the time that S3 handles the request."""
        clock.sleep(0.22)
        del s3.objects[LOCK_KEY]

    s3.faults.append(Fault("PutObject", prefix="locks/", after=1, times=1, then=_answer_late))
    result = host.run(timeout=0.1)
    assert result.exit_code == 1
    assert "No other host published" in result.output.splitlines()[-1]
    assert s3.operations() == [
        *("HeadObject", "PutObject", "GetObject"),
        *("HeadObject", "PutObject", "GetObject", "DeleteObject"),
    ]
    assert not host.builds
    assert not s3.keys("locks/")
    assert host.output.read_bytes() == OLD_IMAGE


@pytest.mark.parametrize("published", [False, True], ids=["missing", "there"])
def test_a_slow_look_under_the_lock(host: Host, s3: FakeS3, clock: Clock, published: bool) -> None:
    """The time runs out during the look that comes after the lock: no build begins, but an image is downloaded."""
    s3.put(LOCK_KEY, b"another host's")
    s3.faults.append(Fault("HeadObject", after=1, times=1, then=lambda: s3.objects.pop(LOCK_KEY)))

    def _answer_late() -> None:
        """Another host published the image just before this one got the lock, or none did."""
        clock.sleep(5)
        if published:
            s3.put_image(IMAGE_ID, IMAGE)

    s3.faults.append(Fault("HeadObject", after=1, times=1, then=_answer_late))
    result = host.run(timeout=1)
    assert result.exit_code == (0 if published else 1), result.output
    assert host.output.exists() == published
    assert not host.builds
    assert not s3.keys("locks/")


@pytest.mark.usefixtures("clock")
def test_no_time_to_wait(host: Host, s3: FakeS3) -> None:
    """With --timeout 0 a host still tries once: it doesn't wait for another one, and it builds if it needn't."""
    s3.put(LOCK_KEY, b"another host's")
    result = host.run(timeout=0)
    assert result.exit_code == 1
    assert s3.operations("locks/").count("PutObject") == 1
    del s3.objects[LOCK_KEY]
    assert host.run(timeout=0).exit_code == 0
    assert len(host.builds) == 1


def test_a_409_to_every_look(host: Host, s3: FakeS3, clock: Clock) -> None:
    """S3 never says whether the image is there: the host tries until its time is over, and never builds."""
    s3.put_image(IMAGE_ID, IMAGE)
    host.output.write_bytes(OLD_IMAGE)
    s3.faults.append(Fault("HeadObject", status=409, code="ConditionalRequestConflict"))
    result = host.run(timeout=0.5)
    assert result.exit_code == 1
    assert clock.now == pytest.approx(0.5)
    assert s3.operations().count("HeadObject") > RunnerSlotImage.TRIES
    assert "HTTP 409" in result.output.splitlines()[-1]
    assert not s3.operations("locks/")
    assert not host.builds
    assert host.output.read_bytes() == OLD_IMAGE
