"""
Tests for a runnerd host's settings file (SEC-94).
"""

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest

from infrahouse_toolkit.cli.ih_github import params
from infrahouse_toolkit.github_runner.exceptions import IHRunnerdHostSettingsError
from infrahouse_toolkit.github_runner.runnerd_host import rules
from infrahouse_toolkit.github_runner.runnerd_host.settings import HostSettings
from infrahouse_toolkit.github_runner.runnerd_host.tests.fake_host import (
    SETTINGS,
    SLOT_IMAGE_KEYS,
)

GOOD = {**SETTINGS, "terminating_marker": "/var/lib/runnerd-drain/terminating"}
#: The keys of the fact that are for the host's drain alone.
UNUSED = {"termination_hook_name", "asg_name"}
REPOSITORY = SETTINGS["apt_repositories"][0]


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
    assert f"is wrong, and nothing was set up: it has no {key}." in said


def test_every_problem_is_named(file: SettingsFile) -> None:
    """All of them in one message."""
    said = file.refusal({**GOOD, "slots": 0, "slot_vcpus": None, "labels": [], "runnerd_commit": "main"})
    assert said.endswith(
        "it has no slot_vcpus; labels must be a list of one or more strings, not []; "
        "slots must be a whole number, 1 or more, not 0; "
        'runnerd_commit must be a commit\'s full SHA, 40 lowercase hex digits, not "main".'
    )


@pytest.mark.parametrize(
    "key, value",
    [
        ("github_org_name", 5),
        ("github_org_name", "a\nb"),
        ("github_org_name", "-example"),
        ("github_org_name", "x" * 40),
        ("github_app_kms_key_arn", "alias/runner-app"),
        ("github_app_kms_key_arn", "arn:aws:kms:us-west-1:123456789012:key/*"),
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
        ("slot_host", "1x"),
        ("slot_host", "a.b"),
        ("slot_host", "a_b"),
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
        ("packages", {}),
        ("apt_repositories", REPOSITORY),
        ("apt_repositories", "deb x"),
        ("prepull_images", "postgres:18"),
    ],
)
def test_a_wrong_value(key: str, value: Any, file: SettingsFile) -> None:
    """The message names the key, says what it has to be, and shows what it is."""
    said = file.refusal({**GOOD, key: value})
    # Of a list, it names the item.
    assert re.search(rf"{key}(\[\d+\])? must be ", said) and ", not " in said


# --- What runnerd takes ---


@pytest.mark.parametrize(
    "key, item",
    [
        ("packages", None),
        ("packages", "Zsh"),
        ("packages", "z"),
        ("packages", "zsh-"),
        ("packages", "zsh golang"),
        ("packages", "-zsh"),
        ("prepull_images", "postgres:18\n"),
        ("prepull_images", ["postgres:18"]),
        ("prepull_images", "Postgres"),
        ("prepull_images", "postgres:"),
        ("prepull_images", "a" * 256),
        ("apt_repositories", "deb x"),
        ("apt_repositories", []),
        ("apt_repositories", None),
    ],
)
def test_a_wrong_item(key: str, item: Any, file: SettingsFile) -> None:
    """runnerd would refuse the slot image's config for it, once the host has been set up halfway."""
    settings = {**GOOD, key: [*SETTINGS[key][:1], item]}
    said = file.refusal(settings)
    assert f"nothing was set up: {key}[1] must be " in said and "; " not in said
    file.load(settings).check()


#: What a repository's keys can't have. Each is one that runnerd refuses.
WRONG_IN_A_REPOSITORY = {
    "name": [5, "Example", "-example", "a.b", "a/b", "x" * 64],
    "url": [5, "http://apt.example.com", "https://", "https://u:p@apt.example.com", "https://a.com/?q", "https://a/ b"],
    "suite": ["noble main", "./", "noble/", ["noble"]],
    "components": [[], "main", {"main": 1}, ["main", ""], ["main", None], ["main", "a b"]],
    "key_url": ["file:///key.asc", "https://apt.example.com/key.asc#x"],
    "key_fingerprint": ["01234567", "0" * 39, "0" * 41, "x" * 40, "0123 " * 8, "\uff10" * 40],
}


@pytest.mark.parametrize(
    "key, value", [(key, value) for key, values in WRONG_IN_A_REPOSITORY.items() for value in values]
)
def test_a_wrong_value_in_a_repository(key: str, value: Any, file: SettingsFile) -> None:
    """The message names the repository, by its number, and the key. A host whose slots are there doesn't care."""
    settings = {**GOOD, "apt_repositories": [REPOSITORY, {**REPOSITORY, "name": "second", key: value}]}
    said = file.refusal(settings)
    assert re.search(rf"nothing was set up: apt_repositories\[1\]\.{key}(\[1\])? must be [^;]+, not [^;]+\.$", said)
    file.load(settings).check()


