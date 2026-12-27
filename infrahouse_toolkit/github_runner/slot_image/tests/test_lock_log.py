"""
Tests for ``ih-github runner-slot-image`` (SEC-94): what infrahouse-core's lock logs while the command uses it.
"""

import inspect
import logging
import re
import time
from typing import Any
from unittest import mock

import pytest
from botocore.exceptions import ClientError
from infrahouse_core.aws import s3_lock

from infrahouse_toolkit.github_runner.slot_image.lock_log import LockLog
from infrahouse_toolkit.github_runner.slot_image.tests.conftest import (
    IMAGE,
    IMAGE_KEY,
    LOCK_KEY,
    Host,
    Pool,
    wait_until,
)
from infrahouse_toolkit.github_runner.slot_image.tests.fake_s3 import (
    SENTINEL,
    FakeS3,
    Fault,
)

#: The module's logger, which core's lock logs with.
CORE = logging.getLogger("infrahouse_core.aws.s3_lock")


def _log(caplog: pytest.LogCaptureFixture, level: int, message: str, *args: Any) -> logging.LogRecord:
    """
    Log something as core's lock does, while a :class:`LockLog` is at work.

    :param caplog: pytest's fixture.
    :type caplog: LogCaptureFixture
    :param level: The record's level.
    :type level: int
    :param message: Its format string.
    :type message: str
    :param args: Its arguments.
    :type args: Any
    :return: The record, as a handler gets it.
    :rtype: LogRecord
    """
    with caplog.at_level(logging.DEBUG), LockLog():
        CORE.log(level, message, *args)
    return caplog.records[-1]


@pytest.mark.parametrize("message", [*LockLog.QUOTING, *LockLog.OWN])
def test_the_messages_are_cores(message: str) -> None:
    """Core still logs with these format strings. If it doesn't, what it logs instead needs a look."""
    assert f'"{message}"' in inspect.getsource(s3_lock)


@pytest.mark.parametrize("message", LockLog.QUOTING)
def test_the_locks_content_is_left_out(caplog: pytest.LogCaptureFixture, message: str) -> None:
    """The last argument quotes it. What is logged in its place says the same without it."""
    args = {2: ("the-lock", SENTINEL), 4: ("the-lock", "this-host", 75, SENTINEL)}[message.count("%")]
    text = _log(caplog, logging.INFO, message, *args).getMessage()
    assert "the-lock" in text
    assert SENTINEL not in text


@pytest.mark.parametrize("conversion", ["%r", "%s"])
def test_an_error_has_no_text_of_s3s(caplog: pytest.LogCaptureFixture, conversion: str) -> None:
    """Of an answer, the status and the code are what is logged."""
    err = ClientError(
        {"Error": {"Code": "Busy", "Message": SENTINEL}, "ResponseMetadata": {"HTTPStatusCode": 503}}, "PutObject"
    )
    record = _log(caplog, logging.WARNING, f"Couldn't renew it, trying again in %g s: {conversion}", 1.0, err)
    assert record.getMessage() == "Couldn't renew it, trying again in 1 s: AWS answered PutObject with HTTP 503 Busy"


def test_a_message_that_is_not_known(caplog: pytest.LogCaptureFixture) -> None:
    """Text in a message that this version of the toolkit doesn't know can come from anywhere."""
    record = _log(caplog, logging.ERROR, "A new message, %d, about %s", 7, SENTINEL)
    assert record.getMessage() == "A new message, 7, about (left out)"
    assert (record.levelno, record.levelname) == (logging.WARNING, "WARNING")


def test_it_ends_with_the_block(caplog: pytest.LogCaptureFixture) -> None:
    """Whoever uses core's lock otherwise gets its log as it is."""
    _log(caplog, logging.ERROR, "Lost the lock %s: %s", "the-lock", "why")
    CORE.error("Lost the lock %s: %s", "the-lock", "why")
    assert [(record.levelname, record.getMessage()) for record in caplog.records] == [
        ("WARNING", "Lost the lock the-lock"),
        ("ERROR", "Lost the lock the-lock: why"),
    ]


def test_a_failed_build_and_a_failed_release(pool: Pool, s3: FakeS3) -> None:
    """Core logs the release's error itself then: the log has its status and code, and none of its text."""
    host = pool.host(exit=1)
    s3.faults.append(Fault("DeleteObject", prefix="locks/", status=403, code="AccessDenied"))
    result = host.run()
    assert result.exit_code == 1
    [warning] = [line for line in result.output.splitlines() if "WARNING" in line]
    assert f"Couldn't delete the lock s3://{s3.bucket}/{LOCK_KEY}, its lease will end it: AWS answered" in warning
    assert warning.endswith("AWS answered DeleteObject with HTTP 403 AccessDenied")
    assert "runnerd's slot-image for" in result.output.splitlines()[-1]
    assert SENTINEL not in result.output


def test_a_renewal_that_fails_and_a_loss(pool: Pool, s3: FakeS3) -> None:
    """During the build S3 fails a renewal, and then another host has the lock: warnings, and the host has its image."""
    host = pool.gated_host()
    s3.faults.append(Fault("PutObject", prefix="locks/", after=1, times=2, status=500))

    def _take_over() -> None:
        """Another holder's lock is in the bucket, with text of its own. The build ends once the renewal saw it."""
        looks = len(s3.requests_for("locks/", "GetObject"))
        s3.put(LOCK_KEY, f'{{"holder": "{SENTINEL}", "host": "{SENTINEL}", "pid": 1, "lease": 60}}'.encode())
        wait_until(lambda: len(s3.requests_for("locks/", "GetObject")) > looks, "a look at the other lock")
        host.gate.touch()

    host.when(lambda: len(s3.requests_for("locks/", "PutObject")) > 4, _take_over)
    with mock.patch.multiple(s3_lock, _RENEWALS_PER_LEASE=1200, _RETRY_PAUSE=0.05):
        result = host.run()
    assert result.exit_code == 0, result.output
    assert host.output.read_bytes() == IMAGE
    assert s3.objects[IMAGE_KEY].body == IMAGE
    warnings = [line for line in result.output.splitlines() if "WARNING" in line]
    lock = f"the lock s3://{s3.bucket}/{LOCK_KEY}"
    assert f"Couldn't renew {lock}, trying again in 0.05 s: AWS answered PutObject with HTTP 500 InternalError" in (
        warnings[0]
    )
    assert warnings[1].endswith(f"Lost {lock}")
    assert "was lost before its work was done" in warnings[-1]
    assert "ERROR" not in result.output
    assert SENTINEL not in result.output


def test_a_lock_that_is_taken_over(host: Host, s3: FakeS3) -> None:
    """The lock of a host that died has any content: the log says how old it was, and not whose."""
    began = time.monotonic()
    s3.put(LOCK_KEY, SENTINEL.encode())
    s3.pass_time(62)
    result = host.run()
    passed = time.monotonic() - began
    assert result.exit_code == 0, result.output
    said = re.search(r"its last holder's lease was over, and it was written (\d+) s ago", result.output)
    # The run's own time comes on top, however slow the machine is. S3's times are whole seconds, so their difference
    # can be one more.
    assert 62 <= int(said[1]) <= 62 + passed + 1
    assert SENTINEL not in result.output
