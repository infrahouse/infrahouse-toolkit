"""
Tests for ``ih-github runner-slot-image`` (SEC-94): its options, its exit codes and its log. What it does is tested in
``infrahouse_toolkit/github_runner/slot_image/tests``.
"""

import re
from typing import List
from unittest import mock

import click
import pytest
from click.testing import CliRunner, Result

from infrahouse_toolkit.cli.ih_github import ih_github
from infrahouse_toolkit.cli.ih_github.cmd_runner_slot_image import (
    RunnerSlotImage,
    cmd_runner_slot_image,
)
from infrahouse_toolkit.github_runner.exceptions import IHSlotImageBucketError
from infrahouse_toolkit.github_runner.slot_image.tests.conftest import (  # pylint: disable=unused-import
    IMAGE,
    IMAGE_ID,
    Host,
    _host,
    _pool,
    _s3,
)
from infrahouse_toolkit.github_runner.slot_image.tests.fake_s3 import FakeS3

REQUIRED = {
    "--bucket": "example-pool-runnerd",
    "--region": "us-west-1",
    "--config": "/root/runnerd/image.json",
    "--output": "/var/lib/slot.qcow2",
}


def _invoke(options: dict) -> Result:
    """
    Run the command.

    :param options: Its options and their values.
    :type options: dict
    :return: The result.
    :rtype: Result
    """
    arguments: List[str] = [text for option in options.items() for text in option]
    return CliRunner().invoke(ih_github, ["runner-slot-image", *arguments])


def test_defaults() -> None:
    """Only runnerd's path and the time to wait have a default."""
    defaults = {
        param.name: param.default
        for param in cmd_runner_slot_image.params
        if isinstance(param, click.Option) and not param.required
    }
    assert defaults == {"runnerd": "/root/runnerd/runnerd.py", "timeout": 1200}


def test_no_input_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """A variable that click could take for an option isn't one."""
    assert [param.envvar for param in cmd_runner_slot_image.params] == [None] * 6
    for option in REQUIRED:
        monkeypatch.setenv(f"IH_GITHUB_RUNNER_SLOT_IMAGE_{option[2:].upper()}", REQUIRED[option])
    assert _invoke({}).exit_code == 2


@pytest.mark.parametrize("missing", REQUIRED)
def test_a_missing_option(missing: str) -> None:
    """Each of the others is required."""
    result = _invoke({option: value for option, value in REQUIRED.items() if option != missing})
    assert result.exit_code == 2
    assert f"Missing option '{missing}'" in result.output


@pytest.mark.parametrize(
    "option, value",
    [
        ("--bucket", "Example"),
        ("--bucket", "ab"),
        ("--bucket", "example/key"),
        ("--bucket", "example\n"),
        ("--bucket", "arn:aws:s3:us-west-1:123456789012:accesspoint/example"),
        ("--region", "uswest1"),
        ("--region", "us-west-1a"),
        ("--region", ""),
        ("--timeout", "-1"),
        ("--timeout", "inf"),
        ("--timeout", "nan"),
        ("--timeout", "soon"),
    ],
)
def test_a_value_of_the_wrong_form(option: str, value: str) -> None:
    """Exit 2, before anything runs."""
    with mock.patch.object(RunnerSlotImage, "get") as get:
        result = _invoke({**REQUIRED, option: value})
    assert result.exit_code == 2
    get.assert_not_called()


@pytest.mark.parametrize("region", ["us-west-1", "ap-southeast-2", "us-gov-west-1"])
def test_regions(region: str) -> None:
    """The names of regions that AWS has."""
    with mock.patch.object(RunnerSlotImage, "get"):
        assert _invoke({**REQUIRED, "--region": region}).exit_code == 0


def test_an_error_is_one_line() -> None:
    """An error is one line on stderr, and exit 1."""
    with mock.patch.object(RunnerSlotImage, "get", side_effect=IHSlotImageBucketError("S3 didn't say.")):
        result = _invoke(REQUIRED)
    assert result.exit_code == 1
    assert len(result.output.splitlines()) == 1
    assert "ERROR" in result.output and "S3 didn't say." in result.output
    assert not result.stdout or result.stdout == result.output


def test_the_help_says_what_the_role_and_the_bucket_need() -> None:
    """The permissions and the bucket's policy, as terraform-aws-actions-runner has them."""
    text = " ".join(CliRunner().invoke(ih_github, ["runner-slot-image", "--help"]).output.split())
    for words in (
        "s3:ListBucket on the bucket",
        "s3:GetObject, s3:PutObject and s3:AbortMultipartUpload on images/*",
        "s3:GetObject, s3:PutObject and s3:DeleteObject on locks/*",
        "an image that is finished without If-None-Match",
        "a lock that is written without If-None-Match or If-Match",
        "a lock that is deleted without If-Match",
        "It must allow CreateMultipartUpload and UploadPart on images/* without a condition",
    ):
        assert words in text


def test_the_log_of_a_build(host: Host) -> None:
    """It says that the host builds and uploads, as it happens, and sums the run up in the last line."""
    result = host.run()
    lines = result.output.splitlines()
    building, uploading = (
        next(n for n, line in enumerate(lines) if word in line) for word in ("building", "Uploading")
    )
    assert building < uploading < len(lines) - 1
    assert re.search(
        rf"The slot image {IMAGE_ID} is at {re.escape(str(host.output))}: built here and uploaded, {len(IMAGE)} bytes\."
        r" Steps: asked for the ID in \d+\.\d s, built in \d+\.\d s, uploaded in \d+\.\d s\.$",
        lines[-1],
    ), lines[-1]


def test_the_log_of_a_download(host: Host, s3: FakeS3) -> None:
    """It says that the host downloads, as it happens, and sums the run up in the last line."""
    s3.put_image(IMAGE_ID, IMAGE)
    lines = host.run().output.splitlines()
    assert any(
        f"Downloading s3://{s3.bucket}/images/{IMAGE_ID}.qcow2, {len(IMAGE)} bytes" in line for line in lines[:-1]
    )
    assert re.search(
        rf"The slot image {IMAGE_ID} is at {re.escape(str(host.output))}: downloaded, {len(IMAGE)} bytes\."
        r" Steps: asked for the ID in \d+\.\d s, downloaded in \d+\.\d s\.$",
        lines[-1],
    ), lines[-1]
