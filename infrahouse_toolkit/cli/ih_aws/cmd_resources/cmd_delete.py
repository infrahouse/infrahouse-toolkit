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
@click.option(
    "--force-secrets/--no-force-secrets",
    default=True,
    show_default=True,
    help="Delete Secrets Manager secrets without a recovery window (ForceDeleteWithoutRecovery), so that their "
    "names can be used again at once.  --no-force-secrets schedules their deletion instead, with the 30-day "
    "recovery window; a secret already scheduled for deletion then counts as deletion in progress.",
)
@click.pass_context
def cmd_delete(  # pylint: disable=too-many-arguments,too-many-locals
    ctx: click.Context,
    tags: tuple,
    service: str,
    environment: str,
    yes: bool,
    dry_run: bool,
    max_wait: int,
    force_secrets: bool,
) -> None:
    """
    Delete AWS resources matching the given tag filters.

    Resources are deleted in dependency order, dependents first: auto
    scaling groups (force-deleted, with their instances), ECS services and
    clusters, EC2 instances, Lambda functions, EMR Serverless applications,
    RDS clusters and instances, listener rules and listeners, load balancers,
    target groups, EFS file systems, VPC endpoints and flow logs, NAT
    gateways, network interfaces, volumes, security group rules and security
    groups, DB subnet groups, elastic IPs, internet gateways, subnets, route
    tables, VPCs, launch templates and key pairs, Cognito user pools (with
    their domains), then IAM and everything else, KMS keys last.  Before going on past the instances, the command
    waits for the instances it terminated to reach the terminated state:
    until then they hold their volumes, network interfaces and security
    groups.

    What fails is retried in further passes, 15, 30, then every 60 seconds,
    until nothing is left to retry or --max-wait is used up: raise --max-wait
    to outwait a slow dependency, such as the network interfaces of a deleted
    Lambda function or an RDS instance being deleted.  A resource that is
    already gone, or already being deleted, isn't deleted again.  A failure
    that waiting can't fix isn't retried: it is reported at once, with the
    reason, and the run ends when nothing else is left to retry.  Those are
    a VPC's default security group (CannotDelete), deletion protection, a
    secret whose owner role can't be assumed or is denied the delete too, and
    a security group that an RDS instance, or an EC2 instance by its primary
    network interface, holds when the run doesn't delete it and it isn't
    being deleted.  So is a Cognito user pool with deletion protection
    active: the command never turns it off.  Any other failure is retried.
    The run ends with the resources left and the last error for each.  A
    throttled AWS call ("Rate exceeded") is retried by the AWS
    client itself, with backoff, up to 10 attempts in all (botocore's
    adaptive retry mode), before it fails a resource.

    By default the command asks about each resource, in deletion order,
    before deleting any; q quits without deleting anything.  Use --yes to skip
    prompts or --dry-run to show the order without deleting.

    A resource found by its tags that AWS no longer has is counted as already
    gone.  A resource of a type the command has no class for can be neither
    checked nor deleted: it is listed at the end, under "Not checked", and
    may already be deleted, since the Resource Groups Tagging API keeps
    returning some resources after they are gone.

    Auto scaling groups are found with the Auto Scaling API, since the
    Resource Groups Tagging API doesn't return them.  A load balancer
    listener's default rule isn't listed: it is deleted with its listener.
    Nor are a VPC's default security group, main route table and default
    network ACL: they are deleted with the VPC.  An internet gateway is
    detached before it is deleted.  RDS instances and clusters are deleted
    without a final snapshot; one with deletion protection on fails, and the
    protection is left on.  So does an Aurora instance whose cluster has
    deletion protection on.
    A security group that orphaned Lambda network interfaces keep in use is
    deleted after removing them; if it is still in use, the error names the
    network interfaces and the security groups that hold it.  A data volume
    is force-detached; a root volume can't be: it fails until its instance
    is terminated, and is retried within --max-wait while the instance is
    shutting down.  EC2 instances are waited for to terminate, and NAT
    gateways (deleted by the run or already deleting) are waited for to be
    deleted within --max-wait before their dependents are tried.  A volume that EC2 deletes with its instance
    (DeleteOnTermination) isn't deleted again.  A started EMR Serverless
    application is stopped, and waited for up to 120 seconds, before it is
    deleted; one still being created, starting or stopping fails, and is
    retried within --max-wait.  KMS keys are scheduled for deletion, with a
    7-day waiting period.

    Secrets are deleted without a recovery window, also those an earlier
    run scheduled for deletion (see --no-force-secrets).  When a secret's
    own resource policy denies the delete (the infrahouse/secret/aws
    module's policy denies account admins), the delete is retried once as
    the role in the secret's owner tag, assumed with the --aws-profile
    credentials.  Only an IAM role in the secret's own account
    is assumed; if there is none, or it can't be assumed, the secret fails
    with a message naming the role.

    Exit status: 1 if a resource's deletion failed, or if discovery failed; 0
    otherwise.  Resources declined at the prompt, resources already being
    deleted, resources not checked (no resource class) and quitting with q
    don't make it 1.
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

    if not resources:
        click.echo("No existing resources found.")
        return

    tags_by_arn = {r["arn"]: r["tags"] for r in resources}
    plan = DeletionPlan(
        resources,
        lambda arn: resource_for_arn(
            arn,
            region=aws_session.region_name,
            session=aws_session,
            tags=tags_by_arn[arn],
            force_secrets=force_secrets,
        ),
    )
    found = f"Found {len(plan.to_delete)} resource(s) to delete"
    if plan.gone:
        found += f"; {len(plan.gone)} already gone"
    if plan.not_checked:
        found += f"; {len(plan.not_checked)} not checked (no resource class), listed at the end"
    click.echo(f"{found}.\n")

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
