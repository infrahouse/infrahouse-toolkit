"""
:py:class:`TFJSONPlan`, a Terraform plan as ``terraform show -json`` prints it.

A JSON plan holds the planned values in plaintext, the sensitive ones too: the values of variables, and each
resource change's ``before`` and ``after``. :py:class:`TFJSONPlan` reads none of them. It reads the format version,
whether the plan errored, and for each resource change its address, its mode, its actions, whether it imports the
resource, and the key of a deposed object. It keeps only addresses and deposed keys, so no value of the plan can reach
a comment, a log or an error message.
"""

import json
import os
import re
from logging import getLogger
from os import path as osp
from subprocess import run
from typing import Dict, List, NamedTuple, Tuple

from infrahouse_toolkit import DEFAULT_OPEN_ENCODING
from infrahouse_toolkit.terraform.exceptions import IHPlanError
from infrahouse_toolkit.terraform.status import RunResult, decolor

LOG = getLogger()


class ResourceChange(NamedTuple):
    """The parts of a resource change that the summary of a plan needs."""

    address: str
    mode: str
    actions: Tuple[str, ...]
    importing: bool
    # The deposed key of a deposed object, "" for a current object.
    deposed: str


class TFJSONPlan:
    """
    The counts and the affected resources of a plan, as Terraform's Plan line counts them, from the JSON plan.

    :param document: The JSON plan, decoded.
    :raise IHPlanError: If the document isn't a plan that this class can interpret.
    """

    # The variables of GitHub Actions' file commands: a step writes to the files they name, and the runner reads the
    # files after the step. hashicorp/setup-terraform installs a wrapper around terraform, unless the workflow sets
    # terraform_wrapper: false, that writes what terraform printed to $GITHUB_OUTPUT. For terraform show -json, that's
    # every value of the plan, in a file on the runner and in the step's outputs. Without the variable, the wrapper
    # prints the outputs to its stdout as workflow commands, which from_text() skips.
    GITHUB_FILE_COMMANDS = ("GITHUB_ENV", "GITHUB_OUTPUT", "GITHUB_PATH", "GITHUB_STATE", "GITHUB_STEP_SUMMARY")
    # The major version of the JSON plan format that this class reads. Terraform 0.12 to 1.16 print 1.x.
    FORMAT_MAJOR = 1

    # How Terraform's Plan line counts each list of actions (internal/command/jsonformat/plan.go): "to add" counts
    # creates and replacements, "to destroy" counts deletes and replacements but not forgets, which leave the object
    # alone; reads and no-ops count nothing. Terraform doesn't count forgets in the Plan line; OpenTofu's "N to forget"
    # counts ["forget"] and ["forget", "create"].
    _COUNTED_AS = {
        ("no-op",): (),
        ("read",): (),
        ("create",): ("add",),
        ("update",): ("change",),
        ("delete",): ("destroy",),
        ("delete", "create"): ("add", "destroy"),
        ("create", "delete"): ("add", "destroy"),
        ("forget",): ("forget",),
        ("forget", "create"): ("add", "forget"),
        ("create", "forget"): ("add", "forget"),
    }
    # The modes of a resource change in Terraform's JSON plan.
    _MODES = ("managed", "data")
    _RE_FORMAT_VERSION = re.compile(r"\d+(\.\d+)*")
    # What an action or a mode looks like. One that doesn't isn't repeated in an error.
    _RE_NAME = re.compile(r"[a-z][a-z_-]*")
    # A deposed key, such as 0badc0de: Terraform makes them of hex digits.
    _RE_DEPOSED_KEY = re.compile(r"[0-9A-Za-z]+")

    def __init__(self, document: dict):
        self._affected = self._affected_resources(document)

    # --- Public properties ---

    @property
    def counts(self) -> RunResult:
        """How many resources the plan imports, adds, changes, destroys and forgets."""
        return RunResult(**{action: len(addresses) for action, addresses in self._affected.items()})

    @property
    def resources(self) -> RunResult:
        """
        The addresses of the resources the plan imports, adds, changes, destroys and forgets. A resource is in every
        list its actions count in: a replaced resource is in add and destroy, an imported and updated one in import_
        and change. A deposed object is listed as ``<address> (deposed object <key>)``, as Terraform's header names
        it.
        """
        return RunResult(**{action: list(addresses) for action, addresses in self._affected.items()})

    # --- Public methods ---

    @classmethod
    def from_plan_file(cls, plan_file: str) -> "TFJSONPlan":
        """
        Run ``terraform show -json`` on a plan file, in the current directory, and read what it prints.

        terraform show needs the providers of the plan, so the current directory must be the one the plan was made
        in, initialized. What terraform show prints stays in memory.

        :param plan_file: The file that ``terraform plan -out`` wrote.
        :raise IHPlanError: If the file doesn't exist, terraform show fails, or its output isn't a plan this class
            can interpret.
        """
        if not osp.isfile(plan_file):
            raise IHPlanError(f"The plan file {plan_file} doesn't exist. terraform plan -out={plan_file} writes it.")

        cmd = ["terraform", "show", "-json", "-no-color", plan_file]
        LOG.info("Executing: %s", " ".join(cmd))
        try:
            result = run(
                cmd,
                capture_output=True,
                check=False,
                encoding=DEFAULT_OPEN_ENCODING,
                env={name: value for name, value in os.environ.items() if name not in cls.GITHUB_FILE_COMMANDS},
            )
        except FileNotFoundError as err:
            raise IHPlanError("Can't run terraform show: terraform isn't on PATH.") from err

        if result.returncode != 0:
            # stderr has terraform's error. stdout isn't shown: if it has anything, it's the plan.
            raise IHPlanError(f"{' '.join(cmd)} exited with {result.returncode}: {decolor(result.stderr).strip()}")

        return cls.from_text(result.stdout)

    @classmethod
    def from_text(cls, text: str) -> "TFJSONPlan":
        """
        Read what ``terraform show -json`` printed.

        Lines that start with ``::`` are GitHub Actions' workflow commands, which a wrapper around terraform can print
        after the plan (see :py:attr:`GITHUB_FILE_COMMANDS`). They're skipped.

        :param text: What terraform show -json printed.
        :raise IHPlanError: If the text isn't a plan this class can interpret. The error doesn't repeat the text.
        """
        document_lines = [line for line in text.splitlines() if not line.startswith("::")]
        if not "".join(document_lines).strip():
            raise IHPlanError("terraform show -json printed nothing.")

        try:
            document = json.loads("\n".join(document_lines))
        except json.JSONDecodeError as err:
            # The error says where decoding failed; the text it failed on is left out, along with the exception.
            raise IHPlanError(
                f"terraform show -json didn't print a JSON document: {err.msg},"
                f" at line {err.lineno} column {err.colno}."
            ) from None

        return cls(document)

    # --- Private methods ---

    @classmethod
    def _affected_resources(cls, document: dict) -> Dict[str, List[str]]:
        """Interpret the document, and return the addresses of the affected resources by RunResult field."""
        if not isinstance(document, dict):
            raise IHPlanError("The JSON plan isn't a JSON object.")
        cls._check_format_version(document.get("format_version"))
        # Terraform 1.4 and later always write errored; an earlier one doesn't.
        errored = document.get("errored", False)
        if not isinstance(errored, bool):
            raise IHPlanError("The JSON plan's errored isn't true or false, so it can't tell if the plan is complete.")
        if errored:
            raise IHPlanError(
                "The plan errored: Terraform stopped planning partway, so its resource changes are incomplete."
            )

        affected = {action: [] for action in RunResult._fields}
        for index, item in enumerate(cls._resource_changes(document)):
            change = cls._resource_change(index, item)
            if change.actions not in cls._COUNTED_AS:
                raise IHPlanError(
                    f"{change.address} has the actions {list(change.actions)}, which this version of ih-plan doesn't"
                    " know how to count."
                )
            if change.actions == ("delete",) and change.mode == "data":
                # Terraform neither shows nor counts a data source that it removes from the state.
                continue

            # Terraform's header for a deposed object, and the key tells apart two deposed objects at one address.
            address = f"{change.address} (deposed object {change.deposed})" if change.deposed else change.address
            if change.importing:
                affected["import_"].append(address)
            for action in cls._COUNTED_AS[change.actions]:
                affected[action].append(address)

        return affected

    @classmethod
    def _check_format_version(cls, format_version) -> None:
        if not isinstance(format_version, str) or not cls._RE_FORMAT_VERSION.fullmatch(format_version):
            raise IHPlanError(
                "The JSON plan has no format_version. Is it what terraform show -json printed for a plan file?"
            )
        if int(format_version.split(".")[0]) != cls.FORMAT_MAJOR:
            raise IHPlanError(
                f"The JSON plan has format_version {format_version}, and this version of ih-plan reads"
                f" {cls.FORMAT_MAJOR}.x."
            )

    @classmethod
    def _resource_change(cls, index: int, item) -> ResourceChange:
        """
        The parts of ``resource_changes[index]`` that matter, checked. Errors name the change by its address, and
        repeat an action, a mode or a deposed key only if it looks like one.
        """
        if not isinstance(item, dict) or not isinstance(item.get("address"), str) or not item["address"]:
            raise IHPlanError(f"resource_changes[{index}] has no address.")

        name = f"{item['address']} (resource_changes[{index}])"
        change = item.get("change")
        actions = change.get("actions") if isinstance(change, dict) else None
        if not isinstance(actions, list) or not actions or not all(isinstance(action, str) for action in actions):
            raise IHPlanError(f"{name} has no actions.")
        if not all(cls._RE_NAME.fullmatch(action) for action in actions):
            raise IHPlanError(f"{name} has actions that aren't action names.")

        mode = item.get("mode")
        if not isinstance(mode, str) or not mode:
            raise IHPlanError(f"{name} has no mode.")
        if mode not in cls._MODES:
            raise IHPlanError(
                f"{name} has the mode {mode}, which this version of ih-plan doesn't know."
                if cls._RE_NAME.fullmatch(mode)
                else f"{name} has a mode that isn't one this version of ih-plan knows."
            )

        deposed = item.get("deposed", "")
        if not isinstance(deposed, str) or (deposed and not cls._RE_DEPOSED_KEY.fullmatch(deposed)):
            raise IHPlanError(f"{name} has a deposed key that isn't one.")

        return ResourceChange(
            address=item["address"],
            mode=mode,
            actions=tuple(actions),
            importing=change.get("importing") is not None,
            deposed=deposed,
        )

    @staticmethod
    def _resource_changes(document: dict) -> list:
        if "resource_changes" not in document:
            # Terraform leaves resource_changes out of a plan whose configuration and state have no resources (the
            # field is omitempty). Such a plan still has planned_values, with an empty root module; what terraform
            # show -json prints for a state has no planned_values.
            planned_values = document.get("planned_values")
            root_module = planned_values.get("root_module") if isinstance(planned_values, dict) else None
            if (
                isinstance(root_module, dict)
                and not root_module.get("resources")
                and not root_module.get("child_modules")
            ):
                return []
            raise IHPlanError(
                "The JSON plan has no resource_changes. Is it what terraform show -json printed for a plan file?"
            )

        if not isinstance(document["resource_changes"], list):
            raise IHPlanError("The JSON plan's resource_changes isn't a list.")
        return document["resource_changes"]
