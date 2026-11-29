"""
Plan fixtures: what ``terraform plan`` and ``terraform show -json`` printed for real plans. See README.md.
"""

import json
from os import listdir
from os import path as osp
from typing import Any, Iterator, List

FIXTURES_DIR = osp.dirname(osp.realpath(__file__))

# Every scenario, a directory with a plan/ configuration.
SCENARIOS = sorted(name for name in listdir(FIXTURES_DIR) if osp.isdir(osp.join(FIXTURES_DIR, name, "plan")))

# The sensitive variable of the replace scenario.
CANARY = "ih-plan-canary-3c9e7a1f"


class PlanFixture:
    """
    One scenario's plan, as Terraform printed it.

    :param scenario: The scenario's directory name, e.g. ``issue-250``.
    """

    def __init__(self, scenario: str):
        self._dir = osp.join(FIXTURES_DIR, scenario)

    @property
    def document(self) -> dict:
        """The JSON plan, decoded."""
        return json.loads(self.json_text)

    @property
    def json_text(self) -> str:
        """What ``terraform show -json`` printed."""
        return self._read("plan.json")

    @property
    def sensitive_values(self) -> List[str]:
        """
        The plan's sensitive strings, which the JSON plan holds in plaintext: the values of sensitive variables,
        and every string that ``before_sensitive`` or ``after_sensitive`` marks in a resource change.
        """
        document = self.document
        values = [
            document["variables"][name]["value"]
            for name, declaration in document["configuration"]["root_module"].get("variables", {}).items()
            if declaration.get("sensitive")
        ]
        for resource_change in document.get("resource_changes", []):
            change = resource_change["change"]
            for side in ("before", "after"):
                values.extend(self._marked(change.get(side), change.get(f"{side}_sensitive")))
        return sorted({value for value in values if isinstance(value, str) and value})

    @property
    def stdout(self) -> str:
        """What ``terraform plan`` printed."""
        return self._read("plan.stdout")

    @property
    def terraform_version(self) -> str:
        """The version of Terraform that regenerate.sh recorded."""
        with open(osp.join(FIXTURES_DIR, "TERRAFORM_VERSION"), encoding="utf-8") as version:
            return version.read().strip()

    @classmethod
    def _marked(cls, value: Any, mask: Any) -> Iterator[Any]:
        """Yield the leaves of ``value`` that ``mask``, a ``*_sensitive`` structure, marks."""
        if mask is True:
            yield from cls._leaves(value)
        elif isinstance(mask, dict) and isinstance(value, dict):
            for key, key_mask in mask.items():
                yield from cls._marked(value.get(key), key_mask)
        elif isinstance(mask, list) and isinstance(value, list):
            for item, item_mask in zip(value, mask):
                yield from cls._marked(item, item_mask)

    @classmethod
    def _leaves(cls, value: Any) -> Iterator[Any]:
        if isinstance(value, dict):
            for item in value.values():
                yield from cls._leaves(item)
        elif isinstance(value, list):
            for item in value:
                yield from cls._leaves(item)
        else:
            yield value

    def _read(self, name: str) -> str:
        with open(osp.join(self._dir, name), encoding="utf-8") as fixture:
            return fixture.read()