@pytest.mark.parametrize("key", REPOSITORY)
@pytest.mark.parametrize("value", ["missing", None])
def test_a_repository_without_a_key(value: Any, key: str, file: SettingsFile) -> None:
    """It has six."""
    repository = {**REPOSITORY, key: value}
    if value == "missing":
        del repository[key]
    said = file.refusal({**GOOD, "apt_repositories": [repository]})
    assert said.endswith(f"nothing was set up: apt_repositories[0] has no {key}.")


def test_a_repository_with_a_key_too_many(file: SettingsFile) -> None:
    """runnerd refuses it, so this isn't like a key of the settings that nobody knows."""
    settings = {**GOOD, "apt_repositories": [{**REPOSITORY, "arch": "amd64", "b\n": 1}]}
    said = file.refusal(settings)
    assert said.endswith(
        'nothing was set up: apt_repositories[0] has the key "arch", which runnerd doesn\'t take; '
        'apt_repositories[0] has the key "b\\n", which runnerd doesn\'t take.'
    )
    file.load(settings).check()


def test_two_repositories_with_one_name(file: SettingsFile) -> None:
    """runnerd names a repository's files after it."""
    second = {**REPOSITORY, "url": "https://apt.example.org"}
    said = file.refusal({**GOOD, "apt_repositories": [REPOSITORY, second]})
    assert said.endswith('nothing was set up: apt_repositories[1] has the name of another one, "example".')


@pytest.mark.parametrize(
    "key, value",
    [
        ("packages", ["g++", "libstdc++6", "python3.12", "0ad"]),
        ("prepull_images", ["ghcr.io/a/b__c:1.0", "localhost:5000/x@sha256:" + "0" * 64, "a" * 255]),
        ("apt_repositories", [{**REPOSITORY, "key_fingerprint": "0123456789abcdef" * 4}]),
        ("apt_repositories", [{**REPOSITORY, "url": "https://apt.example.com:8443/a~b/c+d/", "suite": "noble-pgdg"}]),
        ("apt_repositories", [REPOSITORY, {**REPOSITORY, "name": "x" * 63, "components": ["main", "non-free_1.0"]}]),
    ],
)
def test_what_runnerd_takes(key: str, value: Any, file: SettingsFile) -> None:
    """So does the toolkit."""
    file.load({**GOOD, key: value}).check(for_slot_image=True)


def test_many_wrong_items(file: SettingsFile) -> None:
    """The message stays one that somebody can read, and names the other keys too."""
    said = file.refusal({**GOOD, "packages": [None] * 10_000, "slot_vcpus": 0})
    assert "packages[4] must be " in said and "packages[5]" not in said
    assert "; 9995 more in packages." in said and "slot_vcpus must be" in said


@pytest.mark.parametrize("key", ["slot_host", "runner_prefix"])
@pytest.mark.parametrize(
    "slots, longest", [(1, 53), (3, 53), (9, 53), (10, 52), (99, 52), (100, 51), (10**12, 41), (0, 53), ("3", 53)]
)
def test_the_longest_name(slots: Any, longest: int, key: str, file: SettingsFile) -> None:
    """GitHub takes 64 characters for a runner's name, and runnerd puts the slot's number and 8 digits after it."""
    settings = {**GOOD, "slots": slots, key: "x" * longest}
    if isinstance(slots, int) and slots:
        file.load(settings).check(for_slot_image=True)
    else:
        assert key not in file.refusal(settings)
    said = file.refusal({**settings, key: "x" * (longest + 1)})
    assert f"{key} must have {longest} characters at most" in said and f", not {longest + 1}" in said
    # A host that has its slots runs the same runnerd.
    assert key in file.refusal({**settings, key: "x" * (longest + 1)}, for_slot_image=False)


def test_the_patterns_of_the_options() -> None:
    """Some settings become options of the toolkit's own commands, which refuse what doesn't match these."""
    for rule, option in {
        rules.BUCKET: params.S3_BUCKET,
        rules.KMS_KEY: params.KMS_KEY_ARN,
        rules.ORGANIZATION: params.ORGANIZATION,
        rules.REGION: params.AWS_REGION,
    }.items():
        assert rule.pattern == option._pattern.pattern  # pylint: disable=protected-access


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
    settings = file.load({**GOOD, "labels": [text]})
    settings.check(for_slot_image=True)
    assert settings["labels"] == [text]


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
