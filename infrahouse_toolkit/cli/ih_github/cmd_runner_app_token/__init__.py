"""
.. topic:: ``ih-github runner-app-token``

    A ``ih-github runner-app-token`` subcommand: prints an installation token of the runner App, the GitHub App that
    registers and removes an organization's self-hosted runners.

    See ``ih-github runner-app-token --help`` for more details.
"""

import click
from infrahouse_core.github import GitHubAppTokenSource, KMSSigner

from infrahouse_toolkit.cli.ih_github.params import KMS_KEY_ARN, ORGANIZATION

#: What the token may do: register and remove the organization's self-hosted runners. Nothing else, even if the App
#: is later given more.
PERMISSIONS = {"organization_self_hosted_runners": "write"}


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
    # KMS_KEY_ARN checked the form: arn:aws:kms:<region>:<account>:key/<key ID>, or ...:alias/<name>.
    region = kms_key_arn.split(":")[3]
    source = GitHubAppTokenSource(app_id, KMSSigner(kms_key_arn, region=region))
    click.echo(source.installation_token(org, permissions=PERMISSIONS))
