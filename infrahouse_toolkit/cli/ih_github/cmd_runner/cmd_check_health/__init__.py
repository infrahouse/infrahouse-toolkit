"""
.. topic:: ``ih-github runner check-health``

    A ``ih-github runner check-health`` subcommand.

    See ``ih-github runner check-health --help`` for more details.
"""

import logging
import sys

import click

from infrahouse_toolkit.github_runner.exceptions import IHRunnerHealthCheckError
from infrahouse_toolkit.github_runner.health_check import Decision, RunnerHealthCheck

LOG = logging.getLogger()


@click.command(
    name="check-health",
)
@click.option(
    "--disk-usage-threshold",
    help="How much of the root disk can be used in % before the instance is considered unhealthy.",
    default=99.0,
    show_default=True,
)
@click.option(
    "--disk-usage-critical-threshold",
    help="How much of the root disk can be used in % before an instance with a running job is drained. "
    "It can't be below --disk-usage-threshold. Without it, such an instance is never drained.",
    type=float,
    default=None,
)
def cmd_check_health(**kwargs) -> None:
    """
    Check if the runner on this instance is healthy, and act if it isn't.

    If the actions-runner service isn't active, the instance is marked as Unhealthy in its autoscaling group,
    which replaces it. Otherwise it depends on the root disk, and on whether a job is running:

    \b
    Root disk is over                Idle instance    Instance with a job
    -------------------------------  ---------------  -------------------
    --disk-usage-threshold           marked Unhealthy left alone
    --disk-usage-critical-threshold  marked Unhealthy drained

    To drain an instance, the check starts the systemd unit gha-drain.service, which waits for the job to end and
    then has the instance replaced. The check itself never stops the runner, because that cancels the job. If it
    can't tell whether a job is running, it treats the instance as one with a job.

    Every run writes one line to syslog, tagged gha-check-health: what the check found and what it decided. A
    healthy run prints nothing.

    Exit code is zero if healthy. Otherwise, 1.
    """
    threshold, critical_threshold = kwargs["disk_usage_threshold"], kwargs["disk_usage_critical_threshold"]
    if critical_threshold is not None and critical_threshold < threshold:
        raise click.UsageError(
            f"--disk-usage-critical-threshold ({critical_threshold:g}) can't be below "
            f"--disk-usage-threshold ({threshold:g})."
        )
    try:
        decision = RunnerHealthCheck(threshold, critical_threshold).run()
    except IHRunnerHealthCheckError as err:
        LOG.error(err)
        sys.exit(1)
    if decision is not Decision.HEALTHY:
        sys.exit(1)
