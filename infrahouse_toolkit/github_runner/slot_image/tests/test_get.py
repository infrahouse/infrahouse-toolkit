"""
Tests for ``ih-github runner-slot-image`` (SEC-94): how a host gets its image, by downloading or building it.
"""

import hashlib
import os
import re
import shutil
import signal
import stat
from pathlib import Path
from typing import Any, Callable, Dict

import pytest

from infrahouse_toolkit.github_runner.slot_image.tests.conftest import (
    FAKE_RUNNERD,
    IMAGE,
    IMAGE_ID,
    IMAGE_KEY,
    LOCK_KEY,
    OLD_IMAGE,
    Host,
    Pool,
    alive,
    finish,
    wait_until,
)
from infrahouse_toolkit.github_runner.slot_image.tests.fake_s3 import FakeS3, Fault


def test_downloads_an_image_that_is_there(host: Host, s3: FakeS3) -> None:
    """The image is in the bucket: the host downloads it, builds nothing, and no request is about a lock."""
    s3.put_image(IMAGE_ID, IMAGE)
    result = host.run()
    assert result.exit_code == 0, result.output
    assert host.output.read_bytes() == IMAGE
    assert host.files == ["slot.qcow2"]
    assert not host.builds
    assert not s3.operations("locks/")
    assert not s3.uploads


def test_builds_and_uploads_a_missing_image(host: Host, s3: FakeS3) -> None:
    """The image is missing: the host builds it under the lock, uploads it in parts, and releases the lock."""
    result = host.run()
    assert result.exit_code == 0, result.output
    assert host.output.read_bytes() == IMAGE
    assert host.files == ["slot.qcow2"]
    assert len(host.builds) == 1
    stored = s3.objects[IMAGE_KEY]
    assert stored.body == IMAGE
    assert stored.metadata == {"sha256": hashlib.sha256(IMAGE).hexdigest()}
    assert s3.operations("images/").count("UploadPart") == 4
    assert not s3.keys("locks/")
    assert not s3.uploads
    # The condition is on the end of the upload, as the bucket's policy asks, and the policy denied nothing.
    ends = [request for request in s3.requests if request.operation == "CompleteMultipartUpload"]
    assert [request.headers["If-None-Match"] for request in ends] == ["*"]
    assert not s3.denied


def test_the_second_run_downloads(pool: Pool, s3: FakeS3) -> None:
    """What one host uploaded is what the next one downloads."""
    assert pool.host().run().exit_code == 0
    second = pool.host()
    result = second.run()
    assert result.exit_code == 0, result.output
    assert second.output.read_bytes() == IMAGE
    assert not second.builds
    assert len(s3.keys("images/")) == 1


def test_an_empty_image_is_uploaded(pool: Pool, s3: FakeS3) -> None:
    """An upload has one part at least, and S3 refuses to end one that has none."""
    host = pool.host(image="")
    result = host.run()
    assert result.exit_code == 0, result.output
    assert s3.objects[IMAGE_KEY].body == b""
    assert s3.operations("images/").count("UploadPart") == 1


def test_looks_again_once_it_has_the_lock(host: Host, s3: FakeS3) -> None:
    """Another host published the image between the look and the lock: this one downloads it and builds nothing."""
    s3.faults.append(Fault("PutObject", prefix="locks/", times=1, then=lambda: s3.put_image(IMAGE_ID, IMAGE)))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert host.output.read_bytes() == IMAGE
    assert not host.builds
    assert not s3.keys("locks/")


def test_no_lock_is_held_during_a_download(host: Host, s3: FakeS3) -> None:
    """The host that found the image under the lock has released the lock when its download begins."""
    s3.faults.append(Fault("PutObject", prefix="locks/", times=1, then=lambda: s3.put_image(IMAGE_ID, IMAGE)))
    locks = []
    s3.faults.append(Fault("GetObject", prefix="images/", times=1, then=lambda: locks.append(s3.keys("locks/"))))
    result = host.run()
    assert result.exit_code == 0, result.output
    assert locks == [[]]


