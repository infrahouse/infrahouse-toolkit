"""TFJSONPlan tests."""

import json
import re
import shutil
import subprocess
from copy import deepcopy
from importlib import import_module
from os import listdir
from unittest import mock

import pytest

from infrahouse_toolkit.terraform import parse_plan
from infrahouse_toolkit.terraform.exceptions import IHPlanError
from infrahouse_toolkit.terraform.jsonplan import TFJSONPlan
from infrahouse_toolkit.terraform.status import RunResult
from infrahouse_toolkit.terraform.tests.jsonplan import CANARY, SCENARIOS, PlanFixture

JSONPLAN = import_module("infrahouse_toolkit.terraform.jsonplan")

# The scenarios Terraform planned without an error.
PLANNED = [scenario for scenario in SCENARIOS if scenario != "errored"]

# "Plan: 1 to import, 2 to add, 3 to change, 4 to destroy." A regular expression of the test's own, not the parser's.
RE_PLAN_LINE_COUNT = re.compile(r"(\d+) to ([a-z]+)")


@pytest.mark.parametrize(
    "scenario, counts, resources",
    [
        (
            "issue-250",
            RunResult(add=2, change=3, destroy=4, import_=1, forget=0),
            RunResult(
                add=['terraform_data.added["first"]', 'terraform_data.added["second"]'],
                change=["terraform_data.changed[0]", "terraform_data.changed[1]", "terraform_data.changed[2]"],
                destroy=[
                    "terraform_data.destroyed[0]",
                    "terraform_data.destroyed[1]",
                    "terraform_data.destroyed[2]",
                    "terraform_data.destroyed[3]",
                ],
                import_=["terraform_data.imported"],
                forget=[],
            ),
        ),
        (
            "replace",
            # A replacement, either way round, is one to add and one to destroy. The import with an update is one to
            # import and one to change.
            RunResult(add=5, change=2, destroy=5, import_=1, forget=0),
            RunResult(
                add=[
                    "random_password.secret",
                    "terraform_data.replaced",
                    "terraform_data.replaced_by_request",
                    "terraform_data.replaced_by_trigger",
                    "terraform_data.replaced_create_before_destroy",
                ],
                change=["terraform_data.imported_and_updated", "terraform_data.trigger"],
                destroy=[
                    "random_password.secret",
                    "terraform_data.replaced",
                    "terraform_data.replaced_by_request",
                    "terraform_data.replaced_by_trigger",
                    "terraform_data.replaced_create_before_destroy",
                ],
                import_=["terraform_data.imported_and_updated"],
                forget=[],
            ),
        ),
        (
            "moved-forget-read",
            # The moves, the reads, the no-ops and the ephemeral resource count nothing. A forget isn't a destroy.
            RunResult(add=2, change=1, destroy=0, import_=0, forget=2),
            RunResult(
                add=["local_file.added", "terraform_data.replaced_and_forgotten"],
                change=["terraform_data.new_name_changed"],
                destroy=[],
                import_=[],
                forget=["terraform_data.forgotten", "terraform_data.replaced_and_forgotten"],
            ),
        ),
        (
            "tainted-deposed",
            RunResult(add=1, change=0, destroy=2, import_=0, forget=0),
            RunResult(
                add=["terraform_data.tainted"],
                change=[],
                destroy=["terraform_data.deposed (deposed object 0badc0de)", "terraform_data.tainted"],
                import_=[],
                forget=[],
            ),
        ),
        ("no-changes", RunResult(0, 0, 0, 0, 0), RunResult([], [], [], [], [])),
        ("outputs-only", RunResult(0, 0, 0, 0, 0), RunResult([], [], [], [], [])),
        ("heading-in-value", RunResult(0, 0, 0, 0, 0), RunResult([], [], [], [], [])),
        (
            "sentence-in-value",
            RunResult(5, 0, 0, 0, 0),
            RunResult(
                add=[
                    "terraform_data.paragraph",
                    'terraform_data.sentence["No changes. Infrastructure is up-to-date."]',
                    'terraform_data.sentence["No changes. No objects need to be destroyed."]',
                    'terraform_data.sentence["No changes. Your infrastructure matches the configuration."]',
                    'terraform_data.sentence["No changes. Your infrastructure still matches the configuration."]',
                ],
                change=[],
                destroy=[],
                import_=[],
                forget=[],
            ),
        ),
    ],
)
def test_plan(scenario, counts, resources):
    """The counts and the affected resources of real plans."""
    plan = TFJSONPlan(PlanFixture(scenario).document)
    assert plan.counts == counts
    assert plan.resources == resources


