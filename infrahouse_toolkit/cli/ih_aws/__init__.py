"""
.. topic:: ``ih-aws``

    A group of commands to work with AWS.

    See ``ih-aws --help`` for more details.
"""

import sys
from logging import getLogger

import click
from botocore.exceptions import NoRegionError
from infrahouse_core.aws import get_aws_session
from infrahouse_core.aws.config import AWSConfig
from infrahouse_core.logging import setup_logging

from infrahouse_toolkit.aws.client_config import AWSClientConfig
from infrahouse_toolkit.cli.ih_aws.cmd_autoscaling import cmd_autoscaling
from infrahouse_toolkit.cli.ih_aws.cmd_credentials import cmd_credentials
from infrahouse_toolkit.cli.ih_aws.cmd_ecs import cmd_ecs
from infrahouse_toolkit.cli.ih_aws.cmd_resources import cmd_resources

AWS_DEFAULT_REGION = "us-west-1"
LOG = getLogger(__name__)


@click.group()
@click.option(
    "--debug",
    help="Enable debug logging.",
    is_flag=True,
    default=False,
    show_default=True,
)
@click.option(
    "--verbose",
    help="Print INFO and WARNING level messages.",
    is_flag=True,
    default=False,
    show_default=True,
)
@click.option(
    "--aws-profile",
    help="AWS profile name for authentication.",
    type=click.Choice(AWSConfig().profiles),
    default=None,
    show_default=True,
)
@click.option(
    "--aws-region",
    help="AWS region to use.",
    type=click.Choice(AWSConfig().regions),
    show_default=True,
    default=None,
)
@click.version_option()
@click.pass_context
def ih_aws(ctx, **kwargs):
    """
    AWS helpers.

    AWS clients created from the session that --aws-profile and --aws-region give retry a throttled call
    themselves, in botocore's adaptive retry mode, 10 attempts in all.  This overrides AWS_RETRY_MODE,
    AWS_MAX_ATTEMPTS and the retry settings in the AWS config file.  autoscaling scale-in and autoscaling
    mark-unhealthy don't use that session: their clients keep botocore's default retries.
    """
    setup_logging(debug=kwargs["debug"], quiet=not kwargs["verbose"])
    aws_profile = kwargs["aws_profile"]
    aws_region = kwargs["aws_region"]
    aws_config = AWSConfig()

    try:
        ctx.obj = {
            "debug": kwargs["debug"],
            "aws_session": AWSClientConfig.apply(get_aws_session(aws_config, aws_profile, aws_region)),
            "aws_config": aws_config,
            "aws_profile": aws_profile,
            "aws_region": aws_region,
        }
    except NoRegionError as err:
        LOG.error(err)
        LOG.error("Use the --aws-region option to specify the AWS region.")
        sys.exit(1)


for cmd in [
    cmd_credentials,
    cmd_ecs,
    cmd_autoscaling,
    cmd_resources,
]:
    # noinspection PyTypeChecker
    ih_aws.add_command(cmd)
