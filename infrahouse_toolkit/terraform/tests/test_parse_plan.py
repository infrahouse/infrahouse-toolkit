"""parse_plan() tests."""

# import os.path
from os import path as osp

import pytest

from infrahouse_toolkit.terraform import parse_plan
from infrahouse_toolkit.terraform.exceptions import IHParseError
from infrahouse_toolkit.terraform.status import RunResult
from infrahouse_toolkit.terraform.tests.jsonplan import PlanFixture

# pylint: disable=line-too-long


@pytest.mark.parametrize(
    "output, expected_result",
    [
        (
            "",
            (RunResult(None, None, None), RunResult(None, None, None)),
        ),
        (None, (RunResult(None, None, None), RunResult(None, None, None))),
        (
            open(osp.join(osp.dirname(osp.realpath(__file__)), "plans/plan-0-0-0.stdout")).read(),
            (
                RunResult(0, 0, 0, 0, 0),
                RunResult(
                    [],
                    [],
                    [],
                    [],
                    [],
                ),
            ),
        ),
        (
            open(osp.join(osp.dirname(osp.realpath(__file__)), "plans/plan-2-0-0.stdout")).read(),
            (
                RunResult(2, 0, 0, 0, 0),
                RunResult(
                    [
                        'module.repos["test"].github_repository.repo',
                        'module.repos["test"].github_team_repository.dev',
                    ],
                    [],
                    [],
                    [],
                    [],
                ),
            ),
        ),
        (
            open(osp.join(osp.dirname(osp.realpath(__file__)), "plans/plan-2-1-2.stdout")).read(),
            (
                RunResult(2, 1, 2, 0, 0),
                RunResult(
                    [
                        'module.repos["test"].github_repository.repo',
                        'module.repos["test"].github_team_repository.dev',
                    ],
                    ['module.repos["infrahouse-toolkit"].github_repository.repo'],
                    [
                        'module.repos["cookiecutter-github-control"].github_repository.repo',
                        'module.repos["cookiecutter-github-control"].github_team_repository.dev',
                    ],
                    [],
                    [],
                ),
            ),
        ),
        (
            open(osp.join(osp.dirname(osp.realpath(__file__)), "plans/plan-3-0-0.stdout")).read(),
            (
                RunResult(3, 0, 0, 0, 0),
                RunResult(
                    [
                        'module.repos["terraform-aws-ci-cd"].github_actions_secret.secret["GH_TOKEN"]',
                        'module.repos["terraform-aws-ci-cd"].github_repository.repo',
                        'module.repos["terraform-aws-ci-cd"].github_team_repository.dev',
                    ],
                    [],
                    [],
                    [],
                    [],
                ),
            ),
        ),
    ],
)
def test_parse_plan(output, expected_result):
    """
    parse_plan() returns valid result.

    :param output: terraform plan output.
    :param expected_result: expected result.
    """
    result = parse_plan(output)
    assert result == expected_result
    assert isinstance(result[0], RunResult)
    assert isinstance(result[1], RunResult)


# The plan of infrahouse/infrahouse-toolkit#250, as the issue reports it.
ISSUE_250_PLAN = """
Terraform used the selected providers to generate the following execution
plan. Resource actions are indicated with the following symbols:
  + create
  ~ update in-place
  - destroy

Terraform will perform the following actions:

  # module.example.aws_s3_bucket.imported will be imported
    resource "aws_s3_bucket" "imported" {
        bucket = "example-imported"
    }

  # module.example.aws_s3_bucket.created will be created
  + resource "aws_s3_bucket" "created" {
      + bucket = "example-created"
    }

  # module.example.aws_s3_bucket.changed will be updated in-place
  ~ resource "aws_s3_bucket" "changed" {
      ~ tags = {
          ~ "env" = "dev" -> "prod"
        }
    }

  # module.example.aws_s3_bucket.destroyed will be destroyed
  - resource "aws_s3_bucket" "destroyed" {
      - bucket = "example-destroyed" -> null
    }

Plan: 1 to import, 1 to add, 1 to change, 1 to destroy.
"""


def test_parse_plan_issue_250():
    """The counts are read by their labels, so the import count doesn't shift the others."""
    assert parse_plan(ISSUE_250_PLAN) == (
        RunResult(1, 1, 1, 1, 0),
        RunResult(
            ["module.example.aws_s3_bucket.created"],
            ["module.example.aws_s3_bucket.changed"],
            ["module.example.aws_s3_bucket.destroyed"],
            ["module.example.aws_s3_bucket.imported"],
            [],
        ),
    )


