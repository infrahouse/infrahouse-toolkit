"""ih-plan publish tests."""

import json
import logging
import subprocess
from base64 import b64decode
from importlib import import_module
from os import listdir
from unittest import mock

import pytest
from click.testing import CliRunner, Result

from infrahouse_toolkit.cli.ih_plan import ih_plan
from infrahouse_toolkit.terraform.tests.jsonplan import PlanFixture
from infrahouse_toolkit.terraform.tests.markdown import PipeTable

# The command's module. mock.patch() can't find it by name on Python 3.10: ih_plan's attribute cmd_publish is the
# click command, not the cmd_publish package.
CMD = import_module("infrahouse_toolkit.cli.ih_plan.cmd_publish")
JSONPLAN = import_module("infrahouse_toolkit.terraform.jsonplan")

BACKEND_CONFIGURATION = """
terraform {
  backend "s3" {
    bucket = "foo_backet"
    key    = "path/to/tf.state"
  }
}
"""


class Publish:
    """
    Runs ih-plan publish on a scenario's plan, in a temporary directory, with GitHub faked.

    :param tmp_path: The directory to run in.
    :param scenario: The plan fixture.
    :param stdout: What terraform plan printed, if not the scenario's text.
    """

    def __init__(self, tmp_path, scenario: str, stdout: str = None):
        self._dir = tmp_path
        self._fixture = PlanFixture(scenario)
        (tmp_path / "terraform.tf").write_text(BACKEND_CONFIGURATION)
        (tmp_path / "plan.stdout").write_text(self._fixture.stdout if stdout is None else stdout)
        (tmp_path / "plan.stderr").write_text("")
        self.pull_request = mock.MagicMock()
        self.pull_request.find_comment_by_backend.return_value = None

    @property
    def comment(self) -> str:
        """The comment published on the pull request."""
        self.pull_request.publish_comment.assert_called_once()
        return self.pull_request.publish_comment.call_args.args[0]

    def run(self, *options: str, show: subprocess.CompletedProcess = None) -> Result:
        """
        Run ih-plan publish with these options, before the positional arguments of the existing callers.

        :param show: What the faked ``terraform show -json`` returns. By default, the scenario's JSON plan.
        """
        if show is None:
            show = subprocess.CompletedProcess([], 0, stdout=self._fixture.json_text, stderr="")
        with mock.patch.object(CMD, "GitHubPR", return_value=self.pull_request), mock.patch.object(
            JSONPLAN, "run", return_value=show
        ) as self.terraform_show:
            # noinspection PyTypeChecker
            return CliRunner().invoke(
                ih_plan,
                ["--tf-backend-file", str(self._dir / "terraform.tf"), "publish", "--github-token", "token"]
                + list(options)
                + ["infrahouse/example", "33", str(self._dir / "plan.stdout"), str(self._dir / "plan.stderr")],
                catch_exceptions=False,
            )

    def write_plan_file(self) -> str:
        """Write a stand-in for tf.plan; the faked terraform show doesn't read it."""
        (self._dir / "tf.plan").write_bytes(b"a plan")
        return str(self._dir / "tf.plan")


def test_help():
    # noinspection PyTypeChecker
    result = CliRunner().invoke(ih_plan, ["publish", "--help"])
    assert result.exit_code == 0
    assert "--tf-plan-file" in result.output
    assert "terraform show -json" in result.output


def test_publish_text_plan(tmp_path):
    """The call of the existing callers, without --tf-plan-file, reads the text plan, and runs no terraform."""
    publish = Publish(tmp_path, "issue-250")
    result = publish.run()
    assert result.exit_code == 0, result.output
    publish.terraform_show.assert_not_called()
    assert PipeTable(publish.comment.split("## Affected resources counts\n\n")[1].split("\n## ")[0]).rows == [
        {"Success": "✅", "🔵 Import": "1", "🟢 Add": "2", "🟡 Change": "3", "🔴 Destroy": "4"}
    ]


def test_publish_json_plan(tmp_path):
    """With --tf-plan-file, the counts come from terraform show -json of the plan file."""
    publish = Publish(tmp_path, "issue-250")
    plan_file = publish.write_plan_file()
    result = publish.run("--tf-plan-file", plan_file)
    assert result.exit_code == 0, result.output
    assert publish.terraform_show.call_args.args[0] == ["terraform", "show", "-json", "-no-color", plan_file]
    metadata = publish.comment.split("<details><summary><i>metadata</i></summary>\n\n```\n")[1].split("\n```")[0]
    assert json.loads(b64decode(metadata)) == {
        "s3://foo_backet/path/to/tf.state": {
            "success": True,
            "add": 2,
            "change": 3,
            "destroy": 4,
            "import": 1,
            "forget": 0,
        }
    }


