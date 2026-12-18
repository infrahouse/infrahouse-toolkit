"""
.. topic:: ``ih-github runner-app-token``

    A ``ih-github runner-app-token`` subcommand: prints an installation token of the runner App, the GitHub App that
    registers and removes an organization's self-hosted runners.

    See ``ih-github runner-app-token --help`` for more details.
"""

import sys
from logging import DEBUG, INFO, StreamHandler, getLogger

import click
from infrahouse_core.github import GitHubAppTokenSource, KMSSigner

from infrahouse_toolkit.cli.ih_github.params import KMS_KEY_ARN, ORGANIZATION

LOG = getLogger(__name__)

#: What the token may do: register and remove the organization's self-hosted runners. Nothing else, even if the App
#: is later given more.
PERMISSIONS = {"organization_self_hosted_runners": "write"}
#: The loggers of the libraries that log HTTP bodies at DEBUG: PyGithub logs GitHub's answers, the installation token
#: among them, and botocore logs KMS's, the signature of the App's JWT among them.
BODY_LOGGERS = ("github", "botocore")


def _keep_bodies_out_of_logs() -> None:
    """
    Keep the loggers of :data:`BODY_LOGGERS` above DEBUG, so that neither the token nor the JWT's signature is ever
    in a log record, with ``--debug`` too. A logger that is above DEBUG already keeps its level.

    The records come from the libraries' child loggers, ``github.Requester`` and ``botocore.parsers`` among them.
    Those have no level of their own, so they take their parent's.
    """
    for name in BODY_LOGGERS:
        logger = getLogger(name)
        if logger.getEffectiveLevel() <= DEBUG:
            logger.setLevel(INFO)


def _keep_logs_off_stdout() -> None:
    """
    Send to stderr the log records that would go to stdout, which is the token's alone.

    ``setup_logging()``, which the ``ih-github`` group calls, sends INFO records to stdout: the toolkit's, and the
    libraries', such as PyGithub's of a request it retries. Its handlers are the root logger's, and no other logger
    has a handler for stdout, so the root logger's handlers for stdout are pointed at stderr. They keep their levels,
    filters and format: with and without ``--debug``, the same records are logged, all of them on stderr.
    """
    for handler in getLogger().handlers:
        if isinstance(handler, StreamHandler) and handler.stream is sys.stdout:
            handler.setStream(sys.stderr)


@click.command(name="runner-app-token", short_help="Print an installation token of the runner GitHub App.")
@click.option(
    "--app-id",
    type=click.IntRange(min=1),
    required=True,
    help="The ID of the runner App, the GitHub App that registers the organization's self-hosted runners.",
)
@click.option(
    "--kms-key-arn",
    type=KMS_KEY_ARN,
    required=True,
    help="The ARN of the KMS key that holds the App's private key, or of an alias of that key. The key's region is "
    "the ARN's.",
)
@click.option(
    "--org",
    type=ORGANIZATION,
    required=True,
    help="The GitHub organization. The token is of the App's installation in it.",
)
def cmd_runner_app_token(app_id: int, kms_key_arn: str, org: str) -> None:
    """
    Print an installation token of the runner GitHub App, and nothing else.

    It needs AWS credentials that may call kms:Sign on the App's key. It gets the token of the App's installation in
    --org, with the permission organization_self_hosted_runners: write and no other, and prints it on stdout,
    followed by a newline.
    """
    # First, before anything can be logged: stdout is the token's alone, and no log record holds the token.
    _keep_logs_off_stdout()
    _keep_bodies_out_of_logs()
    # KMS_KEY_ARN checked the form: arn:aws:kms:<region>:<account>:key/<key ID>, or ...:alias/<name>.
    region = kms_key_arn.split(":")[3]
    LOG.debug(
        "Asking GitHub for an installation token of App %s in %s, with a JWT that KMS signs with %s in %s.",
        app_id,
        org,
        kms_key_arn,
        region,
    )
    source = GitHubAppTokenSource(app_id, KMSSigner(kms_key_arn, region=region))
    click.echo(source.installation_token(org, permissions=PERMISSIONS))