@pytest.mark.parametrize(
    "scenario, expected_result",
    [
        (
            "issue-250",
            (
                RunResult(2, 3, 4, 1, 0),
                RunResult(
                    ['terraform_data.added["first"]', 'terraform_data.added["second"]'],
                    ["terraform_data.changed[0]", "terraform_data.changed[1]", "terraform_data.changed[2]"],
                    [
                        "terraform_data.destroyed[0]",
                        "terraform_data.destroyed[1]",
                        "terraform_data.destroyed[2]",
                        "terraform_data.destroyed[3]",
                    ],
                    ["terraform_data.imported"],
                    [],
                ),
            ),
        ),
        (
            "replace",
            (
                RunResult(5, 2, 5, 1, 0),
                RunResult(
                    [
                        "random_password.secret",
                        "terraform_data.replaced",
                        "terraform_data.replaced_by_request",
                        "terraform_data.replaced_by_trigger",
                        "terraform_data.replaced_create_before_destroy",
                    ],
                    ["terraform_data.imported_and_updated", "terraform_data.trigger"],
                    [
                        "random_password.secret",
                        "terraform_data.replaced",
                        "terraform_data.replaced_by_request",
                        "terraform_data.replaced_by_trigger",
                        "terraform_data.replaced_create_before_destroy",
                    ],
                    ["terraform_data.imported_and_updated"],
                    [],
                ),
            ),
        ),
        (
            "moved-forget-read",
            (
                # Terraform's Plan line has no forget count, so the forgets are counted from their headers.
                RunResult(2, 1, 0, 0, 2),
                RunResult(
                    ["local_file.added", "terraform_data.replaced_and_forgotten"],
                    ["terraform_data.new_name_changed"],
                    [],
                    [],
                    ["terraform_data.forgotten", "terraform_data.replaced_and_forgotten"],
                ),
            ),
        ),
        (
            "tainted-deposed",
            (
                RunResult(1, 0, 2, 0, 0),
                RunResult(
                    ["terraform_data.tainted"],
                    [],
                    ["terraform_data.deposed (deposed object 0badc0de)", "terraform_data.tainted"],
                    [],
                    [],
                ),
            ),
        ),
        ("no-changes", (RunResult(0, 0, 0, 0, 0), RunResult([], [], [], [], []))),
        # No Plan line: Terraform says only outputs change, so no resource has an action.
        ("outputs-only", (RunResult(0, 0, 0, 0, 0), RunResult([], [], [], [], []))),
        # Outputs that read like a list of actions, in a plan that only changes outputs.
        ("heading-in-value", (RunResult(0, 0, 0, 0, 0), RunResult([], [], [], [], []))),
        # Planning failed partway: the counts are unknown.
        ("errored", (RunResult(None, None, None), RunResult(None, None, None))),
        # Values that read like "No changes.": the Plan line counts.
        (
            "sentence-in-value",
            (
                RunResult(5, 0, 0, 0, 0),
                RunResult(
                    [
                        "terraform_data.paragraph",
                        'terraform_data.sentence["No changes. Infrastructure is up-to-date."]',
                        'terraform_data.sentence["No changes. No objects need to be destroyed."]',
                        'terraform_data.sentence["No changes. Your infrastructure matches the configuration."]',
                        'terraform_data.sentence["No changes. Your infrastructure still matches the configuration."]',
                    ],
                    [],
                    [],
                    [],
                    [],
                ),
            ),
        ),
    ],
)
def test_parse_plan_fixtures(scenario, expected_result):
    """parse_plan() reads the text of real plans: replacements, imports, forgets and deposed objects included."""
    assert parse_plan(PlanFixture(scenario).stdout) == expected_result


def test_parse_plan_header_inside_a_value():
    """A line in a resource's body that reads like a header isn't one: headers are indented by one or two spaces."""
    plan = """
Terraform will perform the following actions:

  # terraform_data.script will be created
  + resource "terraform_data" "script" {
      + input = <<-EOT
            # terraform_data.fake will be destroyed
        EOT
    }

Plan: 1 to add, 0 to change, 0 to destroy.
"""
    assert parse_plan(plan) == (RunResult(1, 0, 0, 0, 0), RunResult(["terraform_data.script"], [], [], [], []))


def test_parse_plan_forget_count_from_plan_line():
    """When the Plan line counts forgets, as OpenTofu's does, that count is used."""
    plan = """
Terraform will perform the following actions:

 # terraform_data.forgotten will no longer be managed by Terraform, but will not be destroyed
 # (destroy = false is set in the configuration)
 . resource "terraform_data" "forgotten" {
        id     = "b13dfc07-6809-5583-c5d4-3669847ed05d"
    }

Plan: 0 to add, 0 to change, 0 to destroy, 1 to forget.
"""
    assert parse_plan(plan) == (RunResult(0, 0, 0, 0, 1), RunResult([], [], [], [], ["terraform_data.forgotten"]))


