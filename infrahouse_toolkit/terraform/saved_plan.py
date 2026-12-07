"""
:py:class:`SavedPlan`, whether a plan that ``terraform plan -out`` saved has changes.

``terraform show -json`` prints the plan with every value in plaintext, the sensitive ones too. :py:class:`SavedPlan`
reads one field of it, ``applyable``, and keeps nothing else: no value of the plan reaches stdout, stderr, a log or an
error message.
"""

import json
import os
import shutil
from subprocess import run
from typing import Any

from infrahouse_toolkit import DEFAULT_OPEN_ENCODING
from infrahouse_toolkit.terraform.exceptions import IHPlanError


class SavedPlan:
    """
    A plan file that ``terraform plan -out`` wrote, read with ``terraform show -json``.

    terraform show needs the providers that terraform init installed for the plan, so it runs in the current
    directory, which must be the one where terraform plan made the plan.

    :param plan_file: The plan file.
    """

    # hashicorp/setup-terraform's wrapper, installed unless a workflow sets terraform_wrapper: false. It moves
    # terraform to terraform-bin, in the directory it exports as TERRAFORM_CLI_PATH, and installs itself as terraform.
    # It stores what terraform printed as step outputs, which step debug logging prints: for terraform show -json,
    # every value of the plan. setup-terraform exports TERRAFORM_CLI_PATH only when it installs the wrapper.
    WRAPPER_DIRECTORY_VARIABLE = "TERRAFORM_CLI_PATH"
    WRAPPED_TERRAFORM = "terraform-bin"

    def __init__(self, plan_file: str):
        self._plan_file = plan_file

    # --- Public properties ---

    @property
    def has_changes(self) -> bool:
        """
        Whether applying the plan would change anything: the JSON plan's ``applyable``, which Terraform writes since
        1.8. It runs terraform show each time.

        :raise IHPlanError: If terraform can't be run, terraform show fails, or what it prints has no ``applyable``
            that is true or false. The error repeats nothing that terraform show printed on stdout.
        """
        document = self._show_json()
        if not isinstance(document, dict):
            raise IHPlanError(f"terraform show -json {self._plan_file} printed JSON that isn't a JSON object.")
        if "applyable" not in document:
            raise IHPlanError(
                f"The JSON plan of {self._plan_file} has no applyable field, so it can't tell whether the plan has"
                " changes. Terraform writes it since 1.8. Is the file a plan? terraform show -json of a state has none."
            )
        if not isinstance(document["applyable"], bool):
            raise IHPlanError(f"The JSON plan of {self._plan_file} has an applyable that isn't true or false.")
        return document["applyable"]

    @property
    def terraform(self) -> str:
        """
        The path of the terraform to run: terraform-bin in TERRAFORM_CLI_PATH when setup-terraform's wrapper is
        installed, else terraform on PATH.

        :raise IHPlanError: If TERRAFORM_CLI_PATH is set but holds no executable terraform-bin, or, without it,
            terraform isn't on PATH.
        """
        if self.WRAPPER_DIRECTORY_VARIABLE in os.environ:
            wrapper_directory = os.environ[self.WRAPPER_DIRECTORY_VARIABLE]
            terraform_bin = shutil.which(self.WRAPPED_TERRAFORM, path=wrapper_directory)
            if terraform_bin is None:
                # terraform on PATH is then likely the wrapper, which would store the plan in step outputs.
                raise IHPlanError(
                    f"{self.WRAPPER_DIRECTORY_VARIABLE} is {wrapper_directory}, which setup-terraform sets when it"
                    f" installs its wrapper as terraform, but it holds no {self.WRAPPED_TERRAFORM}. terraform isn't"
                    " run: the wrapper would store the plan, sensitive values included, as a step output."
                )
            return terraform_bin

        terraform = shutil.which("terraform")
        if terraform is None:
            raise IHPlanError("terraform isn't on PATH. Install the Terraform version that made the plan.")
        return terraform

    # --- Private methods ---

    def _show_json(self) -> Any:
        """
        Run terraform show -json on the plan file, and decode what it printed.

        :return: The decoded JSON.
        :raise IHPlanError: If terraform show fails, or prints something that isn't JSON. The error has terraform's
            stderr, never its stdout.
        """
        command = [self.terraform, "show", "-json", "-no-color", self._plan_file]
        result = run(command, capture_output=True, check=False, encoding=DEFAULT_OPEN_ENCODING)
        if result.returncode != 0:
            # stderr has terraform's error. stdout isn't shown: if it has anything, it's the plan.
            raise IHPlanError(
                f"Can't read the plan {self._plan_file}: {' '.join(command)} exited with {result.returncode}."
                " Run it in the directory where terraform plan made the plan, after terraform init."
                f" terraform said: {result.stderr.strip()}"
            )

        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as err:
            # The error says where decoding failed. from None: the exception holds the whole text in err.doc.
            raise IHPlanError(
                f"{' '.join(command)} didn't print a JSON document: {err.msg}, at line {err.lineno} column {err.colno}."
            ) from None
