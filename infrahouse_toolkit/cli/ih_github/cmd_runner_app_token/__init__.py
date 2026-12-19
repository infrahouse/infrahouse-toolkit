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
      key's region is the ARN's, and must be one that botocore puts in the ``aws`` partition: botocore would call
      another partition's KMS for a region of China's, such as ``cn-north-1``. The check reads botocore's own data of
      the partitions' regions, and no AWS profile or configuration.
    - ``--org``: the organization. The token is of the App's installation in it.

    **What it does.** It asks GitHub for the token of the App's installation in the organization, with the
    permission ``organization_self_hosted_runners: write`` and no other, and for no repositories in particular,
    through infrahouse-core's ``GitHubAppTokenSource`` and ``KMSSigner``: KMS signs the App's JWT, and the private key
    never leaves KMS. GitHub expires the token after an hour.

    **Output.** One line on stdout: the token, and a newline. Nothing else is ever on stdout.

    **Logs.** None. While the command checks ``--kms-key-arn``'s region and asks for the token, no log record is made:
    not by the toolkit and not by a library, at any level, whatever a logger's own level or handlers. So ``--debug``
    adds nothing to this command. ``ih-github`` sends INFO records to stdout, which is the token's alone here. And at
    DEBUG, PyGithub logs GitHub's answers, the token among them, and botocore logs KMS's, the signature of the App's
    JWT among them.

    **The token** is on stdout and nowhere else: not on stderr, and in no log record, environment variable, argument
    or file.

    **Failures** print nothing on stdout and one line on stderr, ``Error:`` and what failed, and exit 1. That line is
    all of stderr, with ``--debug`` too:

    - KMS didn't sign the App's JWT: it refused to (the role may not sign with the key, the key is disabled), or it
      couldn't be called (no credentials, no connection, an AWS profile that doesn't exist, a config or credentials
      file that botocore can't read).
    - The App has no installation in the organization.
    - GitHub gave no token: it refused the App's JWT or the request for the token, or didn't answer.
    - GitHub's answers can't be used: one isn't what its API documents, in its body, its status or a header, or it
      holds no token of visible ASCII characters.

    The line is made of the command's own words and inputs, and of GitHub's HTTP status, a known error code of KMS's
    or the name of an error's class. It never has text from GitHub's or AWS's answers, which no error of the command
    holds or chains.

    A value of the wrong form, or a missing option, exits 2 before anything is signed or sent. If botocore can't read
    its own data of the partitions, to check ``--kms-key-arn``'s region, the command fails with one line and exit 1,
    and nothing is signed or sent: only a broken installation of botocore does that.
