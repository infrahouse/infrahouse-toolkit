"""
ih-plan has-changes tests.

They run the command with fake terraform binaries: shell scripts that print a JSON plan they were given, and record
how they ran. No test makes a real plan. The fake plans hold :py:data:`SECRET` where a real plan holds sensitive
values, and :py:meth:`HasChanges.run` checks, in every test, that it is in nothing the command printed or logged.
"""

import inspect
import json
import logging
import os
from pathlib import Path
from typing import List

import pytest
from click.testing import CliRunner, Result

from infrahouse_toolkit.cli.ih_plan import ih_plan

# A sensitive value of the fake plans: a variable's value and a resource's planned value, as in a real JSON plan.
SECRET = "s3cr3t-db-PASSWORD-7f3a9c"
PLAN_FILE = "tf.plan"
# The arguments has-changes runs terraform with.
SHOW_ARGUMENTS = f"show -json -no-color {PLAN_FILE}"
# What terraform 1.16 prints on stderr for a file that isn't a plan.
UNREADABLE_PLAN_ERROR = "Error: Failed to read the given file as a state or plan file"


def plan_document(**fields) -> dict:
    """
    A JSON plan as ``terraform show -json`` prints it, cut down, without ``applyable`` unless it's given.

    :param fields: Fields to add or replace, such as ``applyable=True``.
    """
    document = {
        "format_version": "1.2",
        "terraform_version": "1.16.4",
        "variables": {"db_password": {"value": SECRET}},
        "planned_values": {
            "root_module": {
                "resources": [
                    {
                        "address": "terraform_data.db",
                        "mode": "managed",
                        "type": "terraform_data",
                        "name": "db",
                        "values": {"input": SECRET},
                        "sensitive_values": {"input": True},
                    }
                ]
            }
        },
        "resource_changes": [
            {
                "address": "terraform_data.db",
                "mode": "managed",
                "type": "terraform_data",
                "name": "db",
                "change": {
                    "actions": ["create"],
                    "before": None,
                    "after": {"input": SECRET},
                    "after_sensitive": {"input": True},
                },
            }
        ],
        "complete": True,
        "errored": False,
    }
    document.update(fields)
    return document


class FakeTerraform:
    """
    An executable that stands in for terraform: it records its arguments, prints what it was given on stdout and
    stderr, and exits with the given code.

    :param directory: The directory to create it in.
    :param name: Its file name: terraform, or terraform-bin as setup-terraform's wrapper renames the real binary.
    :param stdout: What it prints on stdout.
    :param stderr: What it prints on stderr.
    :param exit_code: The code it exits with.
    """

    def __init__(self, directory: Path, name: str, stdout: str = "", stderr: str = "", exit_code: int = 0):
        self._calls = directory / f"{name}.calls"
        (directory / f"{name}.stdout").write_text(stdout)
        (directory / f"{name}.stderr").write_text(stderr)
        executable = directory / name
        executable.write_text(
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$*\" >> '{self._calls}'\n"
            f"cat '{directory / name}.stdout'\n"
            f"cat '{directory / name}.stderr' >&2\n"
            f"exit {exit_code}\n"
        )
        executable.chmod(0o755)

    @property
    def calls(self) -> List[str]:
        """The arguments of each run, joined by spaces."""
        return self._calls.read_text().splitlines() if self._calls.exists() else []


