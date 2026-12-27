"""
What the values in a runnerd host's settings have to be.

What runnerd and the toolkit's own commands get from the settings has to match what they take: they would refuse
anything else once the host has been set up halfway, or once runnerd runs.
"""

import json
import re
from typing import Any, Callable, Dict, List, Set


class Rule:  # pylint: disable=too-few-public-methods
    """
    What a value has to be.

    :param words: It in words, for "slots must be ...".
    :type words: str
    :param holds: Whether a value is one.
    :type holds: Callable
    """

    def __init__(self, words: str, holds: Callable[[Any], bool]) -> None:
        self.words = words
        self._holds = holds

    # --- Public methods ---

    def problems(self, name: str, value: Any) -> List[str]:
        """
        :param name: Where the value is in the settings, such as ``packages[0]``.
        :type name: str
        :param value: The value.
        :type value: Any
        :return: What is wrong with it, for a message: each a clause that names the place. None if it is right.
        :rtype: list
        """
        return [] if self._holds(value) else [f"{name} must be {self.words}, not {self._shown(value)}"]

    # --- Private methods ---

    @staticmethod
    def _shown(value: Any) -> str:
        """
        :param value: A value that was read from JSON.
        :type value: Any
        :return: It as JSON, for a message. A long one is cut.
        :rtype: str
        """
        shown = json.dumps(value)
        return shown if len(shown) <= 60 else f"{shown[:60]}..."


class ListRule(Rule):  # pylint: disable=too-few-public-methods
    """
    A list, and what each of its items has to be.

    :param words: The list in words.
    :type words: str
    :param item: What each item has to be.
    :type item: Rule
    :param least: How many items there must be at least.
    :type least: int
    """

    def __init__(self, words: str, item: Rule, least: int = 0) -> None:
        super().__init__(words, lambda value: isinstance(value, list) and len(value) >= least)
        self._item = item

    # --- Public methods ---

    def problems(self, name: str, value: Any) -> List[str]:
        """
        :param name: Where the list is.
        :type name: str
        :param value: The list.
        :type value: Any
        :return: What is wrong with it, or with its items. They are counted from 0.
        :rtype: list
        """
        return super().problems(name, value) or [
            problem for number, item in enumerate(value) for problem in self._item.problems(f"{name}[{number}]", item)
        ]


class PatternRule(Rule):  # pylint: disable=too-few-public-methods
    """
    A string that a regular expression matches as a whole.

    :param pattern: The regular expression.
    :type pattern: str
    :param words: The string in words.
    :type words: str
    :param longest: How many characters it may have.
    :type longest: int
    """

    def __init__(self, pattern: str, words: str, longest: int = 2048) -> None:
        super().__init__(
            words,
            lambda value: isinstance(value, str) and len(value) <= longest and re.fullmatch(pattern, value) is not None,
        )
        self.pattern = pattern


class RepositoriesRule(ListRule):  # pylint: disable=too-few-public-methods
    """
    apt repositories, as runnerd takes them: each an object with these keys and no other, and with a name of its own.

    :param words: The list in words.
    :type words: str
    :param fields: What a repository has: its keys, and what is under each.
    :type fields: dict
    """

    def __init__(self, words: str, fields: Dict[str, Rule]) -> None:
        super().__init__(words, Rule(f"an object with {', '.join(fields)}", lambda value: isinstance(value, dict)))
        self._fields = fields

    # --- Public methods ---

    def problems(self, name: str, value: Any) -> List[str]:
        """
        :param name: Where the list is.
        :type name: str
        :param value: The list.
        :type value: Any
        :return: What is wrong with it, or with its repositories. They are counted from 0.
        :rtype: list
        """
        problems = super().problems(name, value)
        if problems:
            return problems
        names: Set[str] = set()
        for number, repository in enumerate(value):
            place = f"{name}[{number}]"
            for key, rule in self._fields.items():
                if repository.get(key) is None:
                    problems.append(f"{place} has no {key}")
                else:
                    problems += rule.problems(f"{place}.{key}", repository[key])
            problems += [
                f"{place} has the key {self._shown(key)}, which runnerd doesn't take"
                for key in repository
                if key not in self._fields
            ]
            given = repository.get("name")
            if isinstance(given, str):
                if given in names:
                    problems.append(f"{place} has the name of another one, {self._shown(given)}")
                names.add(given)
        return problems


