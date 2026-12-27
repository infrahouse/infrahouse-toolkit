"""
Tests for a runnerd host's settings file (SEC-94).
"""

import json
import os
import re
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


class SettingsFile:
    """
    A settings file.

    :param tmp_path: The test's directory.
    :type tmp_path: Path
    """

    def __init__(self, tmp_path: Path) -> None:
        self.path = tmp_path / "host.json"

    # --- Public methods ---

    def load(self, content: Any) -> HostSettings:
        """
        :param content: The file's content: bytes, or a value to write as JSON.
        :type content: Any
        :return: The settings.
        :rtype: HostSettings
        """
        self.path.write_bytes(content if isinstance(content, bytes) else json.dumps(content).encode())
        return HostSettings.load(str(self.path))

    def refusal(self, content: Any, for_slot_image: bool = True) -> str:
        """
        :param content: As :meth:`load` takes it.
        :type content: Any
        :param for_slot_image: Whether the host's slots come from the slot image.
        :type for_slot_image: bool
        :return: The message with which the settings are refused.
        :rtype: str
        """
        with pytest.raises(IHRunnerdHostSettingsError) as refused:
            self.load(content).check(for_slot_image)
        said = str(refused.value)
        assert said.isascii() and said.isprintable() and len(said) < 2000
        return said


@pytest.fixture(name="file")
def _file(tmp_path: Path) -> SettingsFile:
    """
    :param tmp_path: The test's directory.
    :return: A settings file, not written yet.
    """
    return SettingsFile(tmp_path)


def test_good_settings(file: SettingsFile) -> None:
    """They pass, and a key that nobody knows doesn't matter."""
    settings = file.load({**GOOD, "a_new_key": None})
    settings.check(for_slot_image=True)
    assert settings.slots == ("runnerd", 3)
    assert {key: settings[key] for key in GOOD} == GOOD


@pytest.mark.parametrize("key", SLOT_IMAGE_KEYS)
@pytest.mark.parametrize("value", [None, "", 0, "wrong"])
def test_the_five_keys(value: Any, key: str, file: SettingsFile) -> None:
    """Only a host that makes its slots needs them."""
    settings = file.load({**GOOD, key: value})
    if key == "slot_image_bucket" and value == "wrong":
        settings.check(for_slot_image=True)
        return
    with pytest.raises(IHRunnerdHostSettingsError, match=f"This host makes its slots itself.*{key}"):
        settings.check(for_slot_image=True)


@pytest.mark.parametrize("key", ["packages", "apt_repositories", "prepull_images"])
def test_an_empty_list(key: str, file: SettingsFile) -> None:
    """A pool's slots may need nothing."""
    file.load({**GOOD, key: []}).check(for_slot_image=True)


@pytest.mark.parametrize("key", sorted(set(GOOD) - UNUSED))
@pytest.mark.parametrize("value", [None, "", "missing"])
def test_a_missing_key(value: Any, key: str, file: SettingsFile) -> None:
    """A null and an empty string, which Puppet makes of a null, count as missing."""
    settings = {**GOOD, key: value}
    if value == "missing":
        del settings[key]
    said = file.refusal(settings)
    assert f"is wrong, and nothing was changed: it has no {key}." in said


def test_every_problem_is_named(file: SettingsFile) -> None:
    """All of them in one message."""
    said = file.refusal({**GOOD, "slots": 0, "slot_vcpus": None, "labels": [], "runnerd_commit": "main"})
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
        ("apt_repositories", [{"name": "example"}]),
        ("apt_repositories", [*SETTINGS["apt_repositories"], {"name": "example"}]),
        ("apt_repositories", [{**SETTINGS["apt_repositories"][0], "components": []}]),
        ("apt_repositories", [{**SETTINGS["apt_repositories"][0], "components": "main"}]),
        ("apt_repositories", [{**SETTINGS["apt_repositories"][0], "url": 5}]),
        ("apt_repositories", [{**SETTINGS["apt_repositories"][0], "suite": ""}]),
        ("apt_repositories", SETTINGS["apt_repositories"][0]),
        ("prepull_images", ["postgres:18\n"]),
        ("prepull_images", [["postgres:18"]]),
    ],
)
def test_a_wrong_value(key: str, value: Any, file: SettingsFile) -> None:
    """The message names the key, says what it has to be, and shows what it is."""
    said = file.refusal({**GOOD, key: value})
    assert f"{key} must be " in said and ", not " in said