def test_publish_json_plan_no_sensitive_values(tmp_path, caplog):
    """No sensitive value of the JSON plan reaches the comment, the output, the logs or a file."""
    caplog.set_level(logging.DEBUG)
    publish = Publish(tmp_path, "replace")
    plan_file = publish.write_plan_file()
    files = sorted(listdir(tmp_path))
    result = publish.run("--tf-plan-file", plan_file)
    assert result.exit_code == 0, result.output
    assert sorted(listdir(tmp_path)) == files
    for value in PlanFixture("replace").sensitive_values:
        assert value not in publish.comment
        assert value not in result.output
        assert value not in caplog.text


@pytest.mark.parametrize(
    "show, message",
    [
        (
            subprocess.CompletedProcess([], 1, stdout="", stderr="Error: Failed to read the given file as a plan file"),
            "exited with 1: Error: Failed to read the given file as a plan file",
        ),
        (
            subprocess.CompletedProcess(
                [],
                0,
                stdout=PlanFixture("issue-250").json_text.replace('"format_version":"1.2"', '"format_version":"2.0"'),
                stderr="",
            ),
            "format_version 2.0",
        ),
        (subprocess.CompletedProcess([], 0, stdout=PlanFixture("errored").json_text, stderr=""), "errored"),
    ],
)
def test_publish_json_plan_fails(tmp_path, show, message):
    """When the JSON plan can't be read, publish fails and posts nothing, rather than post wrong counts."""
    publish = Publish(tmp_path, "issue-250")
    plan_file = publish.write_plan_file()
    result = publish.run("--tf-plan-file", plan_file, show=show)
    assert result.exit_code == 1
    assert f"Error: Can't read the plan from {plan_file}: " in result.output
    assert message in result.output
    publish.pull_request.publish_comment.assert_not_called()
    publish.pull_request.edit_comment.assert_not_called()


def test_publish_json_plan_missing_file(tmp_path):
    publish = Publish(tmp_path, "issue-250")
    result = publish.run("--tf-plan-file", str(tmp_path / "tf.plan"))
    assert result.exit_code == 1
    assert "doesn't exist" in result.output
    publish.terraform_show.assert_not_called()
    publish.pull_request.publish_comment.assert_not_called()


def test_publish_failed_plan(tmp_path):
    """
    When terraform plan failed, its plan file is missing or incomplete: publish doesn't read it, and posts the
    failure.
    """
    publish = Publish(tmp_path, "errored")
    result = publish.run("--tf-exit-code", "1", "--tf-plan-file", str(tmp_path / "tf.plan"))
    assert result.exit_code == 0, result.output
    publish.terraform_show.assert_not_called()
    assert "|        ❌ |" in publish.comment


# A text plan whose Plan line has no add, change and destroy counts.
UNREADABLE_TEXT_PLAN = """
Terraform will perform the following actions:

  # terraform_data.new will be created
  + resource "terraform_data" "new" {
      + id = (known after apply)
    }

Plan: 1 to create.
"""


def test_publish_text_plan_unreadable(tmp_path):
    """When the text's Plan line can't be read, publish fails and posts nothing, rather than post unknown counts."""
    publish = Publish(tmp_path, "issue-250", stdout=UNREADABLE_TEXT_PLAN)
    result = publish.run()
    assert result.exit_code == 1
    assert "Error: Can't read the counts from the text of terraform plan: The Plan line" in result.output
    publish.pull_request.publish_comment.assert_not_called()
    publish.pull_request.edit_comment.assert_not_called()


def test_publish_failed_plan_unreadable(tmp_path):
    """When terraform plan failed, an unreadable Plan line doesn't stop publish from posting the failure."""
    publish = Publish(tmp_path, "issue-250", stdout=UNREADABLE_TEXT_PLAN)
    result = publish.run("--tf-exit-code", "1")
    assert result.exit_code == 0, result.output
    assert "|        ❌ |" in publish.comment


@pytest.mark.parametrize("scenario", ["outputs-only", "heading-in-value"])
def test_publish_text_plan_outputs_only(tmp_path, scenario):
    """
    A real plan that only changes outputs has no Plan line: the text path counts no action, as the JSON does, also
    when an output's value reads like a list of actions.
    """
    publish = Publish(tmp_path, scenario)
    result = publish.run()
    assert result.exit_code == 0, result.output
    assert PipeTable(publish.comment.split("## Affected resources counts\n\n")[1].split("\n## ")[0]).rows == [
        {"Success": "✅", "Add": "0", "Change": "0", "Destroy": "0"}
    ]


@pytest.mark.parametrize(
    "stdout",
    ["", "Terraform will perform the following actions:\n\n  # terraform_data.new will be created\n"],
    ids=["empty", "truncated"],
)
def test_publish_text_plan_no_plan_line(tmp_path, stdout):
    """
    The text of a successful plan without a Plan line, which doesn't say there are no changes, stops publish before
    it posts unknown counts.
    """
    publish = Publish(tmp_path, "issue-250", stdout=stdout)
    result = publish.run()
    assert result.exit_code == 1
    assert "Error: Can't read the counts from the text of terraform plan: it has no Plan line" in result.output
    publish.pull_request.publish_comment.assert_not_called()
    publish.pull_request.edit_comment.assert_not_called()
