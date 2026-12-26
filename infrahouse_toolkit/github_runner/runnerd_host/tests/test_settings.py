"""
Tests for a runnerd host's settings file (SEC-94).
"""

import json
import os
from pathlib import Path
from typing import Any

import pytest

from infrahouse_toolkit.github_runner.exceptions import IHRunnerdHostSettingsError
from infrahouse_toolkit.github_runner.runnerd_host.settings import HostSettings
from infrahouse_toolkit.github_runner.runnerd_host.tests.fake_host import (
    SETTINGS,
    SLOT_IMAGE_KEYS,
)

GOOD = {**SETTINGS, "terminating_marker": "/var/lib/runnerd-drain/terminating"}
#: The keys of the fact that are for the host's drain alone.
UNUSED = {"termination_hook_name", "asg_name"}


def _load(tmp_path: Path, content: Any) -> HostSettings:
    """
    :param tmp_path: The test's directory.
    :param content: The file's content: bytes, or a value to write as JSON.
    :return: The settings.
    """
    path = tmp_path / "host.json"
    path.write_bytes(content if isinstance(content, bytes) else json.dumps(content).encode())
    return HostSettings.load(str(path))


def _refusal(tmp_path: Path, content: Any) -> str:
    """
    :param tmp_path: The test's directory.
    :param content: As :func:`_load` takes it.
    :return: The message with which the file is refused.
    """
    with pytest.raises(IHRunnerdHostSettingsError) as refused:
        _load(tmp_path, content).check_slot_image()
    said = str(refused.value)
    assert said.isascii() and said.isprintable() and len(said) < 2000
    return said


def test_good_settings(tmp_path: Path) -> None:
    """They pass, and a key that nobody knows doesn't matter."""
    settings = _load(tmp_path, {**GOOD, "a_new_key": None})
    settings.check_slot_image()
    assert settings.slots == ("runnerd", 3)
    assert {key: settings[key] for key in GOOD} == GOOD


@pytest.mark.parametrize("key", SLOT_IMAGE_KEYS)
@pytest.mark.parametrize("value", [None, "", 0, "wrong"])
def test_the_five_keys(value: Any, key: str, tmp_path: Path) -> None:
    """Only a host that makes its slots needs them."""
    settings = _load(tmp_path, {**GOOD, key: value})
    if key == "slot_image_bucket" and value == "wrong":
        settings.check_slot_image()
        return
    with pytest.raises(IHRunnerdHostSettingsError, match=f"This host makes its slots itself.*{key}"):
        settings.check_slot_image()


@pytest.mark.parametrize("key", ["packages", "apt_repositories", "prepull_images"])
def test_an_empty_list(key: str, tmp_path: Path) -> None:
    """A pool's slots may need nothing."""
    _load(tmp_path, {**GOOD, key: []}).check_slot_image()


@pytest.mark.parametrize("key", sorted(set(GOOD) - UNUSED))
@pytest.mark.parametrize("value", [None, "", "missing"])
def test_a_missing_key(value: Any, key: str, tmp_path: Path) -> None:
    """A null and an empty string, which Puppet makes of a null, count as missing."""
    settings = {**GOOD, key: value}
    if value == "missing":
        del settings[key]
    said = _refusal(tmp_path, settings)
    assert f"is wrong, and nothing was changed: it has no {key}." in said


def test_every_problem_is_named(tmp_path: Path) -> None:
    """All of them in one message."""
    said = _refusal(tmp_path, {**GOOD, "slots": 0, "slot_vcpus": None, "labels": [], "runnerd_commit": "main"})
    assert said.endswith(
        "it has no slot_vcpus; labels must be a list of one or more strings of printable characters, not []; "
        "slots must be a whole number, 1 or more, not 0; "
        'runnerd_commit must be a commit\'s full SHA, 40 lowercase hex digits, not "main".'
    )


