"""
.. topic:: ``ih-github config-drift-pr``

    A ``ih-github config-drift-pr`` subcommand: opens an environment's drift pull request, or pushes a new commit to
    the open one, as the GitHub App ``infrahouse-config-drift``, so that CI plans it. GitHub starts no workflow for
    what a job's ``GITHUB_TOKEN`` pushes or opens, but it does for what an App does.

    A drift workflow's second job runs it, after the drift check found changes and after the job assumed the role
    that may sign with the App's private key in KMS, ``ih-tf-config-drift-<repository>``:

    .. code-block:: bash

        ih-github config-drift-pr --branch config-drift/production --environment production

    **Inputs.** Each is an option, or the environment variable that the drift workflow or GitHub Actions sets:

    - ``--app-id``, ``CONFIG_DRIFT_APP_ID``: the App's ID.
    - ``--kms-alias-arn``, ``CONFIG_DRIFT_KMS_ALIAS_ARN``: the ARN of the alias of the KMS key that holds the App's
      private key. The key's region is the ARN's.
    - ``--repository``, ``GITHUB_REPOSITORY``: the repository, ``owner/name``.
    - ``--sha``, ``GITHUB_SHA``: the commit the drift check planned.
    - ``--branch``: the environment's drift branch. It must be ``config-drift/<something>``: with no pull request
      open from it, it is moved by force, so it can never be ``main`` or another branch.
    - ``--environment``: the environment's name, for the commit and the pull request.
    - ``--run-id``, ``GITHUB_RUN_ID``, and ``--run-attempt``, ``GITHUB_RUN_ATTEMPT``: the drift check's workflow run,
      linked from the commit and the pull request as ``https://github.com/<repository>/actions/runs/<id>/attempts/<n>``.

    **What it does.** It gets the App's installation token for the repository only, with ``contents``, ``issues`` and
    ``pull_requests`` write, through infrahouse-core's ``GitHubAppTokenSource`` and ``KMSSigner``: the key never
    leaves KMS, and a token that reaches more than asked is revoked. Then, through GitHub's REST API, with no
    checkout:

    - If a pull request from the branch is open, and its head is in this repository (a fork's branch of the same name
      doesn't count), it creates an empty commit on top of the branch and moves the branch to it as a fast forward,
      so that CI plans the environment again.
    - Otherwise it checks that the repository has the label ``config-drift``, creates an empty commit on ``--sha``,
      moves the branch to it by force (creating it if need be), and opens a pull request into ``main`` with that
      label.

    The commits have no author or committer of their own, so GitHub makes them the App's bot's,
    ``infrahouse-config-drift[bot]``. Their texts are those of github-control's drift workflow.

    **Output.** One line on stdout: ``Opened <url>``, or ``Pushed a new commit to pull request #<n> (<branch>), so
    that CI plans <environment> again: <url>``.

    **The token** never leaves the process: it isn't printed or logged, with ``--debug`` too, and is in no
    environment variable, argument, file or URL.

    **Failures** are logged on stderr, with what failed and what was pushed, and exit 1:

    - No token (KMS, AWS or GitHub refused, or the token reaches more than asked): nothing is pushed.
    - No ``config-drift`` label in the repository, when a pull request is to be opened: nothing is pushed.
      github-control creates the label in the repositories that have a drift workflow.
    - The branch moved under the open pull request: the fast forward is refused; re-run the drift check.
    - The branch was pushed but the pull request couldn't be opened: re-run the drift check, which moves the branch
      again and opens it.
    - The pull request opened but couldn't be labelled: the error names it.

    A value of the wrong form exits 2, before anything is requested.
"""

import sys
from logging import getLogger

import click
from infrahouse_core.github import GitHubAppTokenSource, KMSSigner

from infrahouse_toolkit.cli.ih_github.params import (
    COMMIT_SHA,
    DRIFT_BRANCH,
    ENVIRONMENT_NAME,
    KMS_ALIAS_ARN,
    REPOSITORY,
)
from infrahouse_toolkit.config_drift.drift_check import DriftCheck
from infrahouse_toolkit.config_drift.exceptions import IHConfigDriftError
from infrahouse_toolkit.config_drift.pull_request import ConfigDriftPullRequest

