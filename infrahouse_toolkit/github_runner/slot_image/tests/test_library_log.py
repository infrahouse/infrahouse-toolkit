"""
Tests for ``ih-github runner-slot-image`` (SEC-94): what boto3 and the libraries under it log during a run.
"""

import logging
from contextlib import nullcontext
from typing import Any, Dict
from unittest import mock

import pytest

from infrahouse_toolkit.github_runner.slot_image.library_log import LibraryLog
from infrahouse_toolkit.github_runner.slot_image.tests.conftest import (
    IMAGE,
    IMAGE_ID,
    LOCK_KEY,
    Host,
)
from infrahouse_toolkit.github_runner.slot_image.tests.fake_s3 import (
    SENTINEL,
    FakeS3,
    Fault,
)

#: A refusal, whose body has S3's text.
REFUSED: Dict[str, Any] = {"status": 403, "code": "AccessDenied"}

DEBUG = pytest.mark.parametrize("debug", [False, True], ids=["", "debug"])


@DEBUG
@pytest.mark.parametrize(
    "operation, fault",
    [
        ("GetObject", REFUSED),
        ("GetObject", {"status": 503, "code": "SlowDown"}),
        ("GetObject", {"malformed": "Last-Modified"}),
        ("GetObject", {"malformed": "Content-Range"}),
        ("GetObject", {"cut": True}),
        ("HeadObject", {"malformed": "Content-Length"}),
        ("HeadObject", {"extra": f"Expires: {SENTINEL}"}),
        ("HeadObject", {"extra": SENTINEL}),
    ],
)
def test_a_host_that_downloads(host: Host, s3: FakeS3, operation: str, fault: Dict[str, Any], debug: bool) -> None:
    """Nothing in the whole output is S3's, whatever comes instead of the image, or with it."""
    s3.put_image(IMAGE_ID, IMAGE)
    s3.faults.append(Fault(operation, **fault))
    result = host.run(debug=debug)
    assert result.exit_code == (0 if "extra" in fault else 1)
    assert SENTINEL not in result.output
    assert "Traceback" not in result.output


@DEBUG
@pytest.mark.parametrize(
    "operation, fault",
    [
        ("CreateMultipartUpload", REFUSED),
        ("UploadPart", REFUSED),
        ("UploadPart", {"extra": SENTINEL, **REFUSED}),
        ("CompleteMultipartUpload", REFUSED),
        ("CompleteMultipartUpload", {"garbled": True}),
    ],
)
def test_a_host_that_builds(host: Host, s3: FakeS3, operation: str, fault: Dict[str, Any], debug: bool) -> None:
    """The same for an upload, and for its abort and the release of the lock, which S3 refuses too."""
    s3.faults.append(Fault(operation, **fault))
    s3.faults.append(Fault("AbortMultipartUpload", **REFUSED))
    s3.faults.append(Fault("DeleteObject", prefix="locks/", **REFUSED))
    result = host.run(debug=debug)
    assert result.exit_code == 0, result.output
    assert "Couldn't upload" in result.output
    assert "Couldn't release the lock" in result.output
    assert SENTINEL not in result.output
    assert "Traceback" not in result.output


@DEBUG
@pytest.mark.parametrize("operation, fault", [("PutObject", REFUSED), ("GetObject", REFUSED), ("GetObject", {})])
def test_a_host_that_waits(host: Host, s3: FakeS3, operation: str, fault: Dict[str, Any], debug: bool) -> None:
    """The same for the lock: refused, or with a content that is nobody's name."""
    s3.put(LOCK_KEY, SENTINEL.encode())
    s3.faults.append(Fault(operation, prefix="locks/", **fault))
    result = host.run(debug=debug, timeout=0)
    assert result.exit_code == 1
    assert SENTINEL not in result.output
    assert "Traceback" not in result.output


@pytest.mark.parametrize(
    "operation, fault, debug",
    [
        ("GetObject", REFUSED, True),
        ("HeadObject", {"extra": f"Expires: {SENTINEL}"}, True),
        ("HeadObject", {"extra": SENTINEL}, False),
    ],
    ids=["s3transfer", "botocore", "urllib3"],
)
def test_what_the_libraries_would_log(
    host: Host, s3: FakeS3, operation: str, fault: Dict[str, Any], debug: bool
) -> None:
    """Without :class:`LibraryLog` S3's text is in the output: the tests above are about something."""
    s3.put_image(IMAGE_ID, IMAGE)
    s3.faults.append(Fault(operation, **fault))
    with mock.patch("infrahouse_toolkit.github_runner.slot_image.runner_slot_image.LibraryLog", nullcontext):
        assert SENTINEL in host.run(debug=debug).output


@pytest.mark.parametrize("error", [None, SystemExit])
def test_the_loggers_are_as_before(error: type) -> None:
    """The levels are back after the block, however it ends. Loggers of others never change."""
    names = [*LibraryLog.LIBRARIES, "s3transfer.tasks", "infrahouse_core.aws.s3_lock"]
    loggers = {name: logging.getLogger(name) for name in names}
    levels = {name: logger.level for name, logger in loggers.items()}
    loggers["s3transfer"].setLevel(logging.DEBUG)
    try:
        with pytest.raises(error) if error else nullcontext(), LibraryLog():
            assert not loggers["s3transfer.tasks"].isEnabledFor(logging.CRITICAL)
            assert loggers["infrahouse_core.aws.s3_lock"].level == levels["infrahouse_core.aws.s3_lock"]
            if error:
                raise error
        assert loggers["s3transfer.tasks"].isEnabledFor(logging.DEBUG)
        assert {name: logger.level for name, logger in loggers.items()} == {**levels, "s3transfer": logging.DEBUG}
    finally:
        loggers["s3transfer"].setLevel(levels["s3transfer"])
