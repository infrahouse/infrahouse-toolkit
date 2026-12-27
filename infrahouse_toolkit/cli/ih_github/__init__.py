"""
.. topic:: ``ih-github``

    A ``ih-github`` command, GitHub helpers

    See ``ih-github --help`` for more details.
"""

from logging import getLogger

import click
from infrahouse_core.logging import setup_logging

from infrahouse_toolkit.cli.ih_github.cmd_backup import cmd_backup
from infrahouse_toolkit.cli.ih_github.cmd_config_drift_pr import cmd_config_drift_pr
from infrahouse_toolkit.cli.ih_github.cmd_run import cmd_run
from infrahouse_toolkit.cli.ih_github.cmd_runner import cmd_runner
from infrahouse_toolkit.cli.ih_github.cmd_runner_app_token import cmd_runner_app_token
from infrahouse_toolkit.cli.ih_github.cmd_runner_slot_image import cmd_runner_slot_image
from infrahouse_toolkit.cli.ih_github.cmd_runnerd_host import cmd_runnerd_host
from infrahouse_toolkit.cli.ih_github.cmd_scan import cmd_scan

LOG = getLogger()


@click.group(
    "ih-github",
)
@click.option(
    "--debug",
    help="Enable debug logging.",
    is_flag=True,
    default=False,
    show_default=True,
)
@click.version_option()
@click.pass_context
def ih_github(ctx, **kwargs):  # pylint: disable=unused-argument
    """
    Various GitHub helper commands. See ih-github --help for details.
    """
    ctx.obj = {"debug": kwargs["debug"]}
    setup_logging(debug=kwargs["debug"])


for cmd in [
    cmd_run,
    cmd_runner,
    cmd_backup,
    cmd_scan,
    cmd_config_drift_pr,
    cmd_runner_app_token,
    cmd_runner_slot_image,
    cmd_runnerd_host,
]:
    # noinspection PyTypeChecker
    ih_github.add_command(cmd)
