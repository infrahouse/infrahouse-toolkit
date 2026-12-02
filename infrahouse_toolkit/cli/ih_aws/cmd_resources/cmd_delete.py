"""
.. topic:: ``ih-aws resources delete``

    A ``ih-aws resources delete`` subcommand.

    See ``ih-aws resources delete --help`` for more details.
"""

import sys
from logging import getLogger

import click
from botocore.exceptions import ClientError

from infrahouse_toolkit.aws.resource_deletion import (
    DEFAULT_MAX_WAIT,
    DeletionPlan,
    ResourceDeleter,
)
from infrahouse_toolkit.aws.resource_discovery import (
    find_resources_by_tags,
    resource_for_arn,
)
from infrahouse_toolkit.cli.ih_aws.cmd_resources.tag_filters import build_tag_filters

LOG = getLogger(__name__)


@click.command(name="delete")
@click.option(
    "--tag",
    "-t",
    "tags",
    multiple=True,
    help="Tag filter as key=value or just key (any value).  May be repeated; multiple tags use AND logic.",
)
@click.option(
    "--service",
    default=None,
    help="Shorthand for --tag service=VALUE.",
)
@click.option(
    "--environment",
    default=None,
    help="Shorthand for --tag environment=VALUE.",
)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    default=False,
    help="Non-interactive mode — delete all matching resources without prompting.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Show the resources in the order they would be deleted, without deleting anything.",
)
@click.option(
    "--max-wait",
    type=click.IntRange(min=0),
    default=DEFAULT_MAX_WAIT,
    show_default=True,
    help="Seconds the run may spend waiting, in all: for terminated instances, and between the passes that retry "
    "what failed.  0 makes one pass, without waiting.",
)
@click.pass_context
def cmd_delete(  # pylint: disable=too-many-arguments
    ctx: click.Context, tags: tuple, service: str, environment: str, yes: bool, dry_run: bool, max_wait: int
) -> None:
    """
    Delete AWS resources matching the given tag filters.

    Resources are deleted in dependency order, dependents first: auto
    scaling groups (force-deleted, with their instances), ECS services and
    clusters, EC2 instances, Lambda functions, listener rules and listeners,
    load balancers, target groups, EFS file systems, network interfaces,
    volumes, security group rules and security groups, launch templates and
    key pairs, then IAM and everything else, KMS keys last.  Before going on
    past the instances, the command waits for the instances it terminated to
    reach the terminated state: until then they hold their volumes, network
    interfaces and security groups.

    What fails is retried in further passes, 15, 30, then every 60 seconds,
    until nothing is left to retry or --max-wait is used up: raise --max-wait
    to outwait a slow dependency, such as the network interfaces of a deleted
    Lambda function.  A resource that is already gone, or already being
    deleted, isn't deleted again.  The run ends with the resources left and
    the last error for each.

    By default the command asks about each resource, in deletion order,
    before deleting any; q quits without deleting anything.  Use --yes to skip
    prompts or --dry-run to show the order without deleting.

    Auto scaling groups are found with the Auto Scaling API, since the
    Resource Groups Tagging API doesn't return them.  A load balancer
    listener's default rule isn't listed: it is deleted with its listener.
    A security group that orphaned Lambda network interfaces keep in use is
    deleted after removing them; if it is still in use, the error names the
    network interfaces and the security groups that hold it.  A data volume
    is force-detached; a root volume can't be: the command waits for its
    instance to terminate (up to 10 minutes, on top of --max-wait), or fails
    it if the instance isn't terminating.  A volume that EC2 deletes with its
    instance (DeleteOnTermination) isn't deleted again.  KMS keys are
    scheduled for deletion, with a 7-day waiting period.

    Exit status: 1 if a resource's deletion failed, or if discovery failed; 0
    otherwise.  Resources declined at the prompt, resources already being
    deleted, resources with no class to delete them (listed as left) and
    quitting with q don't make it 1.
    """
    tag_filters = build_tag_filters(tags, service, environment)
    if not tag_filters:
        raise click.UsageError("At least one tag filter is required.  Use --tag, --service, or --environment.")

    aws_session = ctx.obj["aws_session"]

    try:
        resources = find_resources_by_tags(aws_session, tag_filters, verify=True)
    except ClientError as exc:
        LOG.error("AWS error: %s", exc)
        sys.exit(1)

    existing = [r for r in resources if r["exists"]]
    if not existing:
        click.echo("No existing resources found.")
        return

    click.echo(f"Found {len(existing)} resource(s) to delete.\n")

    plan = DeletionPlan(
        existing, lambda arn: resource_for_arn(arn, region=aws_session.region_name, session=aws_session)
    )
    if dry_run:
        click.echo("Dry run — the resources would be deleted in this order:\n")
        plan.describe(click.echo)
        return

    if not yes and not plan.confirm(lambda text: click.prompt(text, type=str, default="n"), click.echo):
        click.echo("Quitting deletion mode; nothing was deleted.")
        return

    to_delete = plan.to_delete
    if to_delete:
        click.echo(f"Deleting {len(to_delete)} resource(s) in dependency order.\n")
        ResourceDeleter(aws_session, max_wait, click.echo).delete(to_delete)
    plan.summarize(click.echo)
    if plan.failed:
        sys.exit(1)
