"""
Tests for ``ih-github runner-slot-image`` (SEC-94): the look for the image, the lock, and S3's errors to both.
"""

import json
from typing import Any, Dict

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
    Pool,
    finish,
    wait_until,
)
from infrahouse_toolkit.github_runner.slot_image.tests.fake_s3 import (
    SENTINEL,
    FakeS3,
    Fault,
)

#: S3's answers to a request that it refuses, and its own failures.
REFUSED = {"status": 403, "code": "AccessDenied"}
FAILED = {"status": 500, "code": "InternalError"}
UNANSWERED = {"drop": True}


def _assert_failed(host: Host, output: str, exit_code: int) -> str:
    """
    Check that the run failed, built nothing, and left the output alone.

    :param host: The host, whose output was :data:`OLD_IMAGE`.
    :type host: Host
    :param output: The command's log.
    :type output: str
    :param exit_code: Its exit code.
    :type exit_code: int
    :return: The log's last line.
    :rtype: str
    """
    assert exit_code == 1, output
    assert not host.builds
    assert host.output.read_bytes() == OLD_IMAGE
    assert host.files == ["slot.qcow2"]
    assert SENTINEL not in output
    return output.splitlines()[-1]


# --- Errors that end the run ---


@pytest.mark.parametrize("fault", [REFUSED, FAILED, UNANSWERED], ids=["403", "500", "no-answer"])
@pytest.mark.parametrize("after", [0, 1], ids=["first-look", "under-the-lock"])
def test_a_look_that_fails(host: Host, s3: FakeS3, fault: Dict[str, Any], after: int) -> None:
    """S3 doesn't say whether the image is there: exit 1 and no build, with and without the lock."""
    host.output.write_bytes(OLD_IMAGE)
    s3.faults.append(Fault("HeadObject", prefix="images/", after=after, **fault))
    result = host.run()
    line = _assert_failed(host, result.output, result.exit_code)
    assert f"Couldn't look for s3://{s3.bucket}/{IMAGE_KEY}: " in line
    assert ("The role needs s3:ListBucket on the bucket" in line) == (fault is REFUSED)
    assert not s3.keys("locks/")


@pytest.mark.parametrize("fault", [REFUSED, FAILED, UNANSWERED], ids=["403", "500", "no-answer"])
def test_a_lock_that_can_not_be_asked_for(host: Host, s3: FakeS3, fault: Dict[str, Any]) -> None:
    """The request for the lock ends in an error: exit 1 and no build."""
    host.output.write_bytes(OLD_IMAGE)
    s3.faults.append(Fault("PutObject", prefix="locks/", **fault))
    result = host.run()
    line = _assert_failed(host, result.output, result.exit_code)
    assert f"Couldn't ask for the lock s3://{s3.bucket}/{LOCK_KEY}: " in line
    assert ("The role needs s3:GetObject, s3:PutObject and s3:DeleteObject on locks/*" in line) == (fault is REFUSED)


def test_no_such_bucket(host: Host, s3: FakeS3) -> None:
    """The bucket isn't there. A look can't tell that from a missing image, and the lock does."""
    host.output.write_bytes(OLD_IMAGE)
    result = host.run(bucket="another-bucket")
    line = _assert_failed(host, result.output, result.exit_code)
    assert "s3://another-bucket/" in line
    assert "HTTP 404 NoSuchBucket" in line
    assert not s3.keys("")