@pytest.mark.parametrize("scenario", PLANNED)
def test_counts_match_terraform_plan_line(scenario):
    """The counts are the ones Terraform printed for the same plan."""
    fixture = PlanFixture(scenario)
    plan_lines = [line for line in fixture.stdout.splitlines() if line.startswith("Plan: ")]
    counts = TFJSONPlan(fixture.document).counts
    if not plan_lines:
        # Terraform prints no Plan line when no resource changes.
        assert "No changes." in fixture.stdout or "Changes to Outputs:" in fixture.stdout
        assert counts == RunResult(0, 0, 0, 0, 0)
        return

    assert len(plan_lines) == 1
    printed = {action: int(count) for count, action in RE_PLAN_LINE_COUNT.findall(plan_lines[0])}
    assert set(printed) <= {"import", "add", "change", "destroy", "forget"}
    # Terraform prints "N to import" only when N isn't 0.
    assert (counts.import_, counts.add, counts.change, counts.destroy) == (
        printed.get("import", 0),
        printed["add"],
        printed["change"],
        printed["destroy"],
    )
    # Terraform never counts forgets in the Plan line; OpenTofu does.
    if "forget" in printed:
        assert counts.forget == printed["forget"]


@pytest.mark.parametrize("scenario", PLANNED)
def test_resources_match_text_plan(scenario):
    """Both ways of reading a plan list the same resources, when the text has the lists at all."""
    fixture = PlanFixture(scenario)
    text_counts, text_resources = parse_plan(fixture.stdout)
    if text_counts.add is None:
        pytest.skip(f"{scenario}: the text plan has no Plan line")
    plan = TFJSONPlan(fixture.document)
    assert plan.counts == text_counts
    assert {action: sorted(addresses) for action, addresses in plan.resources._asdict().items()} == {
        action: sorted(addresses) for action, addresses in text_resources._asdict().items()
    }


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_fixture_terraform_version(scenario):
    """Every fixture comes from the Terraform version that README.md and TERRAFORM_VERSION name."""
    fixture = PlanFixture(scenario)
    assert fixture.document["terraform_version"] == fixture.terraform_version


def test_fixture_sensitive_values():
    """
    The replace scenario holds sensitive values in plaintext, which the text plan doesn't show: the canary, and the
    old result of random_password.secret with its bcrypt hash. Terraform escapes "<", ">" and "&" in JSON, so a
    password with those isn't in the JSON text as it is; the canary and the hash are.
    """
    fixture = PlanFixture("replace")
    assert CANARY in fixture.sensitive_values
    assert len(fixture.sensitive_values) >= 3
    assert CANARY in fixture.json_text
    for value in fixture.sensitive_values:
        assert value not in fixture.stdout


def test_plan_keeps_no_values():
    """A TFJSONPlan keeps addresses and counts, not the document."""
    fixture = PlanFixture("replace")
    plan = TFJSONPlan(fixture.document)
    kept = repr(vars(plan)) + repr(plan.counts) + repr(plan.resources)
    for value in fixture.sensitive_values:
        assert value not in kept


def test_errored_plan():
    """A plan that errored partway has incomplete resource changes."""
    with pytest.raises(IHPlanError, match="The plan errored"):
        TFJSONPlan(PlanFixture("errored").document)