"""

import re

import click
import requests
from botocore.exceptions import BotoCoreError, ClientError
from github import BadAttributeException, GithubException
from infrahouse_core.github import GitHubAppTokenSource, GitHubTokenSource, KMSSigner

from infrahouse_toolkit.cli.ih_github.exceptions import (
    IHRunnerAppJWTNotSigned,
    IHRunnerAppNotInstalled,
    IHRunnerAppTokenError,
    IHRunnerAppTokenNotGranted,
    IHRunnerAppTokenUnusable,
)
from infrahouse_toolkit.cli.ih_github.params import KMS_KEY_ARN, ORGANIZATION
from infrahouse_toolkit.cli.ih_github.silence import NoLogging


class RunnerAppToken:  # pylint: disable=too-few-public-methods
    """
    The installation token of the runner App, the GitHub App that registers and removes an organization's self-hosted
    runners, for the App's installation in one organization.

    :meth:`mint` asks GitHub for it with :attr:`PERMISSIONS` and for no repositories in particular, through
    infrahouse-core's ``GitHubAppTokenSource`` and ``KMSSigner``: KMS signs the App's JWT, and the App's private key
    never leaves KMS.

    A runner with this token receives any job of the organization, so the token leaves :meth:`mint` as its return
    value and in no other way:

    - No log record is made while it runs: it asks for the token in a :class:`NoLogging` block, in which every call
      of every logger does nothing, whatever the logger's level and handlers, a library's own handler among them. At
      DEBUG, PyGithub logs GitHub's answers, the token among them, and botocore logs KMS's, the signature of the App's
      JWT among them.
    - No error it raises has text from GitHub's or AWS's answers, in its message or in a cause: the message is made
      here, of the constructor's arguments, an HTTP status, an error code in :attr:`KMS_ERROR_CODES` or the name of
      an error's class, and the error under it isn't chained.

    :param app_id: The App's ID.
    :type app_id: int
    :param kms_key_arn: The ARN of the KMS key that holds the App's private key, or of an alias of that key. The
        ARN's fourth field is the key's region.
    :type kms_key_arn: str
    :param organization: The organization the App is installed in.
    :type organization: str
    """

    #: The error codes that ``kms:Sign`` documents, and common ones of every AWS API. An error's code is in a message
    #: only if it is one of them: any other is text of AWS's answer.
    KMS_ERROR_CODES = frozenset(
        {
            "AccessDeniedException",
            "DependencyTimeoutException",
            "DisabledException",
            "DryRunOperationException",
            "ExpiredTokenException",
            "IncompleteSignature",
            "InternalFailure",
            "InvalidGrantTokenException",
            "InvalidKeyUsageException",
            "InvalidSignatureException",
            "KMSInternalException",
            "KMSInvalidStateException",
            "KeyUnavailableException",
            "NotFoundException",
            "RequestExpired",
            "ServiceUnavailable",
            "ThrottlingException",
            "UnrecognizedClientException",
            "ValidationException",
        }
    )
    #: What infrahouse-core, PyGithub, requests and urllib3 raise for an answer of GitHub's that isn't what GitHub's
    #: API documents, in its body, its status or its headers. :meth:`_ask` catches them around its one call of the
    #: token source, where they are GitHub's failure; anywhere else such an error is a bug.
    #:
    #: - ``AssertionError``: PyGithub checks the shape of a list of installations with ``assert``.
    #: - ``AttributeError``: PyGithub reads a refusal whose body isn't a JSON object, or whose ``message`` isn't a
    #:   string.
    #: - ``BadAttributeException``: PyGithub's error for a token that isn't a string.
    #: - ``KeyError`` and ``TypeError``: infrahouse-core and PyGithub read an answer of another shape.
    #: - ``OverflowError`` and ``ValueError``: a header that should be a number isn't one, such as an
    #:   ``X-RateLimit-Reset`` of ``1e309`` or ``abc``, or a ``Link`` header doesn't parse. Both of json's and requests'
    #:   ``JSONDecodeError``, for a body that isn't JSON, are ``ValueError``, and so is requests' ``InvalidHeader``,
    #:   for a ``Retry-After`` that urllib3 can't read.
    #: - ``RecursionError``: PyGithub asks again on each 202, every two seconds, by calling itself, with no limit.
    MALFORMED_ANSWER_ERRORS = (
        AssertionError,
        AttributeError,
        BadAttributeException,
        KeyError,
        OverflowError,
        RecursionError,
        TypeError,
        ValueError,
    )
    #: What the token may do: register and remove the organization's self-hosted runners. Nothing else, even if the
    #: App is later given more.
    PERMISSIONS = {"organization_self_hosted_runners": "write"}
    #: A token that can be one line of stdout, and the value of a header: visible ASCII characters only.
    USABLE_TOKEN = re.compile(r"[!-~]+")

    def __init__(self, app_id: int, kms_key_arn: str, organization: str) -> None:
        self._app_id = app_id
        self._kms_key_arn = kms_key_arn
        self._organization = organization

    # --- Public methods ---

    def mint(self) -> str:
        """
        Ask GitHub for a new token. No log record is made meanwhile.

        :return: The token: visible ASCII characters, so one line. GitHub expires it after an hour.
        :rtype: str
        :raises IHRunnerAppJWTNotSigned: If KMS refused to sign the App's JWT, or botocore couldn't call it.
        :raises IHRunnerAppNotInstalled: If the App has no installation in the organization.
        :raises IHRunnerAppTokenNotGranted: If GitHub refused the App's JWT or the request for the token, or didn't
            answer.
        :raises IHRunnerAppTokenUnusable: If an answer of GitHub's isn't what its API documents, or holds no token
            of visible ASCII characters.
        :raises RuntimeError: A subclass of it, such as ``NotImplementedError``: a bug, raised as it is.
        """
        with NoLogging():
            token = self._ask()
        # PyGithub gives None for an answer without a token. Printed, it would be the token runnerd sends to GitHub.
        if not isinstance(token, str) or not self.USABLE_TOKEN.fullmatch(token):
            raise IHRunnerAppTokenUnusable(
                f"GitHub's answer to {self._request} holds no usable token: a token is a string of visible ASCII"
                " characters. What it holds instead isn't shown."
            )
        return token

    # --- Private properties ---

    @property
    def _request(self) -> str:
        """
        :return: What GitHub is asked for, for an error's message.
        :rtype: str
        """
        return f"App {self._app_id}'s request for a token for {self._organization}"

    @property
    def _source(self) -> GitHubTokenSource:
        """
        :return: The App as a token source. KMS signs its JWTs with the key, in the region the key's ARN names.
        :rtype: GitHubTokenSource
        """
        region = self._kms_key_arn.split(":")[3]
        return GitHubAppTokenSource(self._app_id, KMSSigner(self._kms_key_arn, region=region))

    # --- Private methods ---

    def _ask(self) -> object:
        """
        Ask the source for the token, and turn each way it can fail into the error that names it.

        The errors under those hold text of GitHub's and AWS's answers: PyGithub's has GitHub's whole answer,
        requests' the reason GitHub gave with a status, botocore's AWS's message, and PyGithub's error for a token
        that isn't a string has what GitHub sent instead. So none is quoted, and none is chained.

        :return: What the source gave as the token. It isn't checked yet.
        :rtype: object
        :raises IHRunnerAppJWTNotSigned: If KMS refused to sign the App's JWT, or botocore couldn't call it.
        :raises IHRunnerAppNotInstalled: If the App has no installation in the organization.
        :raises IHRunnerAppTokenNotGranted: If GitHub refused the App's JWT or the request for the token, or didn't
            answer.
        :raises IHRunnerAppTokenUnusable: If an answer of GitHub's isn't what its API documents.
        :raises RuntimeError: A subclass of it, such as ``NotImplementedError``: a bug, raised as it is.
        """
        source = self._source
        signing = f"KMS didn't sign the JWT of App {self._app_id} with {self._kms_key_arn}"
        try:
            return source.installation_token(self._organization, permissions=self.PERMISSIONS)
        except ClientError as err:
            raise IHRunnerAppJWTNotSigned(f"{signing}: {self._kms_error(err)}.") from None
        except BotoCoreError as err:
            raise IHRunnerAppJWTNotSigned(f"{signing}: botocore couldn't call it, {type(err).__name__}.") from None
        except GithubException as err:
            raise IHRunnerAppTokenNotGranted(self._refusal(err.status)) from None
        except self.MALFORMED_ANSWER_ERRORS as err:
            raise IHRunnerAppTokenUnusable(
                f"GitHub's answers to {self._request} can't be used: one isn't what GitHub's API documents"
                f" ({type(err).__name__}). What it holds isn't shown."
            ) from None
        except requests.HTTPError as err:
            if err.response is None:
                raise IHRunnerAppTokenNotGranted(self._unanswered(err)) from None
            raise IHRunnerAppTokenNotGranted(self._refusal(err.response.status_code)) from None
        except requests.RequestException as err:
            raise IHRunnerAppTokenNotGranted(self._unanswered(err)) from None
        except RuntimeError as err:
            # infrahouse-core raises a plain RuntimeError when the App has no installation in the organization. Its
            # subclasses (NotImplementedError, RecursionError) are bugs: they keep their traceback.
            if type(err) is not RuntimeError:  # pylint: disable=unidiomatic-typecheck
                raise
            raise IHRunnerAppNotInstalled(
                f"App {self._app_id} has no installation in the organization {self._organization}."
            ) from None

    def _kms_error(self, err: ClientError) -> str:
        """
        :param err: KMS's refusal, from botocore.
        :type err: ClientError
        :return: The error's code if it is one of :attr:`KMS_ERROR_CODES`. Otherwise words that say it isn't shown.
        :rtype: str
        """
        code = err.response.get("Error", {}).get("Code")
        if isinstance(code, str) and code in self.KMS_ERROR_CODES:
            return code
        return "an error whose code isn't one that kms:Sign documents, so it isn't shown"

    def _refusal(self, status: int) -> str:
        """
        :param status: The HTTP status GitHub answered with.
        :type status: int
        :return: The message of the error for a request that GitHub refused.
        :rtype: str
        """
        return f"GitHub refused {self._request}: it answered HTTP {int(status)}."

    def _unanswered(self, err: requests.RequestException) -> str:
        """
        :param err: requests' error for a request that got no answer.
        :type err: requests.RequestException
        :return: The message of the error for it, with the name of the error's class and none of its text.
        :rtype: str
        """
        return f"GitHub didn't answer {self._request}: {type(err).__name__}."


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
    "the ARN's, a region of the aws partition.",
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

    Nothing is logged while the token is asked for, so --debug adds nothing here: ih-github logs INFO on stdout, and
    the libraries log GitHub's answer, the token in it, at DEBUG. The token is on stdout only: in no log, environment
    variable, argument or file.

    If it can't get the token, it prints nothing on stdout and one line on stderr that says what failed, and exits
    1: KMS didn't sign the App's JWT, the App has no installation in --org, GitHub gave no token, or its answers
    can't be used. The line has no text from GitHub's or AWS's answers. A value of the wrong form exits 2 before
    anything is signed.
    """
    try:
        token = RunnerAppToken(app_id, kms_key_arn, org).mint()
    except IHRunnerAppTokenError as err:
        raise click.ClickException(str(err)) from err
    click.echo(token)
