"""
.. topic:: ``ih-ec2 exec``

    A ``ih-ec2 exec`` subcommand.

    See ``ih-ec2 exec --help`` for more details.
"""

import sys
from logging import WARNING, getLogger

import click
from infrahouse_core.aws.ec2_instance import EC2Instance
from infrahouse_core.logging import setup_logging

from infrahouse_toolkit.aws.exceptions import IHRemoteCommandError
from infrahouse_toolkit.aws.remote_command import RemoteCommand
from infrahouse_toolkit.cli.ih_ec2.params import INSTANCE_ID, SHELL_COMMAND

LOG = getLogger(__name__)

# The exit code when there is no exit code of the command to exit with, as ssh exits 255 when ssh itself fails.
NO_EXIT_CODE = 255


@click.command(name="exec", short_help="Run a shell command on an EC2 instance with SSM.")
@click.argument("instance_id", type=INSTANCE_ID)
@click.argument("command", type=SHELL_COMMAND)
@click.option(
    "--timeout",
    help="Seconds to wait for COMMAND to finish.",
    type=click.IntRange(1, RemoteCommand.EXECUTION_TIMEOUT),
    default=60,
    show_default=True,
)
@click.pass_context
def cmd_exec(ctx: click.Context, instance_id: str, command: str, timeout: int) -> None:
    """
    Run COMMAND on an EC2 instance with SSM Run Command, and print its output.

    COMMAND is one shell command line, run with the AWS-RunShellScript document. Quote it as one argument, and join
    several steps with &&. Put -- before it, so that it can start with a dash:

    \b
        ih-ec2 exec i-0123456789abcdef0 -- 'uname -r'
        ih-ec2 exec i-0123456789abcdef0 --timeout 600 -- 'dnf upgrade -y kernel && rpm -q kernel'

    The command's stdout goes to stdout and its stderr to stderr, and ih-ec2 exec exits with the command's exit
    code. SSM returns only the first 24,000 characters of stdout and the first 8,000 of stderr: longer output is
    cut.

    ih-ec2 exec exits 255 when there is no exit code: --timeout ran out; SSM reports none (the command timed out
    or was cancelled on the instance, or never started there); or no result came back, because the instance is
    terminated or shutting down, AWS refused a request, or AWS couldn't be reached.

    --timeout counts from when SSM accepts the command; delivering it to an instance whose SSM agent isn't
    connected is retried for up to 600 seconds before that. When --timeout runs out, ih-ec2 exec stops waiting,
    but the command isn't stopped: it runs until it finishes or reaches AWS-RunShellScript's executionTimeout,
    3600 seconds. So --timeout is at most 3600. The error says which wait ran out, and gives the command ID once
    SSM accepted the command, to check on it or cancel it.

    Warnings and errors go to stderr, such as the retries while the instance's SSM agent isn't connected. Unlike ssm
    and tunnel, exec doesn't need session-manager-plugin. --debug shows its progress and the command ID too.
    """
    debug = ctx.obj["debug"]
    setup_logging(debug=debug)
    if not debug:
        # setup_logging() sends INFO to stdout, which is the command's stdout here. Without --debug, INFO isn't
        # logged at all; warnings and errors still go to stderr.
        getLogger().setLevel(WARNING)
    remote_command = RemoteCommand(
        EC2Instance(instance_id=instance_id, session=ctx.obj["aws_session"]), timeout, debug=debug
    )
    try:
        result = remote_command.run(command)
        result.echo()
        sys.exit(result.exit_code)
    except IHRemoteCommandError as err:
        LOG.error(err)
        sys.exit(NO_EXIT_CODE)