def test_no_connection(host: Host, s3: FakeS3, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing answers at S3's address."""
    host.output.write_bytes(OLD_IMAGE)
    closed = {**s3.environment, "AWS_ENDPOINT_URL_S3": "http://127.0.0.1:1"}
    monkeypatch.setattr(type(s3), "environment", closed)
    result = host.run()
    assert "EndpointConnectionError" in _assert_failed(host, result.output, result.exit_code)


def test_no_credentials(host: Host, s3: FakeS3, monkeypatch: pytest.MonkeyPatch) -> None:
    """The default chain has no credentials."""
    host.output.write_bytes(OLD_IMAGE)
    without = {**s3.environment, "HOME": str(host.directory)}
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        del without[name]
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setattr(type(s3), "environment", without)
    result = host.run()
    assert "NoCredentialsError" in _assert_failed(host, result.output, result.exit_code)
    assert not s3.requests


# --- Errors that don't ---


@pytest.mark.parametrize("fault", [FAILED, UNANSWERED], ids=["500", "no-answer"])
def test_a_lock_that_is_asked_for_again(host: Host, s3: FakeS3, fault: Dict[str, Any]) -> None:
    """S3 fails to answer the request for the lock fewer times than the host tries: it goes on."""
    s3.faults.append(Fault("PutObject", prefix="locks/", times=RunnerSlotImage.TRIES - 1, **fault))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert host.output.read_bytes() == IMAGE
    assert "Trying again." in result.output


def test_failures_are_counted_in_a_row(host: Host, s3: FakeS3) -> None:
    """A try that S3 answered ends the count: a host that waits for long meets more failures than it may in a row."""
    s3.put(LOCK_KEY, b"another host's")
    for after in (0, 2, 4):
        s3.faults.append(Fault("PutObject", prefix="locks/", status=500, times=1, after=after))
    result = host.run(timeout=1)
    assert result.exit_code == 1
    assert result.output.count("Trying again.") == 3
    assert "No other host published" in result.output


def test_a_409_to_the_request_for_the_lock(host: Host, s3: FakeS3) -> None:
    """Another request for the lock was in flight, as often as it may be: the host tries again, and builds."""
    s3.faults.append(
        Fault(
            "PutObject", prefix="locks/", status=409, code="ConditionalRequestConflict", times=RunnerSlotImage.TRIES + 2
        )
    )
    result = host.run()
    assert result.exit_code == 0, result.output
    assert host.output.read_bytes() == IMAGE
    assert s3.objects[IMAGE_KEY].body == IMAGE
    assert "ERROR" not in result.output and "WARNING" not in result.output


@pytest.mark.parametrize("fault", [REFUSED, FAILED, UNANSWERED], ids=["403", "500", "no-answer"])
def test_a_lock_that_can_not_be_released(host: Host, s3: FakeS3, fault: Dict[str, Any]) -> None:
    """The release fails: a warning, and exit 0."""
    s3.faults.append(Fault("DeleteObject", prefix="locks/", **fault))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert host.output.read_bytes() == IMAGE
    assert s3.objects[IMAGE_KEY].body == IMAGE
    assert f"Couldn't release the lock s3://{s3.bucket}/{LOCK_KEY}: " in result.output
    assert "WARNING" in result.output and "ERROR" not in result.output
    assert SENTINEL not in result.output


def test_a_lost_lock(pool: Pool, s3: FakeS3) -> None:
    """
    A builder loses its lock to another host, which builds and publishes too: S3 refuses the first one's upload. Each
    has its image, and the loss is a warning.
    """
    loser, taker = pool.gated_host(), pool.host()
    process = loser.start()
    wait_until(lambda: loser.builds, "the first build")
    # By S3's clock the lock wasn't written for a lease.
    s3.pass_time(62)
    assert taker.run().exit_code == 0
    loser.gate.touch()
    output = finish(process)
    assert process.returncode == 0, output
    assert loser.output.read_bytes() == IMAGE
    assert len(taker.builds) == 1
    assert "WARNING" in output
    assert f"The lock s3://{s3.bucket}/{LOCK_KEY} was lost" in output
    assert "another host published it first" in output.splitlines()[-1]


def test_a_lock_that_was_lost_and_no_other_image(pool: Pool, s3: FakeS3) -> None:
    """The lock is gone at the end of the build: the host uploads its image all the same, and exits 0."""
    host = pool.gated_host()
    process = host.start()
    wait_until(lambda: host.builds, "the build")
    del s3.objects[LOCK_KEY]
    host.gate.touch()
    output = finish(process)
    assert process.returncode == 0, output
    assert s3.objects[IMAGE_KEY].body == IMAGE
    assert f"The lock s3://{s3.bucket}/{LOCK_KEY} was lost" in output
    assert "built here and uploaded" in output.splitlines()[-1]


@pytest.mark.parametrize("answer", [{"without": "ETag"}, {"without": "Date"}, {"malformed": "Date"}])
def test_a_release_that_s3_does_not_answer_wholly(host: Host, s3: FakeS3, answer: Dict[str, str]) -> None:
    """The look at the lock, which its release begins with, lacks what every such answer has: a warning, and exit 0."""
    s3.faults.append(Fault("GetObject", prefix="locks/", **answer))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert host.output.read_bytes() == IMAGE
    assert s3.objects[IMAGE_KEY].body == IMAGE
    [warning] = [line for line in result.output.splitlines() if "WARNING" in line]
    assert f"Couldn't release the lock s3://{s3.bucket}/{LOCK_KEY}: an answer of S3's can't be read (" in warning
    assert "ERROR" not in result.output
    assert SENTINEL not in result.output


def test_a_look_whose_answer_is_not_whole(host: Host, s3: FakeS3) -> None:
    """S3 doesn't say the image's size: the look is tried again, and ends the run if that never gets better."""
    s3.put_image(IMAGE_ID, IMAGE)
    host.output.write_bytes(OLD_IMAGE)
    s3.faults.append(Fault("HeadObject", without="Content-Length"))
    result = host.run()
    line = _assert_failed(host, result.output, result.exit_code)
    assert f"Couldn't look for s3://{s3.bucket}/{IMAGE_KEY}: S3's answer to HeadObject has no ContentLength." in line
    assert result.output.count("Trying again.") == RunnerSlotImage.TRIES - 1
    assert not s3.operations("locks/")


@pytest.mark.parametrize("header", ["Content-Length", "Last-Modified"])
def test_a_look_whose_answer_can_not_be_read(host: Host, s3: FakeS3, header: str) -> None:
    """A header of S3's isn't what it should be: the same, in one line, without what the header says."""
    s3.put_image(IMAGE_ID, IMAGE)
    host.output.write_bytes(OLD_IMAGE)
    s3.faults.append(Fault("HeadObject", malformed=header))
    result = host.run()
    line = _assert_failed(host, result.output, result.exit_code)
    assert line.endswith(
        f"Couldn't look for s3://{s3.bucket}/{IMAGE_KEY}: S3's answer to HeadObject can't be read (ValueError)."
    )
    assert "Traceback" not in result.output
    assert result.output.count("Trying again.") == RunnerSlotImage.TRIES - 1


def test_a_look_whose_answer_can_not_be_read_once(host: Host, s3: FakeS3) -> None:
    """The next look gets an answer, and the host downloads the image."""
    s3.put_image(IMAGE_ID, IMAGE)
    s3.faults.append(Fault("HeadObject", malformed="Last-Modified", times=1))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert host.output.read_bytes() == IMAGE
    assert SENTINEL not in result.output


def test_a_time_that_botocore_can_not_convert(host: Host, s3: FakeS3) -> None:
    """For such a time botocore raises a RuntimeError, as it does for credentials, and quotes S3's answer in it."""
    s3.put_image(IMAGE_ID, IMAGE)
    host.output.write_bytes(OLD_IMAGE)
    time_of_day = "9" * 30
    s3.faults.append(Fault("HeadObject", malformed="Last-Modified", value=time_of_day))
    result = host.run()
    line = _assert_failed(host, result.output, result.exit_code)
    assert line.endswith(f"Couldn't look for s3://{s3.bucket}/{IMAGE_KEY}: RuntimeError.")
    assert time_of_day not in result.output


@pytest.mark.parametrize("operation", ["PutObject", "GetObject"])
def test_a_lock_whose_answer_is_garbled(host: Host, s3: FakeS3, operation: str) -> None:
    """S3 refuses a request for the lock in a body that isn't XML: no answer, and never a build."""
    s3.put(LOCK_KEY, b"another host's")
    host.output.write_bytes(OLD_IMAGE)
    s3.faults.append(Fault(operation, prefix="locks/", status=403, garbled=True))
    result = host.run()
    line = _assert_failed(host, result.output, result.exit_code)
    assert f"Couldn't ask for the lock s3://{s3.bucket}/{LOCK_KEY}: " in line
    assert "Traceback" not in result.output


def test_a_lock_whose_answer_is_not_whole(host: Host, s3: FakeS3) -> None:
    """S3 takes the lock and doesn't say its ETag: nobody has it then, and the host builds once its lease is over."""
    s3.faults.append(Fault("PutObject", prefix="locks/", times=1, without="ETag"))
    host.when(lambda: len(s3.requests_for("locks/", "PutObject")) > 3, lambda: s3.pass_time(62))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert (
        f"Couldn't ask for the lock s3://{s3.bucket}/{LOCK_KEY}: an answer of S3's can't be read (KeyError). Trying"
        in (result.output)
    )
    assert len(host.builds) == 1
    assert s3.objects[IMAGE_KEY].body == IMAGE
    assert not s3.keys("locks/")


def test_a_409_to_a_look(host: Host, s3: FakeS3) -> None:
    """Another request for the image was in flight when the host looked for it: it looks again, and downloads it."""
    s3.put_image(IMAGE_ID, IMAGE)
    conflicts = RunnerSlotImage.TRIES + 2
    s3.faults.append(Fault("HeadObject", status=409, code="ConditionalRequestConflict", times=conflicts))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert host.output.read_bytes() == IMAGE
    assert not host.builds
    assert not s3.operations("locks/")
    assert result.output.count("HTTP 409") == conflicts
    assert "ERROR" not in result.output and "WARNING" not in result.output


def test_a_409_to_the_look_under_the_lock(host: Host, s3: FakeS3) -> None:
    """The same with the lock: it is released, and the host looks again before it asks for it again."""
    s3.faults.append(Fault("HeadObject", after=1, status=409, code="ConditionalRequestConflict", times=1))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert len(host.builds) == 1
    assert s3.objects[IMAGE_KEY].body == IMAGE
    assert s3.operations("locks/").count("DeleteObject") == 2


# --- Text that isn't trusted ---


def test_no_text_of_an_answer_is_shown(host: Host, s3: FakeS3) -> None:
    """An error code that isn't one word is left out, and so is the rest of S3's answer."""
    s3.faults.append(Fault("PutObject", prefix="locks/", status=400, code=f"No\n{SENTINEL}"))
    result = host.run()
    assert result.exit_code == 1
    assert SENTINEL not in result.output
    assert result.output.splitlines()[-1].endswith("AWS answered PutObject with HTTP 400.")


@pytest.mark.parametrize(
    "content",
    [
        f"\n{SENTINEL}\nERROR: all is lost",
        json.dumps({"host": f"\n{SENTINEL}", "holder": f"\x1b[2J{SENTINEL}", "pid": -1, "lease": 1e99}),
    ],
    ids=["text", "json"],
)
def test_the_content_of_a_lock_is_not_shown(host: Host, s3: FakeS3, content: str) -> None:
    """Whoever may write the lock chose what is in it: this command's own lines have none of it."""
    s3.put(LOCK_KEY, content.encode())
    result = host.run(timeout=0.2)
    assert result.exit_code == 1
    assert SENTINEL not in result.output
    assert "No other host published" in result.output.splitlines()[-1]