def test_two_hosts_at_once(pool: Pool, s3: FakeS3) -> None:
    """Of two hosts that start together, one builds and the other downloads soon after the upload's end."""
    hosts = [pool.gated_host(), pool.gated_host()]
    processes = [host.start() for host in hosts]
    wait_until(lambda: any(host.builds for host in hosts), "a build")
    waiter = next(host for host in hosts if not host.builds)
    # The other one asks for the lock and doesn't get it, more than once.
    wait_until(lambda: s3.operations("locks/").count("PutObject") > 5, "a wait")
    assert not waiter.builds
    for host in hosts:
        host.gate.touch()
    outputs = [finish(process) for process in processes]
    assert [process.returncode for process in processes] == [0, 0], outputs
    assert [host.output.read_bytes() for host in hosts] == [IMAGE, IMAGE]
    assert sorted(len(host.builds) for host in hosts) == [0, 1]
    assert s3.operations("images/").count("CompleteMultipartUpload") == 1
    published = next(request.at for request in s3.requests if request.operation == "CompleteMultipartUpload")
    downloaded = next(
        request.at for request in s3.requests if request.operation == "GetObject" and "images/" in request.key
    )
    assert downloaded - published < 2
    waited = outputs[hosts.index(waiter)]
    assert "waiting for another host's image, 1200 seconds at most" in waited
    assert "waited in" in waited


def test_hosts_download_at_the_same_time(pool: Pool, s3: FakeS3) -> None:
    """A host's download doesn't wait for another host's that hangs."""
    s3.put_image(IMAGE_ID, IMAGE)
    slow, quick = pool.host(), pool.host()
    s3.faults.append(Fault("GetObject", times=1, then=lambda: wait_until(quick.output.exists)))
    process = slow.start()
    wait_until(lambda: s3.operations().count("GetObject") > 0, "the first download")
    assert quick.run().exit_code == 0
    assert not slow.output.exists()
    finish(process)
    assert process.returncode == 0
    assert slow.output.read_bytes() == IMAGE


def test_a_builder_that_died_is_replaced(pool: Pool, s3: FakeS3) -> None:
    """The host that builds is killed: its lock stays until its lease is over, and then the one that waits builds."""
    dead, heir = pool.gated_host(), pool.host()
    process = dead.start()
    wait_until(lambda: dead.builds, "the first build")
    process.send_signal(signal.SIGKILL)
    process.wait()
    assert s3.keys("locks/") == [LOCK_KEY]
    second = heir.start()
    wait_until(lambda: s3.operations("locks/").count("PutObject") > 5, "a wait")
    assert not heir.builds
    s3.pass_time(62)
    output = finish(second)
    assert second.returncode == 0, output
    assert heir.output.read_bytes() == IMAGE
    assert len(heir.builds) == 1
    assert s3.objects[IMAGE_KEY].body == IMAGE
    assert not s3.keys("locks/")


def test_what_a_killed_download_leaves(host: Host, s3: FakeS3) -> None:
    """Its own file stays, and the next run gets the image and leaves that file alone: another run may write it."""
    s3.put_image(IMAGE_ID, IMAGE)
    s3.faults.append(Fault("GetObject", times=1, then=lambda: wait_until(host.gate.exists)))
    process = host.start()
    wait_until(lambda: "GetObject" in s3.operations(), "the download")
    process.kill()
    process.wait()
    host.gate.touch()
    [left] = host.files
    assert re.fullmatch(r"slot\.qcow2\.[0-9a-f]{8}\.download", left)
    assert host.run().exit_code == 0
    assert host.output.read_bytes() == IMAGE
    assert host.files == ["slot.qcow2", left]


def test_what_a_killed_builder_leaves(pool: Pool, s3: FakeS3) -> None:
    """Its lock, and runnerd, which goes on: its image gets the output's name in the end, and nobody uploads it."""
    host = pool.gated_host()
    process = host.start()
    wait_until(lambda: any(name.endswith(".partial") for name in host.files), "the build")
    process.kill()
    process.wait()
    assert s3.keys("locks/") == [LOCK_KEY]
    [build] = host.builds
    assert alive(build["pids"][0])
    host.gate.touch()
    wait_until(lambda: not alive(build["pids"][0]), "the build's end")
    assert host.files == ["slot.qcow2"]
    assert host.output.read_bytes() == IMAGE
    assert not s3.keys("images/")