@pytest.mark.parametrize(
    "plan_line",
    ["Plan: 1 to create.", "Plan: 1 to add, 0 to change.", "Plan: one to add, 0 to change, 0 to destroy."],
)
def test_parse_plan_unreadable_plan_line(plan_line):
    """A Plan line without its add, change and destroy counts can't be read: it raises rather than give unknowns."""
    plan = f"""
Terraform will perform the following actions:

  # terraform_data.new will be created
  + resource "terraform_data" "new" {{
      + id = (known after apply)
    }}

{plan_line}
"""
    with pytest.raises(IHParseError, match="The Plan line"):
        parse_plan(plan)


def test_parse_plan_two_deposed_objects():
    """Two deposed objects at one address keep their keys, so they stay two."""
    plan = """
Terraform will perform the following actions:

  # terraform_data.web (deposed object aaaaaaaa) will be destroyed
  # (left over from a partially-failed replacement of this instance)
  - resource "terraform_data" "web" {
      - id = "first" -> null
    }

  # terraform_data.web (deposed object bbbbbbbb) will be destroyed
  # (left over from a partially-failed replacement of this instance)
  - resource "terraform_data" "web" {
      - id = "second" -> null
    }

Plan: 0 to add, 0 to change, 2 to destroy.
"""
    assert parse_plan(plan) == (
        RunResult(0, 0, 2, 0, 0),
        RunResult(
            [],
            [],
            ["terraform_data.web (deposed object aaaaaaaa)", "terraform_data.web (deposed object bbbbbbbb)"],
            [],
            [],
        ),
    )


@pytest.mark.parametrize(
    "message",
    [
        # terraform plan -refresh-only
        "No changes. Your infrastructure still matches the configuration.",
        # terraform plan -destroy
        "No changes. No objects need to be destroyed.",
    ],
)
def test_parse_plan_no_changes(message):
    """Every way Terraform says a plan has no changes counts no action."""
    assert parse_plan(f"\n{message}\n\nTerraform has checked ...\n") == (
        RunResult(0, 0, 0, 0, 0),
        RunResult([], [], [], [], []),
    )


@pytest.mark.parametrize(
    "output",
    [
        "",
        "Error: Failed to load plugin schemas\n",
        # Truncated after the first header.
        "Terraform will perform the following actions:\n\n  # terraform_data.new will be created\n",
        # Planning stopped with deferred changes only: they aren't counted, so 0 would be wrong.
        "No current changes. This plan requires another plan to be applied first.\n",
    ],
    ids=["empty", "no plan", "truncated", "deferred"],
)
def test_parse_plan_counts_unknown(output):
    """Text without a Plan line, which doesn't say there are no changes, has unknown counts."""
    assert parse_plan(output) == (RunResult(None, None, None), RunResult(None, None, None))


def test_parse_plan_no_changes_inside_a_value():
    """
    Without a list of actions, "No changes." counts only as Terraform's line of its own: inside a value, indented, it
    doesn't. Here it's in the body of a resource that changed outside of Terraform, and the plan has no other message.
    """
    plan = """
Note: Objects have changed outside of Terraform

Terraform detected the following changes made outside of Terraform since the
last "terraform apply" which may have affected this plan:

  # terraform_data.note has changed
  ~ resource "terraform_data" "note" {
      ~ input  = <<-EOT
            No changes. Your infrastructure matches the configuration.

            You can apply this plan to save these new output values to the Terraform
            state, without changing any real infrastructure.
        EOT
    }
"""
    assert parse_plan(plan) == (RunResult(None, None, None), RunResult(None, None, None))


def test_parse_plan_crlf():
    """Text with Windows line endings reads the same."""
    fixture = PlanFixture("issue-250")
    assert parse_plan(fixture.stdout.replace("\n", "\r\n")) == parse_plan(fixture.stdout)


def test_parse_plan_stops_at_plan_line():
    """After the Plan line come outputs and warnings, not resources: a line there that reads like a header isn't one."""
    plan = """
Terraform will perform the following actions:

  # terraform_data.new will be created
  + resource "terraform_data" "new" {
      + id = (known after apply)
    }

Plan: 1 to add, 0 to change, 0 to destroy.

  # terraform_data.after will be destroyed
"""
    assert parse_plan(plan) == (RunResult(1, 0, 0, 0, 0), RunResult(["terraform_data.new"], [], [], [], []))
