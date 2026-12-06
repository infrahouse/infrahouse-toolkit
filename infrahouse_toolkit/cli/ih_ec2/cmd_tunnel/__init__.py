"""
.. topic:: ``ih-ec2 tunnel``

    A ``ih-ec2 tunnel`` subcommand.

    See ``ih-ec2 tunnel --help`` for more details.
"""

import sys
from logging import getLogger

import click
from botocore.exceptions import ClientError
from infrahouse_core.logging import setup_logging

from infrahouse_toolkit.aws.exceptions import IHSessionManagerPluginError
from infrahouse_toolkit.aws.ssm_session import SSMSession
from infrahouse_toolkit.cli.ih_ec2.params import INSTANCE_ID

LOG = getLogger(__name__)


@click.command(name="tunnel", short_help="Forward a local port to a port on an EC2 instance.")
@click.argument("instance_id", type=INSTANCE_ID)
@click.option(
    "--local-port",
    help="Port on this machine to listen on.",
    type=click.IntRange(1, 65535),
    default=2222,
    show_default=True,
)
@click.option(
    "--remote-port",
    help="Port on the instance to forward connections to.",
    type=click.IntRange(1, 65535),
    default=22,
    show_default=True,
)
@click.pass_context
def cmd_tunnel(ctx: click.Context, instance_id: str, local_port: int, remote_port: int) -> None:
    """
    Forward a local port to a port on an EC2 instance with Session Manager.

    It starts an AWS-StartPortForwardingSession session: connections to --local-port on this machine reach
    --remote-port on the instance. By default, local port 2222 reaches the instance's SSH port, 22:

    \b
        ih-ec2 tunnel i-0123456789abcdef0
        ssh -p 2222 USER@localhost

    The tunnel stays open until Ctrl-C. It exits with session-manager-plugin's exit code, or 1 when the session
    can't be started.

    Needs AWS's session-manager-plugin on PATH. To install it, see

    \b
    https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html
    """
    setup_logging(debug=ctx.obj["debug"])
    session = SSMSession(ctx.obj["aws_session"].client("ssm"), profile=ctx.obj["aws_profile"])
    try:
        exit_code = session.forward_port(instance_id, remote_port=remote_port, local_port=local_port)
    except (IHSessionManagerPluginError, ClientError) as err:
        LOG.error(err)
        sys.exit(1)
    sys.exit(exit_code)
