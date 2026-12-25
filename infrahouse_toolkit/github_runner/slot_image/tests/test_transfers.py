"""
Tests for ``ih-github runner-slot-image`` (SEC-94): downloads and uploads that go wrong.
"""

import errno
import hashlib
import os
from pathlib import Path
from typing import Any, Dict
from unittest import mock

import pytest

from infrahouse_toolkit.github_runner.slot_image.bucket import SlotImageBucket
from infrahouse_toolkit.github_runner.slot_image.stop import StopSignals
from infrahouse_toolkit.github_runner.slot_image.tests.conftest import (
    IMAGE,
    IMAGE_ID,
    IMAGE_KEY,
    LOCK_KEY,
    OLD_IMAGE,
    Host,
)
from infrahouse_toolkit.github_runner.slot_image.tests.fake_s3 import SENTINEL, Fault


def _last_line(output: str) -> str:
    """The last line of the command's log."""
    return output.splitlines()[-1]


# --- Downloads ---


def test_a_download_with_another_sha256(host: Host, s3):
    """What came isn't what was uploaded: it never gets the output's name, and is removed."""
    s3.put(IMAGE_KEY, IMAGE, sha256=hashlib.sha256(OLD_IMAGE).hexdigest())
    host.output.write_bytes(OLD_IMAGE)
    result = host.run()
    assert result.exit_code == 1
    assert "isn't the image: its SHA-256 is" in _last_line(result.output)
    assert host.output.read_bytes() == OLD_IMAGE
    assert host.files == ["slot.qcow2"]
    assert not host.builds
    assert not s3.operations("locks/")


@pytest.mark.parametrize(
    "metadata",
    [{}, {"sha256": ""}, {"sha256": SENTINEL}, {"sha256": hashlib.sha256(IMAGE).hexdigest() + "0"}],
    ids=["none", "empty", "text", "long"],
)
def test_an_image_without_a_sha256(host: Host, s3, metadata: Dict[str, str]):
    """There is nothing to compare a download with: nothing is downloaded."""
    s3.put(IMAGE_KEY, IMAGE, **metadata)
    result = host.run()
    assert result.exit_code == 1
    assert f"s3://{s3.bucket}/{IMAGE_KEY} has no SHA-256 in its metadata" in _last_line(result.output)
    assert SENTINEL not in result.output
    assert not host.files
    assert "GetObject" not in s3.operations()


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
def test_a_download_that_fails(host: Host, s3, fault: Dict[str, Any]):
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
def test_a_download_that_fails_once(host: Host, s3, fault: Dict[str, Any]):
    """A part that breaks off is asked for again."""
    s3.put_image(IMAGE_ID, IMAGE)
    s3.faults.append(Fault("GetObject", times=1, **fault))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert host.output.read_bytes() == IMAGE


def test_a_download_to_a_directory_that_is_not_there(host: Host, s3):
    """The error names the output and says what is wrong with it."""
    s3.put_image(IMAGE_ID, IMAGE)
    output = host.directory / "missing" / "slot.qcow2"
    result = host.run(output=output)
    assert result.exit_code == 1
    assert _last_line(result.output).endswith(f"to {output}: No such file or directory.")


def test_a_download_to_a_full_disk(host: Host, s3):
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


def test_the_download_has_a_file_of_its_own(host: Host, s3):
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


def test_another_host_published_first(host: Host, s3):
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
def test_an_upload_that_fails(host: Host, s3, operation: str, fault: Dict[str, Any]):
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


def test_an_upload_whose_abort_fails_too(host: Host, s3):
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


def test_an_abort_comes_after_the_last_part(host: Host, s3):
    """No part is under way any more when a failed upload is aborted: S3 would keep it."""
    s3.faults.append(Fault("UploadPart", status=403, code="AccessDenied", times=1))
    host.run()
    operations = s3.operations("images/")
    assert "UploadPart" not in operations[operations.index("AbortMultipartUpload") :]


@pytest.mark.parametrize("operation", ["CreateMultipartUpload", "UploadPart", "CompleteMultipartUpload"])
def test_an_upload_that_fails_once(host: Host, s3, operation: str):
    """A request that S3 fails once is sent again."""
    s3.faults.append(Fault(operation, status=503, code="SlowDown", times=1))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert s3.objects[IMAGE_KEY].body == IMAGE


def test_a_part_that_stands_still(s3, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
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


def test_a_409_at_the_end_of_an_upload(host: Host, s3):
    """Another request for the image was in flight: the upload is aborted and begun again."""
    s3.faults.append(Fault("CompleteMultipartUpload", status=409, code="ConditionalRequestConflict", times=1))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert s3.objects[IMAGE_KEY].body == IMAGE
    assert s3.operations("images/").count("CreateMultipartUpload") == 2
    assert not s3.uploads
    assert "ERROR" not in result.output


def test_a_409_at_the_end_of_every_upload(host: Host, s3):
    """The upload is given up after a few times, and is a failed one."""
    s3.faults.append(Fault("CompleteMultipartUpload", status=409, code="ConditionalRequestConflict"))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert host.output.read_bytes() == IMAGE
    assert s3.operations("images/").count("CreateMultipartUpload") == 3
    assert not s3.uploads
    assert "HTTP 409 ConditionalRequestConflict" in result.output


def test_a_built_image_that_can_not_be_read(host: Host, s3):
    """The disk fails during the upload: a failed upload, no failed run."""
    with mock.patch(
        "infrahouse_toolkit.github_runner.slot_image.bucket.os.pread", side_effect=OSError(errno.EIO, "I/O error")
    ):
        result = host.run()
    assert result.exit_code == 0, result.output
    assert "I/O error." in result.output
    assert not s3.uploads
    assert LOCK_KEY not in s3.objects
