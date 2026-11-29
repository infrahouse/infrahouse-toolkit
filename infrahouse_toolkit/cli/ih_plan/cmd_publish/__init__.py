"""
.. topic:: ``ih-plan publish``

    A ``ih-plan publish`` subcommand.

    See ``ih-plan publish --help`` for more details.
"""

from logging import getLogger

import click

from infrahouse_toolkit import DEFAULT_OPEN_ENCODING
from infrahouse_toolkit.cli.lib import get_backend_key, get_bucket
from infrahouse_toolkit.terraform import RunOutput, TFStatus, parse_plan
from infrahouse_toolkit.terraform.backends import TFS3Backend
from infrahouse_toolkit.terraform.exceptions import IHPlanError
from infrahouse_toolkit.terraform.githubpr import GitHubPR
from infrahouse_toolkit.terraform.jsonplan import TFJSONPlan
from infrahouse_toolkit.terraform.status import strip_lines

LOG = getLogger()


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

        if kwargs["tf_plan_file"] and kwargs["tf_exit_code"] == 0:
            try:
                plan = TFJSONPlan.from_plan_file(kwargs["tf_plan_file"])
            except IHPlanError as err:
                raise click.ClickException(f"Can't read the plan from {kwargs['tf_plan_file']}: {err}") from err
            counts, resources = plan.counts, plan.resources
        else:
            if kwargs["tf_plan_file"]:
                LOG.warning(
                    "terraform plan exited with %d, so %s isn't read: the plan file of a failed plan is missing"
                    " or incomplete.",
                    kwargs["tf_exit_code"],
                    kwargs["tf_plan_file"],
                )
            counts, resources = parse_plan(stdout)

        backend = TFS3Backend(
            ctx.obj["bucket"] or get_bucket(ctx.obj["tf_backend_file"]),
            get_backend_key(ctx.obj["tf_backend_file"]),
        )
        status = TFStatus(
            backend,
            kwargs["tf_exit_code"] == 0,
            counts,
            RunOutput(stdout, stderr),
            affected_resources=resources,
        )
        pull_request = GitHubPR(kwargs["repo"], int(kwargs["pull_request_number"]), github_token=kwargs["github_token"])
        comment = pull_request.find_comment_by_backend(backend)
        if comment:
            pull_request.edit_comment(comment, status.comment, private_gist=kwargs["private_gist"])
        else:
            pull_request.publish_comment(status.comment, private_gist=kwargs["private_gist"])
