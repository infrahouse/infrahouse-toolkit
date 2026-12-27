"""
What a runnerd host is to be: the settings file of ``ih-github runnerd-host``.
"""

import json
from typing import Any, Dict, Iterable, List, Mapping, NoReturn, Tuple

from infrahouse_toolkit.github_runner.exceptions import (
    IHRunnerdHostFileError,
    IHRunnerdHostSettingsError,
)
from infrahouse_toolkit.github_runner.runnerd_host import rules
from infrahouse_toolkit.github_runner.runnerd_host.files import HostFiles
from infrahouse_toolkit.github_runner.runnerd_host.rules import ListRule, Rule


class HostSettings:
    """
    The settings of a host. Which ones it needs depends on what it is. So they are checked once that is known, with
    :meth:`check`, and before with :meth:`check_for_look`. Nothing else is to be read before that.

    A key that this class doesn't know is ignored. The fact has some for the host's drain, which is Puppet's, and
    terraform-aws-actions-runner may add one before the toolkit reads it: a host with that module must still work.

    :param values: The settings, by their keys.
    :type values: Mapping
    :param path: The file that they come from, for messages.
    :type path: str
    """

    #: How large the file may be, in bytes.
    BYTES = 1024 * 1024
    #: How many levels of lists and objects it may have.
    LEVELS = 20
    #: What every host needs. The last four are Puppet's own, and the others are keys of the ``runnerd`` fact, as
    #: terraform-aws-actions-runner's docs/runnerd.md tables them.
    RULES: Dict[str, Rule] = {
        "github_org_name": rules.ORGANIZATION,
        "github_app_id": rules.NUMBER,
        "github_app_kms_key_arn": rules.KMS_KEY,
        "labels": ListRule("a list of one or more strings", rules.TEXT, least=1),
        "slots": rules.NUMBER,
        "slot_vcpus": rules.NUMBER,
        "slot_memory_gb": rules.NUMBER,
        "aws_region": rules.REGION,
        "slot_host": rules.VM_NAME,
        "runner_prefix": rules.RUNNER_NAME,
        "runnerd_commit": rules.COMMIT,
        "terminating_marker": rules.PATH,
    }
    #: Those that a look at the host needs.
    LOOK_KEYS = ("slots", "slot_host", "terminating_marker")
    #: What a host needs whose slots come from the slot image. These are keys of the fact too. An image that ships its
    #: slots comes with a fact that may not have them.
    SLOT_IMAGE_RULES: Dict[str, Rule] = {
        "slot_disk_gb": rules.NUMBER,
        "slot_image_bucket": rules.BUCKET,
        "packages": ListRule("a list of strings", rules.PACKAGE),
        "apt_repositories": rules.REPOSITORIES,
        "prepull_images": ListRule("a list of strings", rules.IMAGE),
    }
    #: What runnerd begins its runners' names with: either of them can be it.
    NAME_KEYS = ("slot_host", "runner_prefix")
    #: How long a runner's name may be, by GitHub's rule, and what runnerd puts at its end: 8 hex digits.
    RUNNER_NAME_LENGTH = 64
    RUNNER_SUFFIX_DIGITS = 8
    #: How many things that are wrong with one setting a message names.
    NAMED = 5

    def __init__(self, values: Mapping[str, Any], path: str) -> None:
        self._values = values
        self._path = path

    def __getitem__(self, key: str) -> Any:
        """
        :param key: A setting's key.
        :type key: str
        :return: Its value.
        :rtype: Any
        """
        return self._values[key]

    # --- Public properties ---

    @property
    def slots(self) -> Tuple[str, int]:
        """
        :return: The name that the slots have before their numbers, and how many there are.
        :rtype: tuple
        """
        return self._values["slot_host"], self._values["slots"]

    # --- Public methods ---

    def check(self, for_slot_image: bool = False) -> None:
        """
        Check what the host needs.

        :param for_slot_image: Whether its slots come from the slot image, which takes more settings.
        :type for_slot_image: bool
        :raises IHRunnerdHostSettingsError: If a key is missing or wrong. The message names all of them.
        """
        checked = {**self.RULES, **self.SLOT_IMAGE_RULES} if for_slot_image else self.RULES
        # Of a null inside a structured fact, Puppet makes an empty string.
        missing = [key for key in checked if self._values.get(key) in (None, "")]
        wrong = {key: self._problems(key, rule) for key, rule in checked.items() if key not in missing}
        problems = [f"it has no {key}" for key in missing] + [each for found in wrong.values() for each in found]
        if problems:
            needed_for_image = [key for key in self.SLOT_IMAGE_RULES if key in missing or wrong.get(key)]
            raise IHRunnerdHostSettingsError(
                f"{'This host makes its slots itself. ' if needed_for_image else ''}The settings file {self._path} is "
                f"wrong, and nothing was set up: {'; '.join(problems)}."
            )

    def check_for_look(self) -> None:
        """
        Check what every host needs, if a look at this one isn't possible: what else it needs can't be told then.

        :raises IHRunnerdHostSettingsError: If a key is missing or wrong that the look needs. The message names all that
            are, of those that every host needs.
        """
        if any(self.RULES[key].problems(key, self._values.get(key)) for key in self.LOOK_KEYS):
            self.check()

    @classmethod
    def load(cls, path: str) -> "HostSettings":
        """
        :param path: The settings file.
        :type path: str
        :return: Its settings.
        :rtype: HostSettings
        :raises IHRunnerdHostSettingsError: If it can't be read, or isn't one JSON object.
        """
        try:
            content = HostFiles.read(path, cls.BYTES)
        except (IHRunnerdHostFileError, OSError, ValueError) as err:
            # ValueError: a null character in the path.
            raise IHRunnerdHostSettingsError(f"The settings file {path} can't be read: {err}.") from err
        try:
            values = json.loads(content.decode("utf-8"), parse_constant=cls._refuse)
        except RecursionError as err:
            raise IHRunnerdHostSettingsError(f"The settings file {path} is nested too deep.") from err
        except ValueError as err:
            raise IHRunnerdHostSettingsError(f"The settings file {path} isn't JSON: {err}.") from err
        # First: a message can't show such a value. Python 3.14 reads one that earlier versions refuse.
        if cls._is_deeper_than(values, cls.LEVELS):
            raise IHRunnerdHostSettingsError(f"The settings file {path} is nested too deep.")
        if not isinstance(values, dict):
            raise IHRunnerdHostSettingsError(f"The settings file {path} must have one JSON object, not {values!r:.60}.")
        return cls(values, path)

    # --- Private methods ---

    @staticmethod
    def _is_deeper_than(value: Any, levels: int) -> bool:
        """
        :param value: A value that was read from JSON.
        :type value: Any
        :param levels: A number of levels.
        :type levels: int
        :return: Whether it has more levels of lists and objects.
        :rtype: bool
        """
        layer: Iterable[Any] = [value]
        for _ in range(levels):
            nested = [each for each in layer if isinstance(each, (dict, list))]
            layer = [inner for each in nested for inner in (each.values() if isinstance(each, dict) else each)]
        return any(isinstance(each, (dict, list)) for each in layer)

    def _problems(self, key: str, rule: Rule) -> List[str]:
        """
        :param key: The key of a setting that isn't missing.
        :type key: str
        :param rule: What it has to be.
        :type rule: Rule
        :return: What is wrong with it. If that is a lot, the first :attr:`NAMED` problems, and how many there are more.
        :rtype: list
        """
        value = self._values[key]
        problems = rule.problems(key, value)
        if len(problems) > self.NAMED:
            return [*problems[: self.NAMED], f"{len(problems) - self.NAMED} more in {key}"]
        if key in self.NAME_KEYS and not problems:
            slots = self._values.get("slots")
            # Without a number, that of one slot: then the name is too long in any case.
            last = 1 if self.RULES["slots"].problems("slots", slots) else slots
            longest = max(0, self.RUNNER_NAME_LENGTH - len(f"-{last}-") - self.RUNNER_SUFFIX_DIGITS)
            if len(value) > longest:
                return [f"{key} must have {longest} characters at most for this number of slots, not {len(value)}"]
        return problems

    @staticmethod
    def _refuse(constant: str) -> NoReturn:
        """
        :param constant: NaN, Infinity or -Infinity, which Python takes for JSON.
        :type constant: str
        :raises ValueError: Always.
        """
        raise ValueError(f"{constant} is no value")
