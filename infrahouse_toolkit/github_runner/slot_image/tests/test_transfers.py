"""
Tests for ``ih-github runner-slot-image`` (SEC-94): downloads and uploads that go wrong.
"""

import errno
import hashlib
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional
from unittest import mock

import pytest
from boto3 import Session
from botocore.client import BaseClient
from botocore.parsers import ResponseParser, ResponseParserError
from click.testing import Result

from infrahouse_toolkit.github_runner.slot_image.bucket import SlotImageBucket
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
)
from infrahouse_toolkit.github_runner.slot_image.tests.fake_s3 import (
    SENTINEL,
    FakeS3,
    Fault,
)

#: S3's answer when another request for the same key was in flight.
CONFLICT = {"status": 409, "code": "ConditionalRequestConflict"}
#: The end of the line about an object that isn't the image: what gets the pool past it.
WAY_OUT = (
    " No host can replace or delete that object: once somebody with s3:DeleteObject on it has deleted it, the next host"
    " builds the image again."
)
#: How many parts a transfer has under way at once: as many as the command says, and never fewer than 4, whatever that
#: says. With one at a time a transfer would take many times as long.
TOGETHER = max(4, SlotImageBucket.PARALLEL_PARTS)


def _assert_upload_failed(host: Host, s3: FakeS3, result: Result) -> str:
    """
    Check that the host has its image after an upload that failed, and that nothing of S3's text is in the output.

    :param host: The host.
    :type host: Host
    :param s3: The stand-in for S3.
    :type s3: FakeS3
    :param result: The run's result.
    :type result: Result
    :return: The line about the upload.
    :rtype: str
    """
    assert result.exit_code == 0, result.output
    assert host.output.read_bytes() == IMAGE
    assert not s3.keys("locks/")
    assert SENTINEL not in result.output
    assert "Traceback" not in result.output
    [error] = [line for line in result.output.splitlines() if "ERROR" in line]
    assert f"Couldn't upload {host.output} to s3://{s3.bucket}/{IMAGE_KEY}: " in error
    return error


def _last_line(output: str) -> str:
    """
    :param output: The command's log.
    :type output: str
    :return: Its last line.
    :rtype: str
    """
    return output.splitlines()[-1]


@contextmanager
def _unreadable(operation: str, error: type) -> Iterator[None]:
    """
    Have botocore fail on S3's answers to an operation, with S3's text in the error.

    :param operation: The operation.
    :type operation: str
    :param error: The error's class.
    :type error: type
    :return: Nothing: the ``with`` statement has no value.
    :rtype: Iterator
    """
    parse = ResponseParser.parse

    def _parse(parser: ResponseParser, response: Dict[str, Any], shape: Any) -> Dict[str, Any]:
        """In the place of botocore's method."""
        if shape is not None and shape.name == f"{operation}Output":
            raise error(SENTINEL)
        return parse(parser, response, shape)

    with mock.patch.object(ResponseParser, "parse", _parse):
        yield


# --- Downloads ---


def test_a_download_with_another_sha256(host: Host, s3: FakeS3) -> None:
    """What came isn't what was uploaded: it never gets the output's name, and is removed."""
    s3.put(IMAGE_KEY, IMAGE, sha256=hashlib.sha256(OLD_IMAGE).hexdigest())
    host.output.write_bytes(OLD_IMAGE)
    result = host.run()
    assert result.exit_code == 1
    assert "isn't the image: its SHA-256 is" in _last_line(result.output)
    assert _last_line(result.output).endswith(WAY_OUT)
    assert host.output.read_bytes() == OLD_IMAGE
    assert host.files == ["slot.qcow2"]
    assert not host.builds
    assert not s3.operations("locks/")