LOG = getLogger(__name__)


@click.command(name="config-drift-pr", short_help="Open or update the drift pull request as the GitHub App.")
@click.option(
    "--app-id",
    envvar="CONFIG_DRIFT_APP_ID",
    show_envvar=True,
    type=click.IntRange(min=1),
    required=True,
    help="The ID of the GitHub App that opens the pull request, infrahouse-config-drift.",
)
@click.option(
    "--kms-alias-arn",
    envvar="CONFIG_DRIFT_KMS_ALIAS_ARN",
    show_envvar=True,
    type=KMS_ALIAS_ARN,
    required=True,
    help="The ARN of the alias of the KMS key that holds the App's private key. The key's region is the ARN's.",
)
@click.option(
    "--repository",
    envvar="GITHUB_REPOSITORY",
    show_envvar=True,
    type=REPOSITORY,
    required=True,
    help="The repository, owner/name. The token reaches it only.",
)
@click.option(
    "--sha",
    envvar="GITHUB_SHA",
    show_envvar=True,
    type=COMMIT_SHA,
    required=True,
    help="The commit the drift check planned. A new pull request's commit goes on top of it.",
)
@click.option(
    "--branch",
    type=DRIFT_BRANCH,
    required=True,
    help="The environment's drift branch, config-drift/<environment>. With no pull request open from it, it is "
    "moved by force.",
)
@click.option(
    "--environment",
    type=ENVIRONMENT_NAME,
    required=True,
    help="The environment's name, for the commit and the pull request.",
)
@click.option(
    "--run-id",
    envvar="GITHUB_RUN_ID",
    show_envvar=True,
    type=click.IntRange(min=1),
    required=True,
    help="The drift check's workflow run, linked from the commit and the pull request.",
)
@click.option(
    "--run-attempt",
    envvar="GITHUB_RUN_ATTEMPT",
    show_envvar=True,
    type=click.IntRange(min=1),
    default=1,
    show_default=True,
    help="The run's attempt.",
)
def cmd_config_drift_pr(**kwargs) -> None:
    """
    Open the drift pull request of an environment, or push a new commit to the open one, as a GitHub App.

    It needs AWS credentials that may call kms:Sign on the App's key: ih-tf-config-drift-<repository>'s, in a drift
    workflow. It gets the App's installation token for --repository only, with contents, issues and pull_requests
    write, and works through GitHub's REST API, with no checkout:

    \b
    - If a pull request from --branch in --repository is open (a fork's
      doesn't count): an empty commit on top of the branch, as a fast
      forward, so that CI plans again.
    - Otherwise: an empty commit on --sha, --branch moved to it by force,
      and a pull request into main with the label config-drift, which
      must exist in the repository.

    \b
    It prints what it did, with the pull request's URL:
        ih-github config-drift-pr --branch config-drift/production \\
            --environment production

    The token is never printed or logged, with --debug too, and is in no environment variable, argument, file or
    URL. The commits have no author of their own, so GitHub makes them the App's bot's. Any failure is logged with
    what failed and what was pushed, and exits 1. If the token can't be had, nothing is pushed.
    """
    alias_arn = kwargs["kms_alias_arn"]
    # KMS_ALIAS_ARN checked the form: arn:aws:kms:<region>:<account>:alias/<name>.
    region = alias_arn.split(":")[3]
    pull_request = ConfigDriftPullRequest(
        GitHubAppTokenSource(kwargs["app_id"], KMSSigner(alias_arn, region=region)),
        DriftCheck(
            repository=kwargs["repository"],
            environment=kwargs["environment"],
            branch=kwargs["branch"],
            sha=kwargs["sha"],
            run_id=kwargs["run_id"],
            run_attempt=kwargs["run_attempt"],
        ),
    )
    try:
        click.echo(pull_request.open_or_update())
    except IHConfigDriftError as err:
        LOG.error(err)
        sys.exit(1)
