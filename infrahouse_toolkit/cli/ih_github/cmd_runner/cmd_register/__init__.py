"""
.. topic:: ``ih-github runner register``

    A ``ih-github runner register`` subcommand.

    See ``ih-github runner register --help`` for more details.
"""

import logging
import math
import sys
from subprocess import CalledProcessError
from typing import Any, Optional

import click
from botocore.exceptions import BotoCoreError, ClientError
from infrahouse_core.aws.exceptions import IHSecretNotFound
from infrahouse_core.aws.secretsmanager import Secret
from infrahouse_core.registration_token_delivery import (
    IHAlreadyRegistered,
    IHTokenDeliveryException,
    RegistrationTokenReceiver,
)
from infrahouse_core.registration_token_delivery.receiver import DEFAULT_WAIT_SECONDS
from requests import RequestException

from infrahouse_toolkit.github_runner.exceptions import IHRunnerRegistrationError
from infrahouse_toolkit.github_runner.registration import RunnerRegistration

LOG = logging.getLogger()
AR_URL = "https://github.com/actions/runner/releases/download/v2.314.1/actions-runner-linux-x64-2.314.1.tar.gz"

#: The registration token delivered over SSM, encrypted to a key the instance made.
DELIVERY_SSM = "ssm"
#: The registration token in the Secrets Manager secret named by the runner group's ``--registration-token-secret``.
DELIVERY_SECRET = "secret"
#: A registration token the GitHub API issues for the runner group's ``--github-token``.
DELIVERY_GITHUB = "github"


class FiniteSeconds(click.FloatRange):
    """
    A number of seconds, zero or more and finite: :class:`click.FloatRange` lets ``nan`` and ``inf`` through.
    """

    name = "seconds"

    def convert(self, value: Any, param: Optional[click.Parameter], ctx: Optional[click.Context]) -> float:
        """
        Convert the value to a float, and fail on ``nan``, ``inf`` and negative numbers.

        :param value: The value.
        :type value: Any
        :param param: The parameter.
        :type param: click.Parameter
        :param ctx: The context.
        :type ctx: click.Context
        :return: The number of seconds.
        :rtype: float
        """
        seconds = super().convert(value, param, ctx)
        if not math.isfinite(seconds):
            self.fail(f"{value!r} is not a finite number of seconds.", param, ctx)
        return seconds


@click.command(
    name="register",
)
@click.option(
    "--actions-runner-code-path",
    help=f"Path to a directory with the actions-runner code. You can download it from {AR_URL}",
    show_default=True,
    default="/tmp/actions-runner-linux",
)
@click.option(
    "--label",
    help="Add a label to the runner.",
    multiple=True,
)
@click.option(
    "--registration-token-delivery",
    type=click.Choice([DELIVERY_SSM, DELIVERY_SECRET, DELIVERY_GITHUB]),
    default=None,
    help=f"How the registration token reaches the runner. {DELIVERY_SSM}: the pool's registration Lambda delivers "
    f"it over SSM, encrypted to a key the instance makes (needs root). {DELIVERY_SECRET}: it is in the secret given "
    f"with the runner group's --registration-token-secret, deleted after the registration. {DELIVERY_GITHUB}: the "
    f"GitHub API issues it for --github-token and --org. "
    f"[default: {DELIVERY_SECRET} when --registration-token-secret is given, {DELIVERY_GITHUB} otherwise]",
)
@click.option(
    "--registration-token-wait",
    type=FiniteSeconds(min=0),
    default=None,
    help=f"With --registration-token-delivery {DELIVERY_SSM}: how long to wait for the delivery, in seconds. "
    f"[default: {DEFAULT_WAIT_SECONDS}]",
)
@click.option(
    "--runner-user",
    default=None,
    help="The user config.sh runs as, with that user's groups and umask 022, so that the runner's files are that "
    f"user's. Needs root, unless it's the current user. Required with --registration-token-delivery {DELIVERY_SSM}, "
    "which runs as root. [default: the current user]",
)
@click.argument("URL")
@click.pass_context
def cmd_register(ctx, **kwargs):
    """
    Register a self-hosted runner. A given URL can be either org or a repo address.

    The registration token reaches config.sh only in the environment variable ACTIONS_RUNNER_INPUT_TOKEN, never in
    its command line. With --registration-token-delivery ssm, the command runs as root and config.sh as
    --runner-user, and a runner that registered with a delivered token already is a success.
    """
    secret_name = ctx.obj["registration_token_secret"]
    wait_seconds = kwargs["registration_token_wait"]
    delivery = kwargs["registration_token_delivery"] or (DELIVERY_SECRET if secret_name else DELIVERY_GITHUB)

    if delivery == DELIVERY_SECRET and not secret_name:
        ctx.fail(
            f"--registration-token-delivery {DELIVERY_SECRET} needs the runner group's --registration-token-secret."
        )
    if delivery != DELIVERY_SECRET and secret_name:
        ctx.fail(f"--registration-token-secret contradicts --registration-token-delivery {delivery}.")
    if delivery != DELIVERY_SSM and wait_seconds is not None:
        ctx.fail(f"--registration-token-wait applies only to --registration-token-delivery {DELIVERY_SSM}.")
    if delivery == DELIVERY_SSM and not kwargs["runner_user"]:
        # The ssm path runs as root; config.sh as root would leave root-owned runner files.
        ctx.fail(f"--registration-token-delivery {DELIVERY_SSM} needs --runner-user, the user the runner runs as.")

    registration = RunnerRegistration(
        kwargs["actions_runner_code_path"], kwargs["url"], kwargs["label"], runner_user=kwargs["runner_user"]
    )
    try:
        if delivery == DELIVERY_SSM:
            registration.register_with_delivery(
                RegistrationTokenReceiver(wait_seconds=DEFAULT_WAIT_SECONDS if wait_seconds is None else wait_seconds)
            )
        elif delivery == DELIVERY_SECRET:
            registration.register_with_secret(Secret(secret_name))
        else:
            registration.register_with_github(ctx.obj["org"], ctx.obj["github_token"])

    except IHAlreadyRegistered as err:
        LOG.info("%s Nothing to do.", err)

    except (
        BotoCoreError,
        ClientError,
        IHRunnerRegistrationError,
        IHSecretNotFound,
        IHTokenDeliveryException,
        RequestException,
    ) as err:
        LOG.error("Can't register the runner: %s", err)
        sys.exit(1)

    except CalledProcessError as err:
        LOG.error("config.sh failed with exit code %s.", err.returncode)
        sys.exit(1)
