"""
runnerd's configs on a host.
"""

import json
from typing import Any, Dict, Tuple

from infrahouse_toolkit.github_runner.exceptions import (
    IHRunnerdHostFileError,
    IHRunnerdHostUnknown,
)
from infrahouse_toolkit.github_runner.runnerd_host import rules
from infrahouse_toolkit.github_runner.runnerd_host.files import HostFiles
from infrahouse_toolkit.github_runner.runnerd_host.paths import HostPaths
from infrahouse_toolkit.github_runner.runnerd_host.settings import HostSettings


class RunnerdConfigs:
    """
    Makes runnerd's configs from the host's settings, and reads the slots from the one that runnerd runs with.

    :param settings: The settings.
    :type settings: HostSettings
    :param paths: Where the host has things.
    :type paths: HostPaths
    """

    #: What the slot image is built with at most: runnerd's own build of it was measured with this. Neither is in the
    #: image's ID.
    IMAGE_CPUS = 4
    IMAGE_MEMORY_GB = 8
    #: How large runnerd's config may be, in bytes. One that is made from the largest settings is up to three times as
    #: large as they are: it has a line for each label, and an escape for each character that isn't ASCII.
    BYTES = 4 * HostSettings.BYTES

    def __init__(self, settings: HostSettings, paths: HostPaths) -> None:
        self._settings = settings
        self._paths = paths

    # --- Public properties ---

    @property
    def slots(self) -> Tuple[str, int]:
        """
        :return: The name that runnerd's slots have before their numbers, and how many it has, by the config that it
            runs with. Once runnerd has started, that one stays, whatever the settings are by then.
        :rtype: tuple
        :raises IHRunnerdHostUnknown: If the config isn't there, or doesn't say it.
        """
        path = self._paths.runnerd_config
        try:
            config = json.loads(HostFiles.read(path, self.BYTES).decode("utf-8"))
        except (IHRunnerdHostFileError, OSError, RecursionError, ValueError) as err:
            raise IHRunnerdHostUnknown(f"can't tell which slots runnerd has here: {path} can't be read: {err}") from err
        host, slots = (config.get("host"), config.get("slots")) if isinstance(config, dict) else (None, None)
        problems = [*rules.RUNNER_NAME.problems("host", host), *rules.NUMBER.problems("slots", slots)]
        if problems:
            raise IHRunnerdHostUnknown(f"can't tell which slots runnerd has here: in {path}, {', and '.join(problems)}")
        return host, slots

    # --- Public methods ---

    def image(self, processors: int) -> bytes:
        """
        :param processors: How many processors the host has.
        :type processors: int
        :return: The config that the slot image is made from. What the image's ID covers is the same on every host with
            these settings: ``cloud_init``, ``disk``, and the contents in the settings' order.
        :rtype: bytes
        """
        settings = self._settings
        config = self._common()
        config.update(
            slots=1,
            cpus=min(self.IMAGE_CPUS, processors),
            # The host has its slots' memory: they don't exist yet.
            memory=f"{min(self.IMAGE_MEMORY_GB, settings['slots'] * settings['slot_memory_gb'])}G",
            # The pool's: its images may not fit in a smaller one.
            disk=f"{settings['slot_disk_gb']}G",
            apt_repositories=settings["apt_repositories"],
            packages=settings["packages"],
            prepull_images=settings["prepull_images"],
        )
        return self._json(config)

    def runnerd(self, from_slot_image: bool) -> bytes:
        """
        :param from_slot_image: Whether the host's slots are made from the slot image, which has the contents. If not,
            they came with the image that the host booted.
        :type from_slot_image: bool
        :return: The config that runnerd runs with, and that the slots are made by.
        :rtype: bytes
        """
        config = self._common()
        # The slots have the same names on every host. The prefix is what tells the hosts' runners apart.
        config.update(runner_prefix=self._settings["runner_prefix"], reset="snapshot")
        if from_slot_image:
            config.update(
                image=f"file://{self._paths.image}",
                cloud_init=self._paths.slot_yaml,
                disk=f"{self._settings['slot_disk_gb']}G",
            )
        return self._json(config)

    # --- Private methods ---

    def _common(self) -> Dict[str, Any]:
        """
        :return: What both configs have, unless one of them has a value of its own. None of it is a secret:
            ``token_command`` gets a new token each time.
        :rtype: dict
        """
        settings = self._settings
        return {
            "org": settings["github_org_name"],
            "host": settings["slot_host"],
            "multipass": self._paths.multipass,
            "slots": settings["slots"],
            "cpus": settings["slot_vcpus"],
            "memory": f"{settings['slot_memory_gb']}G",
            "cloud_init": self._paths.base_yaml,
            "labels": settings["labels"],
            "token_command": [
                self._paths.toolkit,
                "runner-app-token",
                "--app-id",
                str(settings["github_app_id"]),
                "--kms-key-arn",
                settings["github_app_kms_key_arn"],
                "--org",
                settings["github_org_name"],
            ],
        }

    @staticmethod
    def _json(config: Dict[str, Any]) -> bytes:
        """
        :param config: A config.
        :type config: dict
        :return: Its file's content.
        :rtype: bytes
        """
        return (json.dumps(config, indent=2) + "\n").encode("ascii")