#: A string for a config of runnerd's, which passes it on as it is.
TEXT = Rule(
    "a string of printable characters", lambda value: isinstance(value, str) and value.isprintable() and value != ""
)
#: JSON's true is a number in Python.
NUMBER = Rule(
    "a whole number, 1 or more", lambda value: isinstance(value, int) and not isinstance(value, bool) and value >= 1
)
COMMIT = PatternRule(r"[0-9a-f]{40}", "a commit's full SHA, 40 lowercase hex digits")
PATH = PatternRule(r"/[!-~]+", "an absolute path, without spaces")

# --- What becomes an option of `ih-github runner-slot-image` or `runner-app-token`: with their patterns ---

BUCKET = PatternRule(
    r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", "a bucket's name: 3 to 63 lowercase letters, digits, '.' and '-'"
)
KMS_KEY = PatternRule(
    r"arn:aws:kms:[a-z]{2}-[a-z]+-[0-9]{1,2}:[0-9]{12}:"
    r"(?:key/(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|mrk-[0-9a-f]{32})|alias/[A-Za-z0-9/_-]{1,250})",
    "the ARN of a KMS key, or of a key's alias",
)
ORGANIZATION = PatternRule(
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?",
    "an organization's name: 39 letters, digits and '-' at most, and neither the first nor the last is '-'",
)
REGION = PatternRule(r"[a-z]{2}(?:-[a-z]+)+-[0-9]{1,2}", "an AWS region's name, such as us-west-1")

# --- What becomes a name. How long it may be depends on the number of slots: see HostSettings ---

#: As runnerd has it for its ``runner_prefix``.
RUNNER_NAME = PatternRule(
    r"[A-Za-z0-9][A-Za-z0-9._-]*", "a name: letters, digits, '.', '_' and '-', the first a letter or a digit"
)
#: runnerd has the same for its ``host``. Multipass, which gets a VM's name that begins with it, takes less.
VM_NAME = PatternRule(r"[A-Za-z][A-Za-z0-9-]*", "a name for VMs: letters, digits and '-', the first a letter")

# --- The contents of the slots, as runnerd 57a05bfb takes them (its CONTENTS_* patterns) ---

IMAGE = PatternRule(
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*(?::[0-9]+)?/)?"
    r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*"
    r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?(?:@sha256:[0-9a-f]{64})?",
    "a Docker image, such as postgres:18, 255 characters at most",
    longest=255,
)
PACKAGE = PatternRule(
    r"[a-z0-9][a-z0-9+.-]*[a-z0-9+.]",
    "a Debian package's name: two or more lowercase letters, digits, '+', '-' and '.', the first a letter or a digit,"
    " the last no '-'",
)
URL = PatternRule(
    r"https://[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~+/-]*)?",
    "an https URL: a host, a port if need be, and a path of letters, digits and ._~+/-",
)
WORD = PatternRule(
    r"[A-Za-z0-9][A-Za-z0-9._-]*", "a word: letters, digits, '.', '_' and '-', the first a letter or a digit"
)
REPOSITORIES = RepositoriesRule(
    "a list of objects",
    {
        "name": PatternRule(
            r"[a-z0-9][a-z0-9-]{0,62}",
            "a name: 63 lowercase letters, digits and '-' at most, the first a letter or a digit",
        ),
        "url": URL,
        "suite": WORD,
        "components": ListRule("a list of one or more strings", WORD, least=1),
        "key_url": URL,
        "key_fingerprint": PatternRule(
            r"[0-9A-Fa-f]{40}|[0-9A-Fa-f]{64}", "a key's full fingerprint: 40 or 64 hex digits, without spaces"
        ),
    },
)
