"""
.. topic:: ``ih-plan publish``

    A ``ih-plan publish`` subcommand.

    See ``ih-plan publish --help`` for more details.
"""

from logging import getLogger
from typing import Optional

import click

from infrahouse_toolkit import DEFAULT_OPEN_ENCODING
from infrahouse_toolkit.cli.lib import get_backend_key, get_bucket
from infrahouse_toolkit.terraform import RunOutput, TFStatus, parse_plan
from infrahouse_toolkit.terraform.backends import TFS3Backend
from infrahouse_toolkit.terraform.exceptions import IHParseError, IHPlanError
from infrahouse_toolkit.terraform.githubpr import GitHubPR
from infrahouse_toolkit.terraform.jsonplan import TFJSONPlan
from infrahouse_toolkit.terraform.status import RunResult, strip_lines

LOG = getLogger()


class PlanSummary:
    """
    The counts and the affected resources that ``ih-plan publish`` puts in the comment: from ``terraform show -json``
    of the plan file when there is one, otherwise from the text of ``terraform plan``.

    :param stdout: What terraform plan printed.
    :param success: Whether terraform plan succeeded. If it failed, its plan file is missing or incomplete, so it isn't
        read, and counts the text doesn't have are unknown: the comment reports the failure.
    :param plan_file: The plan file that terraform plan -out wrote, if --tf-plan-file gave one.
    :raise IHPlanError: If the plan file can't be read or interpreted.
    :raise IHParseError: If terraform plan succeeded and its counts can't be read from the text: its Plan line can't be
        read, or it has none and doesn't say there are no changes.
    """

    def __init__(self, stdout: str, success: bool, plan_file: Optional[str] = None):
        if plan_file and success:
            try:
                plan = TFJSONPlan.from_plan_file(plan_file)
            except IHPlanError as err:
                raise IHPlanError(f"Can't read the plan from {plan_file}: {err}") from err
            self._counts, self._resources = plan.counts, plan.resources
            return

        if plan_file:
            LOG.warning(
                "terraform plan failed, so %s isn't read: the plan file of a failed plan is missing or incomplete.",
                plan_file,
            )
        try:
            self._counts, self._resources = parse_plan(stdout)
        except IHParseError as err:
            if success:
                raise IHParseError(f"Can't read the counts from the text of terraform plan: {err}") from err
            LOG.warning("%s The comment shows the counts as unknown.", err)
            self._counts, self._resources = RunResult(None, None, None), RunResult(None, None, None)

        if success and self._counts.add is None:
            raise IHParseError(
                "Can't read the counts from the text of terraform plan: it has no Plan line, and doesn't say there are"
                " no changes."
            )

    @property
    def counts(self) -> RunResult:
        """How many resources the plan imports, adds, changes, destroys and forgets."""
        return self._counts

    @property
    def resources(self) -> RunResult:
        """The addresses of the resources the plan imports, adds, changes, destroys and forgets."""
        return self._resources


@click.command(name="publish")
@click.option("--github-token", help="Personal access token for GitHub.", envvar="GITHUB_TOKEN")
@click.option(
    "--tf-exit-code", help="With what code number the terraform plan command exited.", default=0, show_default=True
)
@click.option(
    "--tf-plan-file",
    help="The plan file that terraform plan -out wrote. The counts and the affected resources come from"
    " terraform show -json of this file, which ih-plan runs in the current directory: the initialized directory"
    " the plan was made in. Without it, they come from the text in TF_PLAN_STDOUT. When --tf-exit-code isn't 0,"
    " the file isn't read.",
    type=click.Path(dir_okay=False),
    default=None,
)
@click.option(
    "--private-gist/--public-gist",
    help="When the comment is too large and the tool needs to publish the comment as a gist,"
    "should it be private or public.",
    default=True,
    show_default=True,
)
@click.argument("repo")
@click.argument("pull_request_number")
@click.argument("tf_plan_stdout", type=click.Path(exists=True))
@click.argument("tf_plan_stderr", type=click.Path(exists=True))
@click.pass_context
def cmd_publish(*args, **kwargs):
    """
    Publish Terraform plan to GitHub pull request.

    Example:

        ih-plan publish --tf-plan-file tf.plan infrahouse8/github-control 33 plan.stdout plan.stderr

    Here:

    \b
        * ``--tf-plan-file tf.plan`` - the plan file that ``terraform plan -out=tf.plan`` wrote.
          The counts and the affected resources come from ``terraform show -json tf.plan``.
          Without it, they come from the text in plan.stdout, which Terraform doesn't promise to keep the same.
        * ``infrahouse8/github-control`` - full repository name.
        * ``33`` - pull request number.
        * ``plan.stdout`` - file with ``terraform plan`` output.
        * ``plan.stderr`` - file with ``terraform plan`` error output.

    """
    ctx = args[0]

    with open(kwargs["tf_plan_stdout"], encoding=DEFAULT_OPEN_ENCODING) as fp_stdout, open(
        kwargs["tf_plan_stderr"], encoding=DEFAULT_OPEN_ENCODING
    ) as fp_stderr:
        stdout = strip_lines(fp_stdout.read(), "::debug::")
        stderr = strip_lines(fp_stderr.read(), "::debug::")

        try:
            summary = PlanSummary(stdout, kwargs["tf_exit_code"] == 0, kwargs["tf_plan_file"])
        except (IHParseError, IHPlanError) as err:
            # Nothing is posted: counts that can't be read could be wrong.
            raise click.ClickException(str(err)) from err

        backend = TFS3Backend(
            ctx.obj["bucket"] or get_bucket(ctx.obj["tf_backend_file"]),
            get_backend_key(ctx.obj["tf_backend_file"]),
        )
        status = TFStatus(
            backend,
            kwargs["tf_exit_code"] == 0,
            summary.counts,
            RunOutput(stdout, stderr),
            affected_resources=summary.resources,
        )
        pull_request = GitHubPR(kwargs["repo"], int(kwargs["pull_request_number"]), github_token=kwargs["github_token"])
        comment = pull_request.find_comment_by_backend(backend)
        if comment:
            pull_request.edit_comment(comment, status.comment, private_gist=kwargs["private_gist"])
        else:
            pull_request.publish_comment(status.comment, private_gist=kwargs["private_gist"])