@pytest.mark.parametrize(
    "metadata",
    [{}, {"sha256": ""}, {"sha256": SENTINEL}, {"sha256": hashlib.sha256(IMAGE).hexdigest() + "0"}],
    ids=["none", "empty", "text", "long"],
)
def test_an_image_without_a_sha256(host: Host, s3: FakeS3, metadata: Dict[str, str]) -> None:
    """There is nothing to compare a download with: nothing is downloaded."""
    s3.put(IMAGE_KEY, IMAGE, **metadata)
    result = host.run()
    assert result.exit_code == 1
    assert f"s3://{s3.bucket}/{IMAGE_KEY} has no SHA-256 in its metadata" in _last_line(result.output)
    assert _last_line(result.output).endswith(WAY_OUT)
    assert SENTINEL not in result.output
    assert not host.files
    assert "GetObject" not in s3.operations()
    assert not host.builds
    assert not s3.operations("locks/")


def test_after_a_bad_object_is_deleted(pool: Pool, s3: FakeS3) -> None:
    """No host gets past it, the first one that asks again neither. Without it, the next host builds."""
    first, second = pool.host(), pool.host()
    s3.put(IMAGE_KEY, IMAGE)
    assert [host.run().exit_code for host in (first, second, first)] == [1, 1, 1]
    del s3.objects[IMAGE_KEY]
    assert second.run().exit_code == 0
    assert len(second.builds) == 1
    assert first.run().exit_code == 0
    assert not first.builds
    assert first.output.read_bytes() == second.output.read_bytes() == IMAGE


@pytest.mark.parametrize(
    "fault",
    [
        {"cut": True},
        {"drop": True},
        {"cut": True, "after": 2},
        {"status": 403, "code": "AccessDenied"},
        {"status": 404, "code": "NoSuchKey"},
        {"status": 412, "code": "PreconditionFailed"},
        {"status": 500},
        {"status": 503, "code": "SlowDown"},
    ],
    ids=["cut-short", "no-answer", "cut-short-later", "403", "404", "412", "500", "503"],
)
def test_a_download_that_fails(host: Host, s3: FakeS3, fault: Dict[str, Any]) -> None:
    """A download that doesn't end never gets the output's name, and is removed. The host doesn't build then."""
    s3.put_image(IMAGE_ID, IMAGE)
    s3.faults.append(Fault("GetObject", **fault))
    host.output.write_bytes(OLD_IMAGE)
    result = host.run()
    assert result.exit_code == 1, result.output
    assert f"Couldn't download s3://{s3.bucket}/{IMAGE_KEY} to {host.output}: " in _last_line(result.output)
    assert SENTINEL not in result.output
    assert host.output.read_bytes() == OLD_IMAGE
    assert host.files == ["slot.qcow2"]
    assert not host.builds


@pytest.mark.parametrize("fault", [{"cut": True}, {"drop": True}, {"status": 500}], ids=["cut-short", "drop", "500"])
def test_a_download_that_fails_once(host: Host, s3: FakeS3, fault: Dict[str, Any]) -> None:
    """A part that breaks off is asked for again."""
    s3.put_image(IMAGE_ID, IMAGE)
    s3.faults.append(Fault("GetObject", times=1, **fault))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert host.output.read_bytes() == IMAGE


def test_a_409_to_a_download(host: Host, s3: FakeS3) -> None:
    """Another request for the image was in flight: the download is begun again."""
    s3.put_image(IMAGE_ID, IMAGE)
    host.output.write_bytes(OLD_IMAGE)
    s3.faults.append(Fault("GetObject", after=1, times=1, **CONFLICT))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert host.output.read_bytes() == IMAGE
    assert host.files == ["slot.qcow2"]
    assert "downloading again" in result.output
    assert "ERROR" not in result.output and "WARNING" not in result.output