@pytest.mark.parametrize(
    "config",
    [
        {"id": f"{IMAGE_ID}\n", "id_exit": 1},
        {"id": ""},
        {"id": "\n"},
        {"id": f"{IMAGE_ID[:-1]}\n"},
        {"id": f"{IMAGE_ID}0\n"},
        {"id": f"{IMAGE_ID[:-1]}g\n"},
        {"id": f"{IMAGE_ID}\n\n"},
        {"id": f" {IMAGE_ID}\n"},
        {"id": f"a line of a log\n{IMAGE_ID}\n"},
        {"id": f"../{IMAGE_ID[3:]}\n"},
    ],
    ids=["failed", "nothing", "blank", "short", "long", "not-hex", "two-lines", "space", "a-log", "path"],
)
def test_refuses_anything_but_an_id(pool: Pool, s3: FakeS3, config: Dict[str, Any]) -> None:
    """slot-image-id fails or prints anything but 64 hex digits: no request is made."""
    host = pool.host(**config)
    host.output.write_bytes(OLD_IMAGE)
    result = host.run()
    assert result.exit_code == 1
    assert "runnerd's slot-image-id" in result.output
    assert not s3.requests
    assert host.output.read_bytes() == OLD_IMAGE


@pytest.mark.parametrize("config", [{"exit": 1}, {"no_output": True}], ids=["exit-1", "no-file"])
def test_a_failed_build(pool: Pool, s3: FakeS3, config: Dict[str, Any]) -> None:
    """slot-image fails: nothing is uploaded, and the lock is free for the next host."""
    host = pool.host(**config)
    result = host.run()
    assert result.exit_code == 1
    assert "runnerd's slot-image" in result.output
    assert not s3.keys("")
    assert not s3.uploads
    assert not host.files


def test_a_failed_build_leaves_an_older_output(pool: Pool) -> None:
    """slot-image fails: an output that was there before is untouched."""
    host = pool.host(exit=1)
    host.output.write_bytes(OLD_IMAGE)
    assert host.run().exit_code == 1
    assert host.output.read_bytes() == OLD_IMAGE


@pytest.mark.parametrize("built", [True, False], ids=["built", "downloaded"])
def test_the_image_is_readable_by_all(host: Host, s3: FakeS3, built: bool) -> None:
    """Multipass's daemon can open the image, whatever the command's umask is."""
    if not built:
        s3.put_image(IMAGE_ID, IMAGE)
    # The mask is this process's, which the command runs in.
    previous = os.umask(0o077)
    try:
        assert host.run().exit_code == 0
    finally:
        os.umask(previous)
    assert stat.S_IMODE(host.output.stat().st_mode) == 0o644


def test_the_download_replaces_an_older_output(host: Host, s3: FakeS3) -> None:
    """A whole image takes the place of an older one."""
    s3.put_image(IMAGE_ID, IMAGE)
    host.output.write_bytes(OLD_IMAGE)
    assert host.run().exit_code == 0
    assert host.output.read_bytes() == IMAGE


def _other_name(path: Path, how: str) -> Path:
    """
    :param path: A file.
    :type path: Path
    :param how: What the other name is.
    :type how: str
    :return: Another name of the file.
    :rtype: Path
    """
    if how == "same":
        return path
    if how == "dots":
        return path.parent / ".." / path.parent.name / path.name
    other = path.with_name("another-name")
    make: Callable[[Path, Path], None] = {"symlink": os.symlink, "hard-link": os.link}[how]
    make(path, other)
    return other


@pytest.mark.parametrize("how", ["same", "dots", "symlink", "hard-link"])
@pytest.mark.parametrize("what", ["config", "script"])
def test_an_output_that_is_a_file_of_runnerds(host: Host, s3: FakeS3, what: str, how: str) -> None:
    """The image is in the bucket, and the output is the config or runnerd itself: nothing runs, and it is untouched."""
    s3.put_image(IMAGE_ID, IMAGE)
    script = host.directory / "runnerd.py"
    shutil.copy(FAKE_RUNNERD, script)
    needed = {"config": host.config, "script": script}[what]
    before = needed.read_bytes()
    output = _other_name(needed, how)
    result = host.run(runnerd=script, output=output)
    assert result.exit_code == 1
    assert f"The image can't be made at {output}: that is runnerd's {what}, {needed}." in result.output.splitlines()[-1]
    assert needed.read_bytes() == output.read_bytes() == before
    assert not host.runs
    assert not s3.requests


def test_an_output_that_a_config_would_be_a_link_to(host: Host, s3: FakeS3) -> None:
    """The config is a link to where the output is to be, and nothing is there: the image would become the config."""
    s3.put_image(IMAGE_ID, IMAGE)
    config = host.directory / "linked.json"
    config.symlink_to(host.output)
    result = host.run(config=config)
    assert result.exit_code == 1
    assert "that is runnerd's config" in result.output.splitlines()[-1]
    assert not host.output.exists()