@pytest.mark.parametrize("errored", ["true", "false", 1, None])
def test_errored_not_a_boolean(errored):
    """An errored that isn't a JSON boolean can't tell whether the resource changes are complete."""
    document = PlanFixture("errored").document
    document["errored"] = errored
    with pytest.raises(IHPlanError, match="errored isn't true or false"):
        TFJSONPlan(document)


def test_errored_missing():
    """A plan from a Terraform that didn't write errored yet is read."""
    document = PlanFixture("issue-250").document
    del document["errored"]
    assert TFJSONPlan(document).counts == RunResult(2, 3, 4, 1, 0)


@pytest.mark.parametrize(
    "format_version, message",
    [
        ("2.0", "format_version 2.0"),
        ("0.2", "format_version 0.2"),
        (None, "no format_version"),
        (12, "no format_version"),
    ],
)
def test_unsupported_format_version(format_version, message):
    document = PlanFixture("issue-250").document
    if format_version is None:
        del document["format_version"]
    else:
        document["format_version"] = format_version
    with pytest.raises(IHPlanError, match=message):
        TFJSONPlan(document)


def test_format_version_not_echoed():
    """A format_version that isn't a version isn't repeated in the error."""
    document = PlanFixture("issue-250").document
    document["format_version"] = CANARY
    with pytest.raises(IHPlanError) as err:
        TFJSONPlan(document)
    assert CANARY not in str(err.value)


def test_missing_resource_changes():
    """A plan with resources whose resource_changes is gone can't be summarized."""
    document = PlanFixture("issue-250").document
    del document["resource_changes"]
    with pytest.raises(IHPlanError, match="no resource_changes"):
        TFJSONPlan(document)


def test_missing_resource_changes_not_a_plan():
    """What terraform show -json prints for a state has no planned_values, nor resource_changes."""
    document = PlanFixture("outputs-only").document
    del document["planned_values"]
    with pytest.raises(IHPlanError, match="no resource_changes"):
        TFJSONPlan(document)


@pytest.mark.parametrize(
    "document",
    [[], "plan", None, {"format_version": "1.2", "planned_values": {"root_module": {}}, "resource_changes": {}}],
)
def test_not_a_plan(document):
    with pytest.raises(IHPlanError):
        TFJSONPlan(document)


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda change: change.update(address=None), r"resource_changes\[0\] has no address"),
        (lambda change: change.pop("change"), r"random_password\.secret .* has no actions"),
        (lambda change: change["change"].update(actions=[]), r"random_password\.secret .* has no actions"),
        (lambda change: change["change"].update(actions="create"), r"random_password\.secret .* has no actions"),
        (lambda change: change.pop("mode"), r"random_password\.secret .* has no mode"),
        (
            lambda change: change["change"].update(actions=["create", "update"]),
            r"random_password\.secret has the actions \['create', 'update'\]",
        ),
    ],
)
def test_malformed_resource_change(mutate, message):
    """
    A resource change that can't be interpreted stops the summary. The error names the change by its address and
    its actions, never by its values: random_password.secret holds the old password in plaintext.
    """
    fixture = PlanFixture("replace")
    document = fixture.document
    assert document["resource_changes"][0]["address"] == "random_password.secret"
    mutate(document["resource_changes"][0])
    with pytest.raises(IHPlanError, match=message) as err:
        TFJSONPlan(document)
    for value in fixture.sensitive_values:
        assert value not in str(err.value)


@pytest.mark.parametrize("mode", ["future", "Managed", ""])
def test_unknown_mode(mode):
    """A mode other than managed and data is a change this version can't interpret, a delete too."""
    document = PlanFixture("issue-250").document
    destroyed = next(change for change in document["resource_changes"] if change["change"]["actions"] == ["delete"])
    destroyed["mode"] = mode
    with pytest.raises(IHPlanError, match=r"terraform_data\.destroyed\[0\] .* mode"):
        TFJSONPlan(document)