class HasChanges:
    """
    Runs ``ih-plan has-changes`` in an empty directory: no backend file, and only :py:data:`PLAN_FILE`, a stand-in
    that the fake terraform doesn't read. ``bin`` is first on PATH, for a fake terraform. TERRAFORM_CLI_PATH is unset
    until :py:meth:`install_wrapper`, even in a workflow that ran setup-terraform.
    """

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
        self.bin_dir = tmp_path / "bin"
        # Where setup-terraform installs terraform, and exports as TERRAFORM_CLI_PATH with its wrapper.
        self.cli_dir = tmp_path / "setup-terraform"
        self.work_dir = tmp_path / "work"
        for directory in (self.bin_dir, self.cli_dir, self.work_dir):
            directory.mkdir()
        (self.work_dir / PLAN_FILE).write_bytes(b"not a plan: the fake terraform doesn't read it")
        self._monkeypatch = monkeypatch
        self._caplog = caplog
        monkeypatch.setenv("PATH", f"{self.bin_dir}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.delenv("TERRAFORM_CLI_PATH", raising=False)
        monkeypatch.chdir(self.work_dir)
        caplog.set_level(logging.DEBUG)

    def install_wrapper(self) -> None:
        """Do what setup-terraform does when it installs its wrapper: export TERRAFORM_CLI_PATH, put it on PATH."""
        self._monkeypatch.setenv("TERRAFORM_CLI_PATH", str(self.cli_dir))
        self._monkeypatch.setenv("PATH", f"{self.cli_dir}{os.pathsep}{os.environ['PATH']}")

    def run(self, *arguments: str, **settings) -> Result:
        """
        Run ih-plan with these arguments, ``has-changes tf.plan`` by default, and check that :py:data:`SECRET` is in
        none of its stdout, its stderr and the log records.

        :param settings: Click context settings, such as ``max_content_width``.
        """
        # noinspection PyTypeChecker
        result = self._runner().invoke(
            ih_plan, list(arguments) or ["has-changes", PLAN_FILE], catch_exceptions=False, **settings
        )
        for name, text in (("stdout", result.stdout), ("stderr", result.stderr), ("log", self._caplog.text)):
            assert SECRET not in text, f"The plan's secret is in the {name}"
        return result

    @staticmethod
    def _runner() -> CliRunner:
        """
        A ``CliRunner`` that keeps stderr apart from stdout. Click 8.1 mixes them unless ``mix_stderr=False``; click
        8.2 removed the argument and always keeps them apart.
        """
        if "mix_stderr" in inspect.signature(CliRunner.__init__).parameters:
            return CliRunner(mix_stderr=False)
        return CliRunner()


@pytest.fixture(name="has_changes")
def _has_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> HasChanges:
    return HasChanges(tmp_path, monkeypatch, caplog)


def test_help(has_changes):
    """The help says what it prints, where it must run, and which terraform it runs."""
    # Wide enough that click wraps no paragraph: it breaks lines at hyphens too, such as ih-plan's.
    result = has_changes.run("has-changes", "--help", terminal_width=1000, max_content_width=1000)
    assert result.exit_code == 0, result.stderr
    help_text = " ".join(result.stdout.split())
    for text in (
        "prints true or false and a newline on stdout, nothing else",
        "terraform show -json",
        "Run it in the directory where terraform plan made the plan, after terraform init",
        "none of ih-plan's options and no backend file",
        "TERRAFORM_CLI_PATH/terraform-bin",
    ):
        assert text in help_text

    result = has_changes.run("--help")
    assert result.exit_code == 0, result.stderr
    assert "has-changes" in result.stdout


@pytest.mark.parametrize("applyable, output", [(True, "true\n"), (False, "false\n")])
def test_has_changes(has_changes, applyable, output):
    """A plan with changes prints true, one without prints false: on stdout, with a newline, and nothing else."""
    terraform = FakeTerraform(has_changes.bin_dir, "terraform", json.dumps(plan_document(applyable=applyable)))
    result = has_changes.run()
    assert result.exit_code == 0, result.stderr
    assert result.stdout == output
    assert result.stderr == ""
    assert terraform.calls == [SHOW_ARGUMENTS]


def test_needs_no_group_options(has_changes):
    """It needs none of ih-plan's options: no bucket, no role, and no backend file in the directory."""
    FakeTerraform(has_changes.bin_dir, "terraform", json.dumps(plan_document(applyable=True)))
    assert sorted(path.name for path in has_changes.work_dir.iterdir()) == [PLAN_FILE]
    result = has_changes.run()
    assert result.exit_code == 0, result.stderr
    assert result.stdout == "true\n"


def test_unreadable_plan(has_changes):
    """
    When terraform show fails, it exits 1 and says why on stderr, with terraform's error. What terraform printed on
    stdout isn't repeated: had it printed anything, it would be the plan.
    """
    terraform = FakeTerraform(
        has_changes.bin_dir,
        "terraform",
        stdout=json.dumps(plan_document(applyable=True))[:200],
        stderr=f"\n{UNREADABLE_PLAN_ERROR}\n",
        exit_code=1,
    )
    result = has_changes.run()
    assert result.exit_code == 1
    assert result.stdout == ""
    assert f"Can't read the plan {PLAN_FILE}" in result.stderr
    assert "exited with 1" in result.stderr
    assert UNREADABLE_PLAN_ERROR in result.stderr
    assert terraform.calls == [SHOW_ARGUMENTS]


@pytest.mark.parametrize(
    "stdout, message",
    [
        # Terraform before 1.8 doesn't write applyable.
        pytest.param(json.dumps(plan_document()), "has no applyable", id="no-applyable"),
        # terraform show -json of a state file.
        pytest.param(
            json.dumps(
                {"format_version": "1.0", "values": {"outputs": {"db_password": {"sensitive": True, "value": SECRET}}}}
            ),
            "has no applyable",
            id="state",
        ),
        pytest.param(json.dumps(plan_document(applyable="true")), "isn't true or false", id="applyable-not-boolean"),
        pytest.param(json.dumps([plan_document(applyable=True)]), "isn't a JSON object", id="not-an-object"),
        pytest.param(f"Plan: 1 to add. db_password = {SECRET}", "didn't print a JSON document", id="not-json"),
    ],
)
def test_no_applyable(has_changes, stdout, message):
    """Output that has no applyable that is true or false exits 1, says why on stderr, and repeats none of it."""
    FakeTerraform(has_changes.bin_dir, "terraform", stdout)
    result = has_changes.run()
    assert result.exit_code == 1
    assert result.stdout == ""
    assert message in result.stderr


def test_terraform_bin_with_wrapper(has_changes):
    """With setup-terraform's wrapper installed, it runs terraform-bin, never the wrapper."""
    has_changes.install_wrapper()
    wrapper = FakeTerraform(has_changes.cli_dir, "terraform", json.dumps(plan_document(applyable=False)))
    terraform_bin = FakeTerraform(has_changes.cli_dir, "terraform-bin", json.dumps(plan_document(applyable=True)))
    result = has_changes.run()
    assert result.exit_code == 0, result.stderr
    assert result.stdout == "true\n"
    assert terraform_bin.calls == [SHOW_ARGUMENTS]
    assert wrapper.calls == []


def test_wrapper_without_terraform_bin(has_changes):
    """
    TERRAFORM_CLI_PATH is set, but holds no terraform-bin: it exits 1 and runs nothing, since terraform on PATH may be
    the wrapper.
    """
    has_changes.install_wrapper()
    wrapper = FakeTerraform(has_changes.cli_dir, "terraform", json.dumps(plan_document(applyable=True)))
    result = has_changes.run()
    assert result.exit_code == 1
    assert result.stdout == ""
    assert f"TERRAFORM_CLI_PATH is {has_changes.cli_dir}" in result.stderr
    assert "no terraform-bin" in result.stderr
    assert wrapper.calls == []


def test_no_terraform(has_changes, monkeypatch):
    """Without terraform on PATH, it exits 1 and says so."""
    monkeypatch.setenv("PATH", str(has_changes.bin_dir))
    result = has_changes.run()
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "terraform isn't on PATH" in result.stderr


def test_missing_plan_file(has_changes):
    """A plan file that doesn't exist is a usage error, and terraform doesn't run."""
    terraform = FakeTerraform(has_changes.bin_dir, "terraform", json.dumps(plan_document(applyable=True)))
    result = has_changes.run("has-changes", "missing.plan")
    assert result.exit_code == 2
    assert result.stdout == ""
    assert "missing.plan" in result.stderr
    assert terraform.calls == []