def test_a_409_to_every_download(host: Host, s3: FakeS3) -> None:
    """The download is given up after a few times. The host doesn't build then, and an older output is as it was."""
    s3.put_image(IMAGE_ID, IMAGE)
    host.output.write_bytes(OLD_IMAGE)
    s3.faults.append(Fault("GetObject", **CONFLICT))
    result = host.run()
    assert result.exit_code == 1
    assert result.output.count("downloading again") == SlotImageBucket.TRANSFER_ATTEMPTS - 1
    assert _last_line(result.output).endswith("HTTP 409 ConditionalRequestConflict.")
    assert host.output.read_bytes() == OLD_IMAGE
    assert host.files == ["slot.qcow2"]
    assert not host.builds


@pytest.mark.parametrize(
    "operation, after, header",
    [
        ("HeadObject", 1, "Content-Length"),
        ("HeadObject", 1, "Last-Modified"),
        ("GetObject", 0, "Content-Length"),
        ("GetObject", 0, "Content-Range"),
        ("GetObject", 0, "Last-Modified"),
        ("GetObject", 2, "Last-Modified"),
    ],
)
def test_a_download_whose_answer_can_not_be_read(
    host: Host, s3: FakeS3, operation: str, after: int, header: str
) -> None:
    """A header of S3's isn't what it should be: a failed download, in one line, without what the header says."""
    s3.put_image(IMAGE_ID, IMAGE)
    host.output.write_bytes(OLD_IMAGE)
    s3.faults.append(Fault(operation, after=after, malformed=header))
    result = host.run()
    assert result.exit_code == 1
    assert f"Couldn't download s3://{s3.bucket}/{IMAGE_KEY} to {host.output}: " in _last_line(result.output)
    assert SENTINEL not in result.output
    assert "Traceback" not in result.output
    assert host.output.read_bytes() == OLD_IMAGE
    assert host.files == ["slot.qcow2"]
    assert not host.builds


def test_a_download_whose_look_is_not_whole(host: Host, s3: FakeS3) -> None:
    """s3transfer looks for the image itself first. Its answer doesn't say the size: a failed download."""
    s3.put_image(IMAGE_ID, IMAGE)
    s3.faults.append(Fault("HeadObject", after=1, without="Content-Length"))
    result = host.run()
    assert result.exit_code == 1
    assert _last_line(result.output).endswith(
        f"to {host.output}: S3's answer to HeadObject or GetObject can't be read (KeyError)."
    )
    assert not host.files


@pytest.mark.parametrize("become", ["file", "link", "nothing"])
def test_a_download_whose_file_is_replaced(host: Host, s3: FakeS3, become: str) -> None:
    """The name of the unfinished download is another file's by its end: that one isn't published and isn't removed."""
    s3.put_image(IMAGE_ID, IMAGE)
    host.output.write_bytes(OLD_IMAGE)
    other = host.directory / "unrelated"
    other.write_bytes(b"unrelated")
    names: List[Path] = []

    def _replace() -> None:
        """What the test does during the download."""
        [path] = host.directory.glob("*.download")
        path.unlink()
        if become == "file":
            path.write_bytes(b"unrelated")
        elif become == "link":
            path.symlink_to(other)
        names.append(path)

    s3.faults.append(Fault("GetObject", times=1, then=_replace))
    result = host.run()
    assert result.exit_code == 1
    [path] = names
    assert f"{path} isn't the file any more that this run downloaded to" in _last_line(result.output)
    assert host.output.read_bytes() == OLD_IMAGE
    assert other.read_bytes() == b"unrelated"
    assert path.is_symlink() == (become == "link")
    assert not path.exists() if become == "nothing" else path.read_bytes() == b"unrelated"


def test_a_download_whose_file_is_moved_behind_a_link(host: Host, s3: FakeS3) -> None:
    """The name is a link to the download itself: the output must not become a link to a file somewhere else."""
    s3.put_image(IMAGE_ID, IMAGE)
    host.output.write_bytes(OLD_IMAGE)
    moved = host.directory / "moved"

    def _move() -> None:
        """What the test does during the download."""
        [path] = host.directory.glob("*.download")
        path.rename(moved)
        path.symlink_to(moved)

    s3.faults.append(Fault("GetObject", times=1, then=_move))
    result = host.run()
    assert result.exit_code == 1
    assert "isn't the file any more that this run downloaded to" in _last_line(result.output)
    assert not host.output.is_symlink()
    assert host.output.read_bytes() == OLD_IMAGE
    assert moved.read_bytes() == IMAGE


