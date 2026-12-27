"""
Tests for runnerd's configs on a host (SEC-94), key by key.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from infrahouse_toolkit.github_runner.runnerd_host.configs import RunnerdConfigs
from infrahouse_toolkit.github_runner.runnerd_host.paths import HostPaths
from infrahouse_toolkit.github_runner.runnerd_host.settings import HostSettings
from infrahouse_toolkit.github_runner.runnerd_host.tests.fake_host import SETTINGS

TOKEN_COMMAND = [
    "/usr/local/bin/ih-github",
    "runner-app-token",
    "--app-id",
    "123456",
    "--kms-key-arn",
    "arn:aws:kms:us-west-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab",
    "--org",
    "example",
]
SHIPPED = {
    "org": "example",
    "host": "runnerd",
    "runner_prefix": "i-0123456789abcdef0",
    "multipass": "/snap/bin/multipass",
    "slots": 3,
    "cpus": 2,
    "memory": "7G",
    "cloud_init": "/root/runnerd/base.yaml",
    "labels": ["self-hosted", "linux"],
    "token_command": TOKEN_COMMAND,
    "reset": "snapshot",
}
FROM_SLOT_IMAGE = {
    **SHIPPED,
    "image": "file:///var/snap/multipass/common/slot-cache/slot.qcow2",
    "cloud_init": "/root/runnerd/slot.yaml",
    "disk": "30G",
}
IMAGE = {
    "org": "example",
    "host": "runnerd",
    "multipass": "/snap/bin/multipass",
    "slots": 1,
    "cpus": 4,
    "memory": "8G",
    "disk": "30G",
    "cloud_init": "/root/runnerd/base.yaml",
    "labels": ["self-hosted", "linux"],
    "token_command": TOKEN_COMMAND,
    "apt_repositories": SETTINGS["apt_repositories"],
    "packages": ["zsh", "golang"],
    "prepull_images": ["postgres:18"],
}
#: What the image's ID covers.
IN_THE_ID = {"cloud_init", "image", "disk", "apt_repositories", "packages", "prepull_images"}


class HostConfigs(RunnerdConfigs):
    """
    The configs of a host with the tests' settings.

    :param settings: Settings over those.
    :type settings: Any
    """

    def __init__(self, **settings: Any) -> None:
        values = {**SETTINGS, "terminating_marker": "/marker", **settings}
        super().__init__(HostSettings(values, "host.json"), HostPaths())

    # --- Public properties ---

    @property
    def image_inputs(self) -> dict:
        """
        :return: What the image's ID covers of the host's config.
        :rtype: dict
        """
        return {key: value for key, value in json.loads(self.image(processors=4)).items() if key in IN_THE_ID}


def test_runnerd_config() -> None:
    """A host whose slots are from the slot image has the image, its cloud-init file and the disk besides."""
    assert json.loads(HostConfigs().runnerd(from_slot_image=True)) == FROM_SLOT_IMAGE
    assert json.loads(HostConfigs().runnerd(from_slot_image=False)) == SHIPPED


def test_image_config() -> None:
    """It has the contents, and nothing that only runnerd's own run needs."""
    assert json.loads(HostConfigs().image(processors=16)) == IMAGE


@pytest.mark.parametrize(
    "processors, slots, memory, cpus, shown", [(2, 3, 7, 2, "8G"), (4, 1, 4, 4, "4G"), (64, 2, 3, 4, "6G")]
)
def test_the_size_of_the_image_build(processors: int, slots: int, memory: int, cpus: int, shown: str) -> None:
    """It is what the host has, up to 4 processors and 8 GB."""
    config = json.loads(HostConfigs(slots=slots, slot_memory_gb=memory).image(processors))
    assert (config["cpus"], config["memory"]) == (cpus, shown)


@pytest.mark.parametrize(
    "settings, is_the_same",
    [
        ({"slots": 8, "slot_vcpus": 4, "slot_memory_gb": 1, "labels": ["x"], "runner_prefix": "i-1"}, True),
        ({"github_app_id": 1, "github_org_name": "other", "slot_host": "other"}, True),
        ({"slot_disk_gb": 31}, False),
        ({"packages": ["golang", "zsh"]}, False),
        ({"apt_repositories": []}, False),
        ({"prepull_images": []}, False),
    ],
)
def test_what_decides_the_image(settings: dict, is_the_same: bool) -> None:
    """Two hosts with the same disk and contents share an image, whatever else is different."""
    assert (HostConfigs(**settings).image_inputs == HostConfigs().image_inputs) is is_the_same


def test_the_files_are_ascii() -> None:
    """They end with a line feed, and hold any text."""
    written = HostConfigs(labels=["caf\u00e9"]).runnerd(from_slot_image=False)
    assert written.isascii() and written.endswith(b"}\n")
    assert json.loads(written)["labels"] == ["caf\u00e9"]


#: Labels that make a config grow, by what they have.
LABELS = {
    "ASCII": "a",
    "two bytes": "\u00e9",
    "three bytes": "\u20ac",
    "four bytes": "\U0001f600",
    "a quote": '"',
    "a backslash": "\\",
    "a word": "\u00e9" * 32,
    "a very long one": "\U0001f600" * 100_000,
}


@pytest.mark.parametrize("kind", LABELS)
def test_the_largest_config_can_be_read_back(kind: str, tmp_path: Path) -> None:
    """
    A config can be larger than the settings that it is made from: it has a line for each label, and an escape for each
    character that isn't ASCII. As many labels as a settings file can have still make one that the command reads.
    """
    file, label = tmp_path / "host.json", LABELS[kind]
    values = {**SETTINGS, "terminating_marker": "/marker", "labels": []}
    room = HostSettings.BYTES - len(json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode())
    size = len(json.dumps(label, ensure_ascii=False).encode()) + 1
    values["labels"] = [label] * (room // size)
    file.write_text(json.dumps(values, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    assert HostSettings.BYTES - size < file.stat().st_size <= HostSettings.BYTES
    settings = HostSettings.load(str(file))
    settings.check(for_slot_image=True)
    paths = HostPaths(etc=str(tmp_path))
    configs = RunnerdConfigs(settings, paths)
    for from_slot_image in (False, True):
        Path(paths.runnerd_config).write_bytes(configs.runnerd(from_slot_image))
        assert configs.slots == ("runnerd", 3)
        assert json.loads(Path(paths.runnerd_config).read_text(encoding="ascii"))["labels"] == values["labels"]
