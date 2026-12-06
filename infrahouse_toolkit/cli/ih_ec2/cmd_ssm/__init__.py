"""
.. topic:: ``ih-ec2 ssm``

    A ``ih-ec2 ssm`` subcommand.

    See ``ih-ec2 ssm --help`` for more details.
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


@click.command(name="ssm")
@click.argument("instance_id", type=INSTANCE_ID)
@click.pass_context
def cmd_ssm(ctx: click.Context, instance_id: str) -> None:
    """
    Open a shell on an EC2 instance with Session Manager.

    It starts a session with the default shell document, as aws ssm start-session --target INSTANCE_ID does. The
    session ends when you exit the shell. Ctrl-C goes to the remote shell.

    It exits with session-manager-plugin's exit code, or 1 when the session can't be started.

    Needs AWS's session-manager-plugin on PATH. To install it, see

    \b
    https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html
    """
    setup_logging(debug=ctx.obj["debug"])
    session = SSMSession(ctx.obj["aws_session"].client("ssm"), profile=ctx.obj["aws_profile"])
    try:
        exit_code = session.shell(instance_id)
    except (IHSessionManagerPluginError, ClientError) as err:
        LOG.error(err)
        sys.exit(1)
    sys.exit(exit_code)
