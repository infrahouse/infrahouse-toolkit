"""
.. topic:: ``ih-github runner-app-token``

    A ``ih-github runner-app-token`` subcommand: prints an installation token of the runner App, the GitHub App that
    registers and removes an organization's self-hosted runners, and nothing else. It is for runnerd's
    ``token_command``: runnerd runs the command each time it calls GitHub's API, takes the whole of its stdout as the
    token, and stores nothing.

    A runnerd host runs it with its instance role, which may sign with the App's private key in KMS; a job in a slot
    can't reach that role. In runnerd's configuration the command is an argument list:

    .. code-block:: json

        {
            "token_command": [
                "ih-github", "runner-app-token",
                "--app-id", "123456",
                "--kms-key-arn", "arn:aws:kms:us-west-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab",
                "--org", "example-org"
            ]
        }

    **Inputs.** Each is an option, and all three are required. None comes from an environment variable: the argument
    list is the whole request.

    - ``--app-id``: the App's ID.
    - ``--kms-key-arn``: the ARN of the KMS key that holds the App's private key, or of an alias of that key. The
      key's region is the ARN's.
    - ``--org``: the organization. The token is of the App's installation in it.

    **What it does.** It asks GitHub for the token of the App's installation in the organization, with the
    permission ``organization_self_hosted_runners: write`` and no other, and for no repositories in particular,
    through infrahouse-core's ``GitHubAppTokenSource`` and ``KMSSigner``: KMS signs the App's JWT, and the private key
    never leaves KMS. GitHub expires the token after an hour.

    **Output.** One line on stdout: the token, and a newline. Nothing else is ever on stdout, with ``--debug`` too.
    ``ih-github`` sends INFO log records to stdout; while this command runs they go to stderr, where the warnings and
    errors are, whether the toolkit or a library logs them.

    **The token** is on stdout and nowhere else: not on stderr, and in no log record, environment variable, argument
    or file. At DEBUG, PyGithub logs GitHub's answers, the token among them, and botocore logs KMS's, the JWT's
    signature among them. The command keeps both libraries' loggers above DEBUG, so ``--debug`` shows the other
    loggers' DEBUG records only, on stderr.

    **Failures** print nothing on stdout and one line on stderr, ``Error:`` and what failed, and exit 1:

    - KMS didn't sign the App's JWT: it refused to (the role may not sign with the key, the key is disabled), or it
      couldn't be called (no credentials, no connection).
    - The App has no installation in the organization.
    - GitHub gave no token: it refused the App's JWT or the request for the token, or couldn't be reached. The line
      has GitHub's status and message.
    - GitHub's answer holds no token that can be printed: one of visible ASCII characters. What it holds instead is
      never shown.

    A value of the wrong form, or a missing option, exits 2 before anything is signed or sent.
"""

import re
import sys
from logging import DEBUG, INFO, StreamHandler, getLogger

import click
from botocore.exceptions import BotoCoreError, ClientError
from github import BadAttributeException, GithubException
from infrahouse_core.github import GitHubAppTokenSource, KMSSigner
from requests import RequestException

from infrahouse_toolkit.cli.ih_github.exceptions import (
    IHRunnerAppJWTNotSigned,
    IHRunnerAppNotInstalled,
    IHRunnerAppTokenError,
    IHRunnerAppTokenNotGranted,
    IHRunnerAppTokenUnusable,
)
from infrahouse_toolkit.cli.ih_github.params import KMS_KEY_ARN, ORGANIZATION

LOG = getLogger(__name__)

#: What the token may do: register and remove the organization's self-hosted runners. Nothing else, even if the App
#: is later given more.
PERMISSIONS = {"organization_self_hosted_runners": "write"}
#: The loggers of the libraries that log HTTP bodies at DEBUG: PyGithub logs GitHub's answers, the installation token
#: among them, and botocore logs KMS's, the signature of the App's JWT among them.
BODY_LOGGERS = ("github", "botocore")
#: A token that can be one line of stdout, and the value of a header: visible ASCII characters only.
USABLE_TOKEN = re.compile(r"[!-~]+")


def _github_answer(err: GithubException) -> str:
    """
    :param err: GitHub's refusal of a request, from PyGithub.
    :return: The status GitHub answered with, and its message if it gave one: never the whole body of its answer.
    """
    message = err.data.get("message") if isinstance(err.data, dict) else None
    return f"{err.status}: {message}" if isinstance(message, str) else str(err.status)