@pytest.mark.parametrize("key", ["name", "url", "suite", "components", "key_url", "key_fingerprint"])
def test_a_repository_without_a_key(key: str, file: SettingsFile) -> None:
    """It has six, and runnerd's build fails without any of them. The host would have been set up halfway by then."""
    repository = {name: value for name, value in SETTINGS["apt_repositories"][0].items() if name != key}
    said = file.refusal({**GOOD, "apt_repositories": [repository]})
    assert re.search("apt_repositories must be a list of objects, each with name, .* and components, a list", said)
    assert not file.load({**GOOD, "apt_repositories": [repository]}).check()


def test_the_problems_of_both_kinds(file: SettingsFile) -> None:
    """A host that makes its slots hears of all of them at once, and one that has them only of its own."""
    settings = {**GOOD, "github_app_id": None, "slot_image_bucket": None, "packages": "zsh", "labels": []}
    said = file.refusal(settings)
    assert said.startswith("This host makes its slots itself. ")
    assert "it has no github_app_id; it has no slot_image_bucket; labels must be" in said
    assert "; packages must be" in said
    said = file.refusal(settings, for_slot_image=False)
    assert said.startswith("The settings file ")
    assert "it has no github_app_id; labels must be" in said
    assert "slot_image_bucket" not in said and "packages" not in said


@pytest.mark.parametrize("key", sorted({*GOOD, "a_new_key"} - UNUSED))
def test_what_a_look_needs(key: str, file: SettingsFile) -> None:
    """Three settings are needed to tell what the host is. The others are checked afterwards."""
    settings = file.load({**GOOD, key: None})
    if key in ("slots", "slot_host", "terminating_marker"):
        with pytest.raises(IHRunnerdHostSettingsError, match=f"it has no {key}"):
            settings.check_for_look()
    else:
        settings.check_for_look()


def test_text_that_a_shell_would_read(file: SettingsFile) -> None:
    """It is text: nothing goes through a shell."""
    text = "a \"b\" 'c' $(id) `id` ; \\ \u00e9"
    settings = file.load({**GOOD, "github_org_name": text, "labels": [text]})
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
def test_a_file_that_isnt_settings(content: bytes, why: str, file: SettingsFile) -> None:
    """It is refused in one line, whatever it has."""
    with pytest.raises(IHRunnerdHostSettingsError, match=why):
        file.load(content)


def test_a_huge_number_of_slots(file: SettingsFile) -> None:
    """runnerd has no limit for it, so this is its number. The look for the slots is what bounds the work."""
    assert file.load({**GOOD, "slots": 10**12}).slots == ("runnerd", 10**12)


@pytest.mark.parametrize("name", ["no-such-file", "", "a\0b"])
def test_a_file_that_isnt_there(name: str, tmp_path: Path) -> None:
    """It is refused, and so is a directory."""
    with pytest.raises(IHRunnerdHostSettingsError, match="can't be read"):
        HostSettings.load(os.path.join(tmp_path, name))


def test_a_named_pipe(file: SettingsFile) -> None:
    """Nothing waits for somebody to write to it."""
    os.mkfifo(file.path)
    with pytest.raises(IHRunnerdHostSettingsError, match=r"can't be read: .*host.json isn't a file\.$"):
        HostSettings.load(str(file.path))


def test_a_link_to_the_file(file: SettingsFile, tmp_path: Path) -> None:
    """It is as good as the file."""
    file.load(GOOD)
    (tmp_path / "link.json").symlink_to(file.path)
    HostSettings.load(str(tmp_path / "link.json")).check(for_slot_image=True)