@pytest.mark.parametrize(
    "key, value",
    [
        ("github_org_name", 5),
        ("github_org_name", "a\nb"),
        ("github_app_id", "123456"),
        ("github_app_id", True),
        ("github_app_id", 1.5),
        ("labels", "self-hosted"),
        ("labels", ["self-hosted", ""]),
        ("labels", ["self-hosted", 7]),
        ("slots", -1),
        ("slots", 2.0),
        ("slots", [3]),
        ("slot_memory_gb", "7G"),
        ("slot_host", "a b"),
        ("slot_host", "../x"),
        ("slot_host", "-x"),
        ("slot_host", "runnerd\n"),
        ("slot_host", "x" * 65),
        ("runner_prefix", "i-0123,clean"),
        ("runnerd_commit", "57a05bf"),
        ("runnerd_commit", "--upload-pack=x" + "0" * 25),
        ("runnerd_commit", "57A05BFBFDFDE142319D59779E9E8A861E66C764"),
        ("terminating_marker", "var/lib/x"),
        ("terminating_marker", "/var/lib/a b"),
        ("terminating_marker", "/"),
        ("aws_region", "us-west-1 --debug"),
        ("aws_region", "$(id)"),
        ("slot_disk_gb", 0),
        ("slot_image_bucket", "--bucket"),
        ("slot_image_bucket", "Example"),
        ("packages", "zsh"),
        ("packages", {"zsh": 1}),
        ("packages", ["zsh", None]),
        ("apt_repositories", [{}]),
        ("apt_repositories", ["deb x"]),
        ("apt_repositories", [{"": 1}]),
        ("prepull_images", ["postgres:18\n"]),
        ("prepull_images", [["postgres:18"]]),
    ],
)
def test_a_wrong_value(key: str, value: Any, tmp_path: Path) -> None:
    """The message names the key, says what it has to be, and shows what it is."""
    said = _refusal(tmp_path, {**GOOD, key: value})
    assert f"{key} must be " in said and ", not " in said


def test_text_that_a_shell_would_read(tmp_path: Path) -> None:
    """It is text: nothing goes through a shell."""
    text = "a \"b\" 'c' $(id) `id` ; \\ \u00e9"
    settings = _load(tmp_path, {**GOOD, "github_org_name": text, "labels": [text]})
    assert (settings["github_org_name"], settings["labels"]) == (text, [text])


@pytest.mark.parametrize(
    "content, why",
    [
        (b"", "isn't JSON"),
        (b"{", "isn't JSON"),
        (b"\xff\xfe{}", "isn't JSON"),
        (b"\xef\xbb\xbf{}", "isn't JSON"),
        (b'{"slots": NaN}', "isn't JSON"),
        (b'{"slots": -Infinity}', "isn't JSON"),
        # Those that are long have a name: a test's name is a line of the log, and CI takes minutes for one of 1 MB.
        pytest.param(b'{"slots": ' + b"9" * 5000 + b"}", "isn't JSON", id="a number of 5000 digits"),
        (b"null", "must have one JSON object, not None"),
        (b"[]", "must have one JSON object, not \\[\\]"),
        (b'"text"', "must have one JSON object"),
        pytest.param(b"[" * 100_000 + b"]" * 100_000, "is nested too deep", id="100000 levels"),
        pytest.param(b'{"a": ' + b"[" * 100_000 + b"]" * 100_000 + b"}", "is nested too deep", id="100001 levels"),
        pytest.param(b'{"a": ' + b"[" * 50 + b"]" * 50 + b"}", "is nested too deep", id="51 levels"),
        pytest.param(b'{"a": "' + b"x" * 1024 * 1024 + b'"}', "is larger than 1048576 bytes", id="over 1 MB"),
    ],
)
def test_a_file_that_isnt_settings(content: bytes, why: str, tmp_path: Path) -> None:
    """It is refused in one line, whatever it has."""
    with pytest.raises(IHRunnerdHostSettingsError, match=why):
        _load(tmp_path, content)


def test_a_huge_number_of_slots(tmp_path: Path) -> None:
    """runnerd has no limit for it, so this is its number. The look for the slots is what bounds the work."""
    assert _load(tmp_path, {**GOOD, "slots": 10**12}).slots == ("runnerd", 10**12)


@pytest.mark.parametrize("name", ["no-such-file", "", "a\0b"])
def test_a_file_that_isnt_there(name: str, tmp_path: Path) -> None:
    """It is refused, and so is a directory."""
    with pytest.raises(IHRunnerdHostSettingsError, match="can't be read"):
        HostSettings.load(os.path.join(tmp_path, name))