def test_unknown_mode_not_echoed():
    """A mode that isn't a word isn't repeated in the error."""
    document = PlanFixture("issue-250").document
    document["resource_changes"][0]["mode"] = CANARY
    with pytest.raises(IHPlanError) as err:
        TFJSONPlan(document)
    assert CANARY not in str(err.value)


def test_unknown_actions_not_echoed():
    """Actions that aren't action names aren't repeated in the error."""
    document = PlanFixture("issue-250").document
    document["resource_changes"][0]["change"]["actions"] = [f"Error: {CANARY}"]
    with pytest.raises(IHPlanError, match="actions that aren't action names") as err:
        TFJSONPlan(document)
    assert CANARY not in str(err.value)


def test_two_deposed_objects():
    """
    Two deposed objects at one address, which repeated failed create_before_destroy replacements leave, are two to
    destroy, told apart by their deposed keys, as Terraform's headers tell them apart.
    """
    document = PlanFixture("tainted-deposed").document
    deposed = next(change for change in document["resource_changes"] if change.get("deposed"))
    another = deepcopy(deposed)
    another["deposed"] = "bbbbbbbb"
    document["resource_changes"].append(another)
    plan = TFJSONPlan(document)
    assert plan.counts == RunResult(1, 0, 3, 0, 0)
    assert plan.resources.destroy == [
        "terraform_data.deposed (deposed object 0badc0de)",
        "terraform_data.tainted",
        "terraform_data.deposed (deposed object bbbbbbbb)",
    ]


@pytest.mark.parametrize("deposed", [CANARY + " !", 5, ["0badc0de"]])
def test_deposed_key_not_a_key(deposed):
    """A deposed key that isn't one isn't repeated in the error."""
    document = PlanFixture("tainted-deposed").document
    next(change for change in document["resource_changes"] if change.get("deposed"))["deposed"] = deposed
    with pytest.raises(IHPlanError, match=r"terraform_data\.deposed .* deposed key") as err:
        TFJSONPlan(document)
    assert CANARY not in str(err.value)


def test_data_source_delete_not_counted():
    """Terraform doesn't show or count a data source it removes from the state."""
    document = PlanFixture("moved-forget-read").document
    read = next(change for change in document["resource_changes"] if change["mode"] == "data")
    read["change"]["actions"] = ["delete"]
    assert TFJSONPlan(document).counts == TFJSONPlan(PlanFixture("moved-forget-read").document).counts


# What hashicorp/setup-terraform's wrapper adds to the stdout of terraform when GITHUB_OUTPUT isn't set: each output as
# a workflow command, on a line of its own after an empty one.
WRAPPER_COMMANDS = (
    "\n::set-output name=stdout::{stdout}\n\n::set-output name=stderr::\n\n::set-output name=exitcode::0\n"
)


@pytest.mark.parametrize(
    "text",
    [
        PlanFixture("issue-250").json_text,
        PlanFixture("issue-250").json_text
        + WRAPPER_COMMANDS.format(stdout=PlanFixture("issue-250").json_text.replace("%", "%25").replace("\n", "%0A")),
        json.dumps(PlanFixture("issue-250").document, indent=2),
    ],
    ids=["terraform", "setup-terraform wrapper", "indented"],
)
def test_from_text(text):
    assert TFJSONPlan.from_text(text).counts == RunResult(2, 3, 4, 1, 0)


@pytest.mark.parametrize(
    "text, message",
    [
        ("", "printed nothing"),
        ("\n::set-output name=stdout::\n", "printed nothing"),
        (f"Error: {CANARY}\n", "didn't print a JSON document"),
        (PlanFixture("issue-250").json_text * 2, "didn't print a JSON document"),
        ("[]\n", "isn't a JSON object"),
    ],
)
def test_from_text_not_a_plan(text, message):
    """What terraform show printed, when it isn't a plan, isn't repeated in the error."""
    with pytest.raises(IHPlanError, match=message) as err:
        TFJSONPlan.from_text(text)
    assert CANARY not in str(err.value)