def _installation_token(app_id: int, kms_key_arn: str, organization: str) -> str:
    """
    Get the installation token of the App's installation in an organization, with :data:`PERMISSIONS` and for no
    repositories in particular, through infrahouse-core's ``GitHubAppTokenSource`` and ``KMSSigner``: the App's
    private key never leaves KMS.

    :param app_id: The App's ID.
    :param kms_key_arn: The ARN of the KMS key that holds the App's private key, or of an alias of that key. The
        key's region is the ARN's.
    :param organization: The organization.
    :return: The token: visible ASCII characters, so one line.
    :raises IHRunnerAppJWTNotSigned: If KMS refused to sign the App's JWT, or botocore couldn't call it: no
        credentials, no connection.
    :raises IHRunnerAppNotInstalled: If the App has no installation in the organization.
    :raises IHRunnerAppTokenNotGranted: If GitHub refused the App's JWT or the request for the token, or couldn't be
        reached.
    :raises IHRunnerAppTokenUnusable: If GitHub's answer holds no token of visible ASCII characters.
    :raises RuntimeError: A subclass of it, such as ``NotImplementedError``: a bug, raised as it is.
    """
    # KMS_KEY_ARN checked the form: arn:aws:kms:<region>:<account>:key/<key ID>, or ...:alias/<name>.
    region = kms_key_arn.split(":")[3]
    LOG.debug(
        "Asking GitHub for an installation token of App %s in %s, with a JWT that KMS signs with %s in %s.",
        app_id,
        organization,
        kms_key_arn,
        region,
    )
    source = GitHubAppTokenSource(app_id, KMSSigner(kms_key_arn, region=region))
    unusable = (
        f"GitHub's answer to App {app_id}'s request for a token for {organization} holds no usable token: a token is"
        " a string of visible ASCII characters. What it holds instead isn't shown."
    )
    # None of the errors below has a token in its message, BadAttributeException aside: a failed request has none
    # to give, and infrahouse-core puts none in its own.
    try:
        token = source.installation_token(organization, permissions=PERMISSIONS)
    except (BotoCoreError, ClientError) as err:
        raise IHRunnerAppJWTNotSigned(
            _one_line(f"KMS didn't sign the JWT of App {app_id} with {kms_key_arn}: {err}")
        ) from err
    except GithubException as err:
        raise IHRunnerAppTokenNotGranted(
            _one_line(f"GitHub refused App {app_id} a token for {organization}: it answered {_github_answer(err)}")
        ) from err
    except RequestException as err:
        raise IHRunnerAppTokenNotGranted(
            _one_line(f"GitHub gave App {app_id} no token for {organization}: {err}")
        ) from err
    except BadAttributeException:
        # PyGithub's error for a token that isn't a string holds what GitHub sent instead: it isn't chained.
        raise IHRunnerAppTokenUnusable(unusable) from None
    except RuntimeError as err:
        # infrahouse-core raises a plain RuntimeError when the App has no installation in the organization, and its
        # message says so. Its subclasses (NotImplementedError, RecursionError) are bugs: they keep their traceback.
        if type(err) is not RuntimeError:  # pylint: disable=unidiomatic-typecheck
            raise
        raise IHRunnerAppNotInstalled(_one_line(str(err))) from err
    # PyGithub gives None for an answer without a token. Printed, it would be the token runnerd sends to GitHub.
    if not isinstance(token, str) or not USABLE_TOKEN.fullmatch(token):
        raise IHRunnerAppTokenUnusable(unusable)
    return token


def _keep_bodies_out_of_logs() -> None:
    """
    Keep the loggers of :data:`BODY_LOGGERS` above DEBUG, so that neither the token nor the JWT's signature is ever
    in a log record, with ``--debug`` too. A logger that is above DEBUG already keeps its level.

    The records come from the libraries' child loggers, ``github.Requester`` and ``botocore.parsers`` among them.
    Those have no level of their own, so they take their parent's.
    """
    for name in BODY_LOGGERS:
        logger = getLogger(name)
        if logger.getEffectiveLevel() <= DEBUG:
            logger.setLevel(INFO)


def _keep_logs_off_stdout() -> None:
    """
    Send to stderr the log records that would go to stdout, which is the token's alone.

    ``setup_logging()``, which the ``ih-github`` group calls, sends INFO records to stdout: the toolkit's, and the
    libraries', such as PyGithub's of a request it retries. Its handlers are the root logger's, and no other logger
    has a handler for stdout, so the root logger's handlers for stdout are pointed at stderr. They keep their levels,
    filters and format: with and without ``--debug``, the same records are logged, all of them on stderr.
    """
    for handler in getLogger().handlers:
        if isinstance(handler, StreamHandler) and handler.stream is sys.stdout:
            handler.setStream(sys.stderr)


def _one_line(text: str) -> str:
    """
    :param text: An error's message, which may quote another's.
    :return: The message on one line: each run of whitespace, line breaks among it, is one space.
    """
    return " ".join(text.split())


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

    It is for runnerd's token_command, which takes the whole of stdout as the token. It needs AWS credentials that
    may call kms:Sign on the App's key: a runnerd host's role. KMS signs the App's JWT, and GitHub gives the token of
    the App's installation in --org, with the permission organization_self_hosted_runners: write and no other.

    \b
    stdout is the token and a newline:
        ih-github runner-app-token --app-id 123456 --org example-org \\
            --kms-key-arn arn:aws:kms:us-west-1:123456789012:alias/example

    Log records never go to stdout here, INFO ones among them: they go to stderr. The token is in none of them, with
    --debug too, and in no environment variable, argument or file.

    If it can't get the token, it prints nothing on stdout and one line on stderr that says what failed, and exits
    1: KMS didn't sign the App's JWT, the App has no installation in --org, GitHub gave no token, or its answer holds
    none that can be printed. A value of the wrong form exits 2 before anything is signed.
    """
    # First, before anything can be logged: stdout is the token's alone, and no log record holds the token.
    _keep_logs_off_stdout()
    _keep_bodies_out_of_logs()
    try:
        token = _installation_token(app_id, kms_key_arn, org)
    except IHRunnerAppTokenError as err:
        raise click.ClickException(str(err)) from err
    click.echo(token)
