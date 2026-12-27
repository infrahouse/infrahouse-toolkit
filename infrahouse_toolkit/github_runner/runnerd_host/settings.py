"""
What a runnerd host is to be: the settings file of ``ih-github runnerd-host``.
"""

import json
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, Mapping, NoReturn, Tuple

from infrahouse_toolkit.github_runner.exceptions import (
    IHRunnerdHostFileError,
    IHRunnerdHostSettingsError,
)
from infrahouse_toolkit.github_runner.runnerd_host.files import HostFiles


@dataclass(frozen=True)
class Rule:
    """
    What a setting has to be.
    """

    #: It in words, for "slots must be ...".
    words: str
    #: Whether a value is one.
    holds: Callable[[Any], bool]

    # --- Public methods ---

    @classmethod
    def list_of(cls, item: "Rule", words: str, least: int = 0) -> "Rule":
        """
        :param item: What each item has to be.
        :type item: Rule
        :param words: The rule in words.
        :type words: str
        :param least: How many items there must be at least.
        :type least: int
        :return: The rule of such a list.
        :rtype: Rule
        """
        return cls(words, lambda value: isinstance(value, list) and len(value) >= least and all(map(item.holds, value)))

    @classmethod
    def pattern(cls, pattern: str, words: str) -> "Rule":
        """
        :param pattern: The regular expression that has to match the whole string.
        :type pattern: str
        :param words: The rule in words.
        :type words: str
        :return: The rule of such a string.
        :rtype: Rule
        """
        return cls(words, lambda value: isinstance(value, str) and re.fullmatch(pattern, value) is not None)


#: A string for a config of runnerd's. runnerd checks what is in it.
TEXT = Rule(
    "a string of printable characters", lambda value: isinstance(value, str) and value.isprintable() and value != ""
)
#: JSON's true is a number in Python.
NUMBER = Rule(
    "a whole number, 1 or more", lambda value: isinstance(value, int) and not isinstance(value, bool) and value >= 1
)
#: As runnerd has it for its ``host`` and ``runner_prefix``.
NAME = Rule.pattern(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", "a name: letters, digits, '.', '_' and '-', 64 at most")
#: The region and the bucket are options of ``ih-github runner-slot-image``, which has the same patterns.
REGION = Rule.pattern(r"[a-z]{2}(?:-[a-z]+)+-[0-9]{1,2}", "an AWS region's name, such as us-west-1")
BUCKET = Rule.pattern(
    r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", "a bucket's name: 3 to 63 lowercase letters, digits, '.' and '-'"
)
COMMIT = Rule.pattern(r"[0-9a-f]{40}", "a commit's full SHA, 40 lowercase hex digits")
PATH = Rule.pattern(r"/[!-~]+", "an absolute path, without spaces")
#: The components of a repository, of which there is at least one.
COMPONENTS = Rule.list_of(TEXT, "a list of one or more strings of printable characters", least=1)
#: The six keys that runnerd wants of a repository, and what it has under each. It checks what is in them, and whether
#: there are more.
REPOSITORY = Rule(
    "a repository",
    lambda value: isinstance(value, dict)
    and all(TEXT.holds(value.get(key)) for key in ("name", "url", "suite", "key_url", "key_fingerprint"))
    and COMPONENTS.holds(value.get("components")),
)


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
        "github_org_name": TEXT,
        "github_app_id": NUMBER,
        "github_app_kms_key_arn": TEXT,
        "labels": Rule.list_of(TEXT, "a list of one or more strings of printable characters", least=1),
        "slots": NUMBER,
        "slot_vcpus": NUMBER,
        "slot_memory_gb": NUMBER,
        "aws_region": REGION,
        "slot_host": NAME,
        "runner_prefix": NAME,
        "runnerd_commit": COMMIT,
        "terminating_marker": PATH,
    }
    #: Those that a look at the host needs.
    LOOK_KEYS = ("slots", "slot_host", "terminating_marker")
    #: What a host needs whose slots come from the slot image. These are keys of the fact too. An image that ships its
    #: slots comes with a fact that may not have them.
    SLOT_IMAGE_RULES: Dict[str, Rule] = {
        "slot_disk_gb": NUMBER,
        "slot_image_bucket": BUCKET,
        "packages": Rule.list_of(TEXT, "a list of strings of printable characters"),
        "apt_repositories": Rule.list_of(
            REPOSITORY,
            "a list of objects, each with name, url, suite, key_url and key_fingerprint, which are strings, and "
            "components, a list of one or more strings",
        ),
        "prepull_images": Rule.list_of(TEXT, "a list of strings of printable characters"),
    }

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
        rules = {**self.RULES, **self.SLOT_IMAGE_RULES} if for_slot_image else self.RULES
        # Of a null inside a structured fact, Puppet makes an empty string.
        missing = [key for key in rules if self._values.get(key) in (None, "")]
        wrong = {key: rule for key, rule in rules.items() if key not in missing and not rule.holds(self._values[key])}
        problems = [f"it has no {key}" for key in missing]
        problems += [f"{key} must be {rule.words}, not {self._shown(self._values[key])}" for key, rule in wrong.items()]
        if problems:
            why = "This host makes its slots itself. " if {*missing, *wrong} & {*self.SLOT_IMAGE_RULES} else ""
            raise IHRunnerdHostSettingsError(
                f"{why}The settings file {self._path} is wrong, and nothing was changed: {'; '.join(problems)}."
            )

    def check_for_look(self) -> None:
        """
        Check what every host needs, if a look at this one isn't possible: what else it needs can't be told then.

        :raises IHRunnerdHostSettingsError: If a key is missing or wrong that the look needs. The message names all that
            are, of those that every host needs.
        """
        if not all(self.RULES[key].holds(self._values.get(key)) for key in self.LOOK_KEYS):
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

    @staticmethod
    def _refuse(constant: str) -> NoReturn:
        """
        :param constant: NaN, Infinity or -Infinity, which Python takes for JSON.
        :type constant: str
        :raises ValueError: Always.
        """
        raise ValueError(f"{constant} is no value")

    @staticmethod
    def _shown(value: Any) -> str:
        """
        :param value: A wrong value.
        :type value: Any
        :return: It as JSON, for a message. A long one is cut.
        :rtype: str
        """
        shown = json.dumps(value)
        return shown if len(shown) <= 60 else f"{shown[:60]}..."