def test_from_plan_file(tmp_path, monkeypatch):
    """
    terraform show runs without the variables of GitHub Actions' file commands, so a wrapper around terraform
    can't write the plan to $GITHUB_OUTPUT. Nothing else in the environment changes.
    """
    plan_file = tmp_path / "tf.plan"
    plan_file.write_bytes(b"a plan")
    for name in TFJSONPlan.GITHUB_FILE_COMMANDS:
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.setenv("TF_CLI_ARGS", "-no-color")
    completed = subprocess.CompletedProcess([], 0, stdout=PlanFixture("issue-250").json_text, stderr="")
    with mock.patch.object(JSONPLAN, "run", return_value=completed) as run:
        plan = TFJSONPlan.from_plan_file(str(plan_file))

    assert plan.counts == RunResult(2, 3, 4, 1, 0)
    assert run.call_args.args[0] == ["terraform", "show", "-json", "-no-color", str(plan_file)]
    environment = run.call_args.kwargs["env"]
    assert not set(TFJSONPlan.GITHUB_FILE_COMMANDS) & set(environment)
    assert environment["TF_CLI_ARGS"] == "-no-color"
    assert environment["PATH"]


def test_from_plan_file_terraform_fails(tmp_path):
    """When terraform show fails, the error has what it printed to stderr, and nothing it printed to stdout."""
    plan_file = tmp_path / "tf.plan"
    plan_file.write_bytes(b"not a plan")
    completed = subprocess.CompletedProcess(
        [],
        1,
        stdout=PlanFixture("replace").json_text,
        stderr="\x1b[31m│\x1b[0m Error: Failed to read the given file as a state or plan file\n",
    )
    with mock.patch.object(JSONPLAN, "run", return_value=completed):
        with pytest.raises(IHPlanError, match="exited with 1: │ Error: Failed to read the given file") as err:
            TFJSONPlan.from_plan_file(str(plan_file))
    for value in PlanFixture("replace").sensitive_values:
        assert value not in str(err.value)


def test_from_plan_file_missing(tmp_path):
    with mock.patch.object(JSONPLAN, "run") as run:
        with pytest.raises(IHPlanError, match="doesn't exist"):
            TFJSONPlan.from_plan_file(str(tmp_path / "tf.plan"))
    run.assert_not_called()


def test_from_plan_file_no_terraform(tmp_path):
    plan_file = tmp_path / "tf.plan"
    plan_file.write_bytes(b"a plan")
    with mock.patch.object(JSONPLAN, "run", side_effect=FileNotFoundError(2, "No such file or directory")):
        with pytest.raises(IHPlanError, match="terraform isn't on PATH"):
            TFJSONPlan.from_plan_file(str(plan_file))


@pytest.mark.skipif(shutil.which("terraform") is None, reason="terraform isn't on PATH")
def test_from_plan_file_terraform(tmp_path, monkeypatch):
    """
    A real terraform plan and terraform show, with the built-in terraform_data, which needs no provider download.
    ih-plan writes no file: the plan's values stay in memory.
    """
    (tmp_path / "main.tf").write_text(
        'variable "canary" {\n  type      = string\n  sensitive = true\n  default   = "' + CANARY + '"\n}\n\n'
        'resource "terraform_data" "secret" {\n  input = var.canary\n}\n\n'
        'import {\n  to = terraform_data.imported\n  id = "made-outside-terraform"\n}\n\n'
        'resource "terraform_data" "imported" {}\n'
    )
    monkeypatch.chdir(tmp_path)
    for command in (["terraform", "init", "-input=false", "-no-color"], ["terraform", "plan", "-out=tf.plan"]):
        subprocess.run(command, check=True, capture_output=True)
    files = sorted(listdir(tmp_path))

    plan = TFJSONPlan.from_plan_file("tf.plan")

    assert plan.counts == RunResult(1, 0, 0, 1, 0)
    assert plan.resources == RunResult(["terraform_data.secret"], [], [], ["terraform_data.imported"], [])
    assert sorted(listdir(tmp_path)) == files