def test_a_download_that_can_not_be_removed(host: Host, s3: FakeS3) -> None:
    """What the download failed with is the error, and that its file stays there is a warning."""
    s3.put_image(IMAGE_ID, IMAGE)
    s3.faults.append(Fault("GetObject", status=403, code="AccessDenied"))
    with mock.patch(
        "infrahouse_toolkit.github_runner.slot_image.staged_file.os.unlink",
        side_effect=PermissionError(errno.EACCES, "Permission denied"),
    ):
        result = host.run()
    assert result.exit_code == 1
    assert "HTTP 403 AccessDenied" in _last_line(result.output)
    [warning] = [line for line in result.output.splitlines() if "WARNING" in line]
    assert warning.endswith(".download: Permission denied.")


def test_the_parts_of_a_download_overlap(host: Host, s3: FakeS3) -> None:
    """S3 answers none of :data:`TOGETHER` requests before it has them all."""
    s3.put_image(IMAGE_ID, os.urandom(TOGETHER * PART_SIZE))
    together = threading.Barrier(TOGETHER, timeout=10)
    s3.faults.append(Fault("GetObject", times=TOGETHER, then=together.wait))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert not together.broken


def test_a_download_to_a_directory_that_is_not_there(host: Host, s3: FakeS3) -> None:
    """The error names the output and says what is wrong with it."""
    s3.put_image(IMAGE_ID, IMAGE)
    output = host.directory / "missing" / "slot.qcow2"
    result = host.run(output=output)
    assert result.exit_code == 1
    assert _last_line(result.output).endswith(f"to {output}: No such file or directory.")


def test_a_download_to_a_full_disk(host: Host, s3: FakeS3) -> None:
    """The bytes don't get to the disk: the file doesn't get the output's name."""
    s3.put_image(IMAGE_ID, IMAGE)
    host.output.write_bytes(OLD_IMAGE)
    full = OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
    with mock.patch("infrahouse_toolkit.github_runner.slot_image.staged_file.os.fsync", side_effect=full):
        result = host.run()
    assert result.exit_code == 1
    assert _last_line(result.output).endswith("No space left on device.")
    assert host.output.read_bytes() == OLD_IMAGE
    assert host.files == ["slot.qcow2"]


def test_the_download_has_a_file_of_its_own(host: Host, s3: FakeS3) -> None:
    """Until it is whole, a download is in a new file beside the output, and the output is as it was."""
    s3.put_image(IMAGE_ID, IMAGE)
    host.output.write_bytes(OLD_IMAGE)
    seen = []
    s3.faults.append(Fault("GetObject", times=1, then=lambda: seen.append((host.files, host.output.read_bytes()))))
    assert host.run().exit_code == 0
    [(files, output)] = seen
    assert output == OLD_IMAGE
    [beside] = [name for name in files if name != "slot.qcow2"]
    assert beside.startswith("slot.qcow2.") and beside.endswith(".download")
    assert host.files == ["slot.qcow2"]


# --- Uploads ---


def test_another_host_published_first(host: Host, s3: FakeS3) -> None:
    """S3 refuses the upload, because there is an image by now: this host has the image all the same."""
    other = b"the other host's build"
    s3.faults.append(Fault("CompleteMultipartUpload", times=1, then=lambda: s3.put_image(IMAGE_ID, other)))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert host.output.read_bytes() == IMAGE
    assert s3.objects[IMAGE_KEY].body == other
    assert "another host published it first" in _last_line(result.output)
    assert "ERROR" not in result.output
    assert not s3.uploads
    assert not s3.keys("locks/")


@pytest.mark.parametrize("operation", ["CreateMultipartUpload", "UploadPart", "CompleteMultipartUpload"])
@pytest.mark.parametrize(
    "fault",
    [{"status": 403, "code": "AccessDenied"}, {"status": 500}, {"drop": True}],
    ids=["403", "500", "no-answer"],
)
def test_an_upload_that_fails(host: Host, s3: FakeS3, operation: str, fault: Dict[str, Any]) -> None:
    """The upload fails: an error in the log, the upload is aborted, the lock released, and the host has its image."""
    s3.faults.append(Fault(operation, **fault))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert host.output.read_bytes() == IMAGE
    assert not s3.keys("")
    assert not s3.uploads
    assert f"Couldn't upload {host.output} to s3://{s3.bucket}/{IMAGE_KEY}: " in result.output
    assert "ERROR" in result.output
    assert "not uploaded, because the upload failed" in _last_line(result.output)
    assert SENTINEL not in result.output


def test_an_upload_whose_abort_fails_too(host: Host, s3: FakeS3) -> None:
    """The abort of a failed upload fails: what failed first is the error, and the abort is a warning."""
    s3.faults.append(Fault("UploadPart", status=403, code="AccessDenied", after=1))
    s3.faults.append(Fault("AbortMultipartUpload", status=400, code="InvalidRequest"))
    result = host.run()
    assert result.exit_code == 0, result.output
    [error] = [line for line in result.output.splitlines() if "ERROR" in line]
    assert "AWS answered UploadPart with HTTP 403 AccessDenied." in error
    [warning] = [line for line in result.output.splitlines() if "WARNING" in line]
    assert "Couldn't abort the unfinished upload" in warning
    assert "AWS answered AbortMultipartUpload with HTTP 400 InvalidRequest." in warning


def test_an_abort_comes_after_the_last_part(host: Host, s3: FakeS3) -> None:
    """One part fails while S3 is still at the others: the abort waits for them, because S3 would keep them."""
    s3.faults.append(Fault("UploadPart", status=403, code="AccessDenied", times=1))
    s3.faults.append(Fault("UploadPart", then=lambda: time.sleep(0.5)))
    host.run()
    failed, *others = sorted(s3.requests_for("images/", "UploadPart"), key=lambda part: part.done)
    [abort] = s3.requests_for("images/", "AbortMultipartUpload")
    # The test is one only if there was something to wait for.
    assert others and others[0].done - failed.done > 0.2
    assert abort.at > others[-1].done


def test_the_parts_of_an_upload_overlap(pool: Pool, s3: FakeS3) -> None:
    """S3 answers none of :data:`TOGETHER` parts before it has them all."""
    host = pool.host(image="0123456789abcdef" * (TOGETHER * PART_SIZE // 16000 + 1))
    together = threading.Barrier(TOGETHER, timeout=10)
    s3.faults.append(Fault("UploadPart", times=TOGETHER, then=together.wait))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert not together.broken
    assert s3.objects[IMAGE_KEY].body == host.output.read_bytes()


def test_no_thread_but_the_first_makes_a_client(s3: FakeS3, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A boto3 session isn't for several threads: the clients are there before the parts go in threads of their own."""
    for name, value in s3.environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(SlotImageBucket, "PART_SIZE", PART_SIZE)
    made: List[threading.Thread] = []
    make = Session.client

    def _client(session: Session, *args: Any, **kwargs: Any) -> BaseClient:
        """
        Note the thread, and take as long as makes a race of it if there are several.

        :param session: The session.
        :type session: Session
        :param args: What the client is made with.
        :type args: Any
        :param kwargs: The same, by name.
        :type kwargs: Any
        :return: The client.
        :rtype: BaseClient
        """
        made.append(threading.current_thread())
        time.sleep(0.1)
        return make(session, *args, **kwargs)

    monkeypatch.setattr(Session, "client", _client)
    path = tmp_path / "slot.qcow2"
    path.write_bytes(IMAGE)
    assert SlotImageBucket(s3.bucket, "us-west-1", StopSignals()).upload(IMAGE_ID, str(path)) is True
    assert s3.operations("images/").count("UploadPart") == 4
    # One for the parts, and one for the other requests.
    assert made == [threading.current_thread()] * 2


@pytest.mark.parametrize("most", [1000, PART_SIZE - 1])
def test_reads_that_are_short(host: Host, s3: FakeS3, most: int) -> None:
    """A read may give fewer bytes than there are: a part has all of its own all the same."""
    read = os.pread
    with mock.patch(
        "infrahouse_toolkit.github_runner.slot_image.bucket.os.pread",
        side_effect=lambda descriptor, size, offset: read(descriptor, min(size, most), offset),
    ):
        result = host.run()
    assert result.exit_code == 0, result.output
    assert s3.objects[IMAGE_KEY].body == IMAGE


@pytest.mark.parametrize("left", [len(IMAGE) - 1, 3 * PART_SIZE, PART_SIZE + 1, 0])
def test_an_image_that_gets_shorter(host: Host, s3: FakeS3, left: int) -> None:
    """The file ends early once its SHA-256 is taken: nobody gets such an image. It is a failed upload, and exit 0."""
    s3.faults.append(Fault("CreateMultipartUpload", times=1, then=lambda: os.truncate(host.output, left)))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert not s3.keys("")
    assert not s3.uploads
    [error] = [line for line in result.output.splitlines() if "ERROR" in line]
    assert "the file is shorter than it was when its SHA-256 was taken." in error


def test_an_image_that_gets_longer(pool: Pool, s3: FakeS3) -> None:
    """Bytes that come after the SHA-256 was taken aren't uploaded: the next host gets what was built."""
    host = pool.host()

    def _append() -> None:
        """Write to the image that is being uploaded."""
        with open(host.output, "ab") as image:
            image.write(b"more")

    s3.faults.append(Fault("CreateMultipartUpload", times=1, then=_append))
    assert host.run().exit_code == 0
    assert s3.objects[IMAGE_KEY].body == IMAGE
    assert pool.host().run().exit_code == 0


@pytest.mark.parametrize(
    "operation, without, left",
    [("CreateMultipartUpload", "UploadId", 1), ("UploadPart", "ETag", 0)],
)
def test_an_upload_whose_answer_is_not_whole(host: Host, s3: FakeS3, operation: str, without: str, left: int) -> None:
    """S3 doesn't say an upload's ID, or a part's ETag: a failed upload, which is aborted if it has an ID."""
    s3.faults.append(Fault(operation, without=without))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert host.output.read_bytes() == IMAGE
    assert not s3.keys("")
    assert len(s3.uploads) == left
    [error] = [line for line in result.output.splitlines() if "ERROR" in line]
    assert f": S3's answer to {operation} has no {without}." in error


@pytest.mark.parametrize(
    "status, told",
    [
        (None, "AWS answered {} with HTTP "),
        (202, "S3's answer to {} can't be read (ResponseParserError)."),
        (403, "AWS answered {} with HTTP 403."),
    ],
    ids=["200", "202", "403"],
)
@pytest.mark.parametrize("operation", ["CreateMultipartUpload", "CompleteMultipartUpload"])
def test_an_upload_whose_answer_is_garbled(
    host: Host, s3: FakeS3, operation: str, status: Optional[int], told: str
) -> None:
    """S3 answers in a body that isn't XML: a failed upload, in one line, without what the body says."""
    s3.faults.append(Fault(operation, status=status, garbled=True))
    result = host.run()
    assert f": {told.format(operation)}" in _assert_upload_failed(host, s3, result)


@pytest.mark.parametrize("error", [KeyError, ResponseParserError, RuntimeError, TypeError, ValueError])
@pytest.mark.parametrize("operation", ["CreateMultipartUpload", "UploadPart", "CompleteMultipartUpload"])
def test_an_upload_whose_answer_can_not_be_read(host: Host, s3: FakeS3, operation: str, error: type) -> None:
    """Whatever botocore can't make sense of in an answer, the host has its image: a failed upload, and exit 0."""
    with _unreadable(operation, error):
        result = host.run()
    line = _assert_upload_failed(host, s3, result)
    assert error.__name__ in line
    assert s3.operations().count("AbortMultipartUpload") == (0 if operation == "CreateMultipartUpload" else 1)


def test_an_abort_whose_answer_can_not_be_read(host: Host, s3: FakeS3) -> None:
    """The upload's own error is told as the error, and the abort's as a warning."""
    s3.faults.append(Fault("UploadPart", status=403, code="AccessDenied"))
    with _unreadable("AbortMultipartUpload", ValueError):
        result = host.run()
    assert "AWS answered UploadPart with HTTP 403 AccessDenied." in _assert_upload_failed(host, s3, result)
    [warning] = [line for line in result.output.splitlines() if "WARNING" in line]
    assert warning.endswith(f"{IMAGE_KEY}: S3's answer to AbortMultipartUpload can't be read (ValueError).")


@pytest.mark.parametrize("operation", ["CreateMultipartUpload", "UploadPart", "CompleteMultipartUpload"])
def test_an_upload_that_fails_once(host: Host, s3: FakeS3, operation: str) -> None:
    """A request that S3 fails once is sent again."""
    s3.faults.append(Fault(operation, status=503, code="SlowDown", times=1))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert s3.objects[IMAGE_KEY].body == IMAGE


def test_a_part_that_stands_still(s3: FakeS3, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The time to wait for a connection isn't the limit of a part that stands still: it goes on, and is sent once."""
    for name, value in s3.environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(SlotImageBucket, "CONNECT_SECONDS", 0.2)
    # More than the buffers between the two ends hold, so the client can't write on while nobody reads.
    image = os.urandom(SlotImageBucket.PART_SIZE)
    path = tmp_path / "slot.qcow2"
    path.write_bytes(image)
    s3.faults.append(Fault("UploadPart", stall=1.5, times=1))
    assert SlotImageBucket(s3.bucket, "us-west-1", StopSignals()).upload(IMAGE_ID, str(path)) is True
    assert s3.operations("images/").count("UploadPart") == 1
    assert s3.objects[IMAGE_KEY].body == image


def test_a_409_at_the_end_of_an_upload(host: Host, s3: FakeS3) -> None:
    """Another request for the image was in flight: the upload is aborted and begun again."""
    s3.faults.append(Fault("CompleteMultipartUpload", status=409, code="ConditionalRequestConflict", times=1))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert s3.objects[IMAGE_KEY].body == IMAGE
    assert s3.operations("images/").count("CreateMultipartUpload") == 2
    assert not s3.uploads
    assert "ERROR" not in result.output


def test_a_409_at_the_end_of_every_upload(host: Host, s3: FakeS3) -> None:
    """The upload is given up after a few times, and is a failed one."""
    s3.faults.append(Fault("CompleteMultipartUpload", status=409, code="ConditionalRequestConflict"))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert host.output.read_bytes() == IMAGE
    assert s3.operations("images/").count("CreateMultipartUpload") == 3
    assert not s3.uploads
    assert "HTTP 409 ConditionalRequestConflict" in result.output


def test_a_built_image_that_can_not_be_read(host: Host, s3: FakeS3) -> None:
    """The disk fails during the upload: a failed upload, no failed run."""
    with mock.patch(
        "infrahouse_toolkit.github_runner.slot_image.bucket.os.pread", side_effect=OSError(errno.EIO, "I/O error")
    ):
        result = host.run()
    assert result.exit_code == 0, result.output
    assert "I/O error." in result.output
    assert not s3.uploads
    assert LOCK_KEY not in s3.objects
