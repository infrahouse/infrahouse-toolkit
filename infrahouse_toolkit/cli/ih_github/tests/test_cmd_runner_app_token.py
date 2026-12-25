"""
Tests for ``ih-github runner-app-token`` (SEC-94), through click's runner, with the real ``setup_logging()``.

The token source is a stub, :class:`FakeTokenSource`, or infrahouse-core's own against a fake of GitHub's App API,
:class:`FakeGitHubApp`, with a fake signer in KMS's place. Some tests run the command in a process of its own.

Nothing here reaches GitHub or AWS. Every value that looks like a credential is fake, and the AWS account in the ARNs
is AWS's documented example account.
"""

import contextlib
import inspect
import json
import logging
import os
import re
import subprocess
import sys
import traceback
from importlib import import_module
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple, Type
from unittest import mock
from urllib.parse import urlsplit

import pytest
import requests
import responses
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    DataNotFoundError,
    EndpointConnectionError,
    NoCredentialsError,
)
from click.testing import CliRunner, Result
from github import BadAttributeException, GithubException
from infrahouse_core.github import GitHubTokenSource

from infrahouse_toolkit.cli.ih_github import ih_github
from infrahouse_toolkit.cli.ih_github.exceptions import (
    IHRunnerAppJWTNotSigned,
    IHRunnerAppNotInstalled,
    IHRunnerAppTokenError,
    IHRunnerAppTokenNotGranted,
    IHRunnerAppTokenUnusable,
)

#: A fake installation token. Long and unique, so that a search for it can't match by accident, and not shaped like a
#: real one (``ghs_...``), so that no secret scanner takes it for one. The tests also put it in every text of GitHub's
#: and AWS's answers that a failure could show.
SENTINEL_TOKEN = "fake-installation-token-sentinel-3c9e1a7b5d2f4086"

APP_ID = 123456
ORGANIZATION = "example-org"
KMS_KEY_ARN = "arn:aws:kms:us-west-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"
KMS_MULTI_REGION_KEY_ARN = "arn:aws:kms:us-east-2:123456789012:key/mrk-1234abcd12ab34cd56ef1234567890ab"
KMS_ALIAS_ARN = "arn:aws:kms:eu-central-1:123456789012:alias/github-app-example"
#: An alias's ARN whose alias name, ``alias/`` included, has the 256 characters that KMS allows at most.
KMS_LONGEST_ALIAS_ARN = f"arn:aws:kms:ap-southeast-2:123456789012:alias/{'a' * 250}"
#: The one permission the token is requested with.
PERMISSIONS = {"organization_self_hosted_runners": "write"}

#: A fake signature of the App's JWT, as KMS would return it. Unique, like :data:`SENTINEL_TOKEN`.
SENTINEL_SIGNATURE = "fake-kms-signature-sentinel-8d2b6f4a1c9e7035"
#: Records that a noisy token source logs: an INFO one of the toolkit, PyGithub's INFO one of a request it retries,
#: and urllib3's WARNING one of a connection it retries.
TOOLKIT_INFO = "An INFO record of the toolkit."
LIBRARY_INFO = "Request GET /app/installations failed with 502: Bad Gateway"
LIBRARY_WARNING = "Retrying (Retry(total=4)) after connection broken by 'ReadTimeoutError': /app/installations"
#: The loggers that the libraries log answers on at DEBUG, and their parents. The ``logs`` fixture sets each of them
#: to DEBUG itself: a child's own level counts, whatever its parent's.
ANSWER_LOGGERS = ("botocore", "botocore.parsers", "github", "github.Requester")

API = "https://api.github.com"
#: The App JWT that :class:`FakeSigner` signs, and the App's installation in :data:`ORGANIZATION`.
FAKE_JWT = "fake-header.fake-payload.fake-signature"
INSTALLATION_ID = 42
#: The requests of the App: for its installations, for one installation, and for an installation's token.
INSTALLATIONS = ("GET", "/app/installations")
INSTALLATION = ("GET", f"/app/installations/{INSTALLATION_ID}")
TOKEN = ("POST", f"/app/installations/{INSTALLATION_ID}/access_tokens")

#: The command's line for each failure. Each is made of the command's own words and inputs.
REQUEST = f"App {APP_ID}'s request for a token for {ORGANIZATION}"
NOT_SIGNED = f"KMS didn't sign the JWT of App {APP_ID} with {KMS_KEY_ARN}"
UNKNOWN_KMS_ERROR = f"{NOT_SIGNED}: an error whose code isn't one that kms:Sign documents, so it isn't shown."
NOT_INSTALLED = f"App {APP_ID} has no installation in the organization {ORGANIZATION}."
REFUSED = f"GitHub refused {REQUEST}: it answered HTTP"
UNANSWERED = f"GitHub didn't answer {REQUEST}"
#: ``MALFORMED.format(name)`` is the line for an answer that raised the error of that class's name.
MALFORMED = (
    f"GitHub's answers to {REQUEST} can't be used: one isn't what GitHub's API documents ({{}}). What it holds isn't"
    " shown."
)
UNUSABLE = (
    f"GitHub's answer to {REQUEST} holds no usable token: a token is a string of visible ASCII characters. What it"
    " holds instead isn't shown."
)

#: A program that runs the command in a process as ``ih-github`` does, with the token source a noisy
#: :class:`FakeTokenSource` that fails if ``fail`` is set. Like PyGithub up to 2.10 when it is imported, it gives the
#: ``github`` logger a handler of its own for stderr; and it sets :data:`ANSWER_LOGGERS` to DEBUG.
PROGRAM = """
import logging
from unittest import mock

from botocore.exceptions import NoCredentialsError

from infrahouse_toolkit.cli.ih_github import ih_github
from infrahouse_toolkit.cli.ih_github.tests.test_cmd_runner_app_token import ANSWER_LOGGERS, CMD, FakeTokenSource

logging.getLogger("github").addHandler(logging.StreamHandler())
for name in ANSWER_LOGGERS:
    logging.getLogger(name).setLevel(logging.DEBUG)
source = FakeTokenSource(noisy=True, error=NoCredentialsError() if {fail!r} else None)
with mock.patch.object(CMD, "KMSSigner"), mock.patch.object(CMD, "GitHubAppTokenSource", return_value=source):
    ih_github({arguments!r})
"""

#: The command's module. mock.patch() can't find it by name: ih_github's attributes are the click commands.
CMD = import_module("infrahouse_toolkit.cli.ih_github.cmd_runner_app_token")
#: The ih-github group's module, which calls setup_logging().
GROUP = import_module("infrahouse_toolkit.cli.ih_github")
#: The module of ih-github's parameter types, whose KMS_KEY_ARN looks the region's partition up with botocore's data.
PARAMS = import_module("infrahouse_toolkit.cli.ih_github.params")

#: The ways an AWS configuration can be one that botocore can't use, by :meth:`AWSConfiguration.break_it`, and the
#: class of botocore's error for each.
BROKEN_AWS_CONFIGURATIONS = {
    "missing-profile": "ProfileNotFound",
    "config-not-ini": "ConfigParseError",
    "credentials-not-ini": "ConfigParseError",
}


class AnswerError:
    """
    Makes the errors that the libraries under the token source raise for an answer of GitHub's or AWS's, each with
    :data:`SENTINEL_TOKEN` in every text that comes from the answer.
    """

    @staticmethod
    def github(status: int) -> GithubException:
        """
        :param status: The HTTP status of GitHub's answer.
        :return: PyGithub's error for a request that GitHub refused, with the answer's body.
        """
        return GithubException(status, {"message": f"Refused: {SENTINEL_TOKEN}", "token": SENTINEL_TOKEN})

    @staticmethod
    def http(status: int) -> requests.HTTPError:
        """
        :param status: The HTTP status of GitHub's answer.
        :return: requests' error for it, as ``raise_for_status()`` makes it: with the answer and its reason.
        """
        response = requests.Response()
        response.status_code = status
        response.reason = SENTINEL_TOKEN
        return requests.HTTPError(f"{status} Client Error: {SENTINEL_TOKEN} for url: {API}", response=response)

    @staticmethod
    def kms(code: str) -> ClientError:
        """
        :param code: The error's code in KMS's answer.
        :return: botocore's error for a signature that KMS refused, with the answer's message.
        """
        return ClientError({"Error": {"Code": code, "Message": f"Refused:\n{SENTINEL_TOKEN}"}}, "Sign")


#: What a token source can fail with, the error that names the failure, and the command's line for it.
FAILURES: Dict[str, Tuple[Exception, Type[IHRunnerAppTokenError], str]] = {
    "kms-refused": (
        AnswerError.kms("AccessDeniedException"),
        IHRunnerAppJWTNotSigned,
        f"{NOT_SIGNED}: AccessDeniedException.",
    ),
    "kms-key-disabled": (
        AnswerError.kms("DisabledException"),
        IHRunnerAppJWTNotSigned,
        f"{NOT_SIGNED}: DisabledException.",
    ),
    "kms-error-unknown": (AnswerError.kms(SENTINEL_TOKEN), IHRunnerAppJWTNotSigned, UNKNOWN_KMS_ERROR),
    "kms-error-without-a-code": (ClientError({}, "Sign"), IHRunnerAppJWTNotSigned, UNKNOWN_KMS_ERROR),
    "no-credentials": (
        NoCredentialsError(),
        IHRunnerAppJWTNotSigned,
        f"{NOT_SIGNED}: botocore couldn't call it, NoCredentialsError.",
    ),
    "kms-unreachable": (
        EndpointConnectionError(endpoint_url=f"https://kms.us-west-1.amazonaws.com/{SENTINEL_TOKEN}"),
        IHRunnerAppJWTNotSigned,
        f"{NOT_SIGNED}: botocore couldn't call it, EndpointConnectionError.",
    ),
    "botocore-error": (
        BotoCoreError(msg=SENTINEL_TOKEN),
        IHRunnerAppJWTNotSigned,
        f"{NOT_SIGNED}: botocore couldn't call it, BotoCoreError.",
    ),
    "not-installed": (RuntimeError(f"No installation: {SENTINEL_TOKEN}"), IHRunnerAppNotInstalled, NOT_INSTALLED),
    "jwt-refused": (AnswerError.github(401), IHRunnerAppTokenNotGranted, f"{REFUSED} 401."),
    "token-refused": (AnswerError.github(422), IHRunnerAppTokenNotGranted, f"{REFUSED} 422."),
    "installation-not-read": (AnswerError.http(404), IHRunnerAppTokenNotGranted, f"{REFUSED} 404."),
    "http-error-without-an-answer": (
        requests.HTTPError(SENTINEL_TOKEN),
        IHRunnerAppTokenNotGranted,
        f"{UNANSWERED}: HTTPError.",
    ),
    "github-unreachable": (
        requests.ConnectionError(f"HTTPSConnectionPool(host='api.github.com', port=443): {SENTINEL_TOKEN}"),
        IHRunnerAppTokenNotGranted,
        f"{UNANSWERED}: ConnectionError.",
    ),
    "github-slow": (requests.ReadTimeout(SENTINEL_TOKEN), IHRunnerAppTokenNotGranted, f"{UNANSWERED}: ReadTimeout."),
    "answer-not-json": (
        json.JSONDecodeError("Expecting value", f'{{"token": "{SENTINEL_TOKEN}"', 0),
        IHRunnerAppTokenUnusable,
        MALFORMED.format("JSONDecodeError"),
    ),
    "answer-not-json-to-requests": (
        requests.JSONDecodeError("Expecting value", f"<html>{SENTINEL_TOKEN}</html>", 0),
        IHRunnerAppTokenUnusable,
        MALFORMED.format("JSONDecodeError"),
    ),
    "answer-without-a-key": (KeyError(SENTINEL_TOKEN), IHRunnerAppTokenUnusable, MALFORMED.format("KeyError")),
    "answer-of-another-type": (TypeError(SENTINEL_TOKEN), IHRunnerAppTokenUnusable, MALFORMED.format("TypeError")),
    "answer-of-another-shape": (
        AssertionError(SENTINEL_TOKEN),
        IHRunnerAppTokenUnusable,
        MALFORMED.format("AssertionError"),
    ),
    "token-not-a-string": (
        BadAttributeException([SENTINEL_TOKEN], str, None),
        IHRunnerAppTokenUnusable,
        MALFORMED.format("BadAttributeException"),
    ),
    "refusal-not-an-object": (
        AttributeError(f"'list' object has no attribute 'get': {SENTINEL_TOKEN}"),
        IHRunnerAppTokenUnusable,
        MALFORMED.format("AttributeError"),
    ),
    "header-not-a-number": (
        ValueError(f"could not convert string to float: '{SENTINEL_TOKEN}'"),
        IHRunnerAppTokenUnusable,
        MALFORMED.format("ValueError"),
    ),
    "header-infinite": (
        OverflowError(f"cannot convert float infinity to integer: {SENTINEL_TOKEN}"),
        IHRunnerAppTokenUnusable,
        MALFORMED.format("OverflowError"),
    ),
    "header-malformed-to-requests": (
        requests.exceptions.InvalidHeader(f"Invalid Retry-After header: {SENTINEL_TOKEN}"),
        IHRunnerAppTokenUnusable,
        MALFORMED.format("InvalidHeader"),
    ),
    "accepted-again-and-again": (
        RecursionError(f"maximum recursion depth exceeded: {SENTINEL_TOKEN}"),
        IHRunnerAppTokenUnusable,
        MALFORMED.format("RecursionError"),
    ),
}

#: What GitHub's App API can answer with, as an attribute of :class:`FakeGitHubApp` and its value, and the command's
#: line for what infrahouse-core's GitHubAppTokenSource and PyGithub make of it.
GITHUB_FAILURES: Dict[str, Tuple[str, Any, str]] = {
    "not-installed": ("organization", "another-org", NOT_INSTALLED),
    "jwt-refused": ("refusals", {INSTALLATIONS: 401}, f"{REFUSED} 401."),
    "installation-not-read": ("refusals", {INSTALLATION: 404}, f"{REFUSED} 404."),
    "token-refused": ("refusals", {TOKEN: 422}, f"{REFUSED} 422."),
    "no-token": ("bodies", {TOKEN: (201, "{}")}, UNUSABLE),
    "token-in-a-list": ("bodies", {TOKEN: (201, f'["{SENTINEL_TOKEN}"]')}, UNUSABLE),
    "token-not-a-string": (
        "bodies",
        {TOKEN: (201, f'{{"token": ["{SENTINEL_TOKEN}"]}}')},
        MALFORMED.format("BadAttributeException"),
    ),
    "token-answer-not-json": (
        "bodies",
        {TOKEN: (201, f'{{"token": "{SENTINEL_TOKEN}"')},
        MALFORMED.format("JSONDecodeError"),
    ),
    "token-answer-empty": ("bodies", {TOKEN: (201, "")}, MALFORMED.format("TypeError")),
    "installation-without-an-account": ("bodies", {INSTALLATION: (200, "{}")}, MALFORMED.format("KeyError")),
    "installation-not-json": (
        "bodies",
        {INSTALLATION: (200, f"<html>{SENTINEL_TOKEN}</html>")},
        MALFORMED.format("JSONDecodeError"),
    ),
    "installations-not-json": ("bodies", {INSTALLATIONS: (200, "{")}, MALFORMED.format("JSONDecodeError")),
    "installations-not-a-list": (
        "bodies",
        {INSTALLATIONS: (200, f'"{SENTINEL_TOKEN}"')},
        MALFORMED.format("AssertionError"),
    ),
    "installations-of-numbers": ("bodies", {INSTALLATIONS: (200, "[5]")}, MALFORMED.format("TypeError")),
    "token-refusal-of-a-list": (
        "bodies",
        {TOKEN: (422, f'["{SENTINEL_TOKEN}"]')},
        MALFORMED.format("AttributeError"),
    ),
    "refusal-message-not-a-string": (
        "bodies",
        {INSTALLATIONS: (401, f'{{"message": ["{SENTINEL_TOKEN}"]}}')},
        MALFORMED.format("AttributeError"),
    ),
    "rate-limit-reset-not-a-number": (
        "headers",
        {TOKEN: {"X-RateLimit-Reset": SENTINEL_TOKEN}},
        MALFORMED.format("ValueError"),
    ),
    "rate-limit-reset-infinite": (
        "headers",
        {INSTALLATIONS: {"X-RateLimit-Reset": "1e309"}},
        MALFORMED.format("OverflowError"),
    ),
    "link-malformed": ("headers", {INSTALLATIONS: {"Link": SENTINEL_TOKEN}}, MALFORMED.format("ValueError")),
    "accepted-again-and-again": ("bodies", {INSTALLATIONS: (202, "[]")}, MALFORMED.format("RecursionError")),
}


class AWSConfiguration:
    """
    The AWS environment of one test: no credentials and no AWS setting from the environment the tests run in, no
    instance metadata, and AWS's config and credentials files of the test's own, empty. :meth:`break_it` makes it one
    that botocore can't use.

    :param monkeypatch: The test's ``monkeypatch``, which restores the environment afterwards.
    :param directory: A directory of the test's own, for the files.
    """

    #: Text that botocore can't read as an INI file.
    NOT_INI = "this isn't [an INI file\n["

    def __init__(self, monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
        self._monkeypatch = monkeypatch
        self._config = directory / "config"
        self._credentials = directory / "credentials"
        for path in (self._config, self._credentials):
            path.write_text("", encoding="utf-8")
        for name in [name for name in os.environ if name.startswith("AWS_")]:
            monkeypatch.delenv(name)
        monkeypatch.setenv("AWS_CONFIG_FILE", str(self._config))
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(self._credentials))
        monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")

    # --- Public methods ---

    def break_it(self, how: str) -> None:
        """
        Make the configuration one that botocore can't use.

        :param how: One of :data:`BROKEN_AWS_CONFIGURATIONS`: ``missing-profile``, ``AWS_PROFILE`` names a profile that
            the files don't have; ``config-not-ini`` or ``credentials-not-ini``, that file isn't an INI file.
        """
        if how == "missing-profile":
            self._monkeypatch.setenv("AWS_PROFILE", "missing-profile")
        elif how == "config-not-ini":
            self._config.write_text(self.NOT_INI, encoding="utf-8")
        elif how == "credentials-not-ini":
            self._credentials.write_text(self.NOT_INI, encoding="utf-8")
        else:
            raise ValueError(f"No way to break the AWS configuration called {how!r}")


class FakeGitHubApp:
    """
    GitHub's REST API for a GitHub App with one installation, in memory: as much of it as infrahouse-core's
    ``GitHubAppTokenSource`` uses. It answers through :mod:`responses`, so PyGithub's own requests reach it, and only
    the requests made with :data:`FAKE_JWT`.

    It grants :data:`SENTINEL_TOKEN` with the permissions requested, plus ``metadata: read``, as GitHub does.
    """

    def __init__(self) -> None:
        #: Every request it got, by method and path.
        self.requests: List[Tuple[str, str]] = []
        #: The bodies of the requests for an installation token.
        self.token_requests: List[Any] = []
        #: The organization the App is installed in. Tests may set another.
        self.organization = ORGANIZATION
        #: The requests it refuses, by method and path, and the status it answers each with. The refusal's message
        #: is :data:`SENTINEL_TOKEN`.
        self.refusals: Dict[Tuple[str, str], int] = {}
        #: The answers it gives as they are, a status and a body by method and path, in place of its own: answers that
        #: aren't what GitHub's API documents.
        self.bodies: Dict[Tuple[str, str], Tuple[int, str]] = {}
        #: The headers it adds to its answers, by method and path.
        self.headers: Dict[Tuple[str, str], Dict[str, str]] = {}

    # --- Public methods ---

    def register(self, requests_mock: responses.RequestsMock) -> None:
        """
        Answer every request to GitHub's API that ``requests_mock`` intercepts.

        :param requests_mock: The :mod:`responses` mock.
        """
        for method in ("GET", "POST"):
            # PyGithub names the port: https://api.github.com:443/...
            requests_mock.add_callback(method, re.compile(rf"{re.escape(API)}(:443)?/.*"), callback=self._answer)

    # --- Private methods ---

    def _answer(self, request: requests.PreparedRequest) -> Tuple[int, Dict[str, str], str]:
        """
        :param request: A request to GitHub's API.
        :return: The answer's status, headers and body, with the headers :attr:`headers` adds.
        """
        asked = (str(request.method), urlsplit(request.url).path)
        self.requests.append(asked)
        status, headers, body = self._respond(request, asked)
        return status, {**headers, **self.headers.get(asked, {})}, body

    @staticmethod
    def _json(status: int, data: Any) -> Tuple[int, Dict[str, str], str]:
        """
        :param status: An answer's HTTP status.
        :param data: Its body, to be written as JSON.
        :return: The answer's status, headers and body.
        """
        return status, {"Content-Type": "application/json"}, json.dumps(data)

    def _respond(self, request: requests.PreparedRequest, asked: Tuple[str, str]) -> Tuple[int, Dict[str, str], str]:
        """
        :param request: A request to GitHub's API.
        :param asked: Its method and path.
        :return: The answer's status, headers and body.
        """
        if request.headers.get("Authorization") != f"Bearer {FAKE_JWT}":
            return self._json(401, {"message": "A JSON web token could not be decoded"})
        if asked in self.refusals:
            return self._json(self.refusals[asked], {"message": SENTINEL_TOKEN, "token": SENTINEL_TOKEN})
        if asked == TOKEN:
            self.token_requests.append(json.loads(request.body or "null"))
        if asked in self.bodies:
            status, body = self.bodies[asked]
            return status, {"Content-Type": "application/json"}, body
        installation = {"id": INSTALLATION_ID, "target_type": "Organization", "account": {"login": self.organization}}
        if asked == INSTALLATIONS:
            return self._json(200, [installation])
        if asked == INSTALLATION:
            return self._json(200, installation)
        if asked == TOKEN:
            answer = {
                "token": SENTINEL_TOKEN,
                "expires_at": "2026-12-18T03:00:00Z",
                "permissions": {**self.token_requests[-1]["permissions"], "metadata": "read"},
                "repository_selection": "all",
            }
            return self._json(201, answer)
        return self._json(404, {"message": "Not Found"})


class FakeSigner:
    """A JWT signer, in KMSSigner's place, that signs every payload as :data:`FAKE_JWT`."""

    def __init__(self) -> None:
        #: The payloads it signed.
        self.payloads: List[dict] = []

    def sign(self, payload: dict) -> str:
        """
        :param payload: The JWT's claims.
        :return: :data:`FAKE_JWT`.
        """
        self.payloads.append(payload)
        return FAKE_JWT


class FakeTokenSource(GitHubTokenSource):
    """
    A token source, in GitHubAppTokenSource's place, that returns ``token`` or raises ``error``, and records what it
    was asked for.

    With ``noisy``, it first logs as the libraries under GitHubAppTokenSource can. At DEBUG: GitHub's answer with
    the token, as PyGithub logs it, and KMS's with the signature, as botocore logs it. At INFO: a record of the
    toolkit, and PyGithub's of a request it retries. At WARNING: urllib3's of a connection it retries.

    :param token: The token it returns. Tests may set another, of any type.
    :param error: The exception it raises instead. Tests may set it later.
    :param noisy: Whether it logs. Tests may set it later.
    """

    def __init__(self, token: object = SENTINEL_TOKEN, error: Optional[Exception] = None, noisy: bool = False) -> None:
        #: What it was asked for, a call at a time.
        self.requests: List[dict] = []
        self.token = token
        self.error = error
        self.noisy = noisy

    def installation_token(
        self, github_org_name: str, permissions: Optional[dict] = None, repositories: Optional[List[str]] = None
    ) -> str:
        """
        :param github_org_name: The organization.
        :param permissions: The permissions asked for.
        :param repositories: The repositories asked for.
        :return: The token it was made with.
        :raises Exception: The error it was made with, if any.
        """
        self.requests.append(
            {"github_org_name": github_org_name, "permissions": permissions, "repositories": repositories}
        )
        if self.noisy:
            logging.getLogger("botocore.parsers").debug('Response body: {"Signature": "%s"}', SENTINEL_SIGNATURE)
            for name in ("github", "github.Requester"):
                logging.getLogger(name).debug('POST %s/app/installations ==> 201 {"token": "%s"}', API, self.token)
            logging.getLogger("github.GithubRetry").info(LIBRARY_INFO)
            logging.getLogger("infrahouse_toolkit.cli").info(TOOLKIT_INFO)
            logging.getLogger("urllib3.connectionpool").warning(LIBRARY_WARNING)
        if self.error is not None:
            raise self.error
        return self.token  # type: ignore[return-value]


class RecordList(logging.Handler):
    """A log handler that keeps every record it gets."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        #: The records, in order.
        self.records: List[logging.LogRecord] = []

    # --- Public properties ---

    @property
    def text(self) -> str:
        """
        :return: Every record, formatted with its exception and stack, if any.
        """
        formatter = logging.Formatter("%(name)s %(levelname)s %(message)s")
        return "\n".join(formatter.format(record) for record in self.records)

    # --- Public methods ---

    def emit(self, record: logging.LogRecord) -> None:
        """
        :param record: A log record, to keep.
        """
        self.records.append(record)


class CommandLine:
    """
    ``ih-github [--debug] runner-app-token --app-id APP_ID --kms-key-arn KMS_KEY_ARN --org ORGANIZATION``, run
    through click's runner, which keeps stdout and stderr apart. ``setup_logging()`` is the real one: see the
    ``logs`` fixture.

    ``KMSSigner`` is mocked in the command, as :attr:`signer_class`: it makes a :class:`FakeSigner`. So is
    ``GitHubAppTokenSource``, as :attr:`source_class`, which makes the fake token source, unless a run asks for the
    real one: then infrahouse-core's mints the token, from the fake GitHub App API.

    :param token_source: The fake token source.
    :param logs: The log records of the runs.
    """

    def __init__(self, token_source: FakeTokenSource, logs: RecordList) -> None:
        #: The mocks of the last run's ``KMSSigner`` and ``GitHubAppTokenSource``.
        self.signer_class = mock.Mock()
        self.source_class = mock.Mock()
        self._token_source = token_source
        self._logs = logs

    # --- Public methods ---

    def assert_failed(self, result: Result, line: str) -> None:
        """
        Assert that a run failed with ``line``: exit 1, nothing on stdout, and stderr is that one line, ``Error:``
        and ``line``, and nothing else. No log record was made, by any logger at any level, and the token is in no
        output.

        :param result: The run's result.
        :param line: What the command says failed.
        """
        assert result.exit_code == 1, result.output
        assert result.stdout == ""
        assert result.stderr == f"Error: {line}\n"
        assert SENTINEL_TOKEN not in result.stderr
        assert self._logs.records == []

    def assert_token_alone(self, result: Result) -> None:
        """
        Assert that a run printed the token and nothing else: exit 0, stdout is the token and a newline, stderr is
        empty, and no log record was made, by any logger at any level.

        :param result: The run's result.
        """
        assert result.exit_code == 0, result.output
        assert result.stdout == f"{SENTINEL_TOKEN}\n"
        assert result.stderr == ""
        assert self._logs.records == []

    def run(
        self, debug: bool = False, real_token_source: bool = False, real_signer: bool = False, **replaced: Optional[str]
    ) -> Result:
        """
        Run the command.

        :param debug: Whether to give ``ih-github`` ``--debug``.
        :param real_token_source: Whether infrahouse-core's GitHubAppTokenSource mints the token, not the fake one.
        :param real_signer: Whether infrahouse-core's KMSSigner signs the App's JWTs, not :class:`FakeSigner`. Only a
            test whose AWS configuration fails before a request to KMS may ask for it.
        :param replaced: Another value for an option, ``kms_key_arn="..."``, or ``None`` to leave the option out,
            ``org=None``.
        :return: The run's result.
        """
        options = {"app_id": str(APP_ID), "kms_key_arn": KMS_KEY_ARN, "org": ORGANIZATION, **replaced}
        arguments = [*(["--debug"] if debug else []), "runner-app-token"]
        for name, value in options.items():
            if value is not None:
                arguments += [f"--{name.replace('_', '-')}", value]
        # Click 8.1 mixes stderr into stdout unless mix_stderr=False; click 8.2 removed the argument and keeps
        # them apart.
        split = {"mix_stderr": False} if "mix_stderr" in inspect.signature(CliRunner.__init__).parameters else {}
        signer_patch = (
            mock.patch.object(CMD, "KMSSigner", wraps=CMD.KMSSigner)
            if real_signer
            else mock.patch.object(CMD, "KMSSigner", return_value=FakeSigner())
        )
        source_patch = (
            mock.patch.object(CMD, "GitHubAppTokenSource", wraps=CMD.GitHubAppTokenSource)
            if real_token_source
            else mock.patch.object(CMD, "GitHubAppTokenSource", return_value=self._token_source)
        )
        with signer_patch as self.signer_class, source_patch as self.source_class:
            return CliRunner(**split).invoke(ih_github, arguments)


@pytest.fixture(name="aws_configuration")
def _aws_configuration(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AWSConfiguration:
    """An AWS environment of the test's own: see :class:`AWSConfiguration`."""
    return AWSConfiguration(monkeypatch, tmp_path)


@pytest.fixture(name="token_source")
def _token_source() -> FakeTokenSource:
    """A token source that returns :data:`SENTINEL_TOKEN`."""
    return FakeTokenSource()


@pytest.fixture(name="github_app")
def _github_app() -> Iterator[FakeGitHubApp]:
    """The fake GitHub App API. Any request that isn't to GitHub's API fails, so no test reaches the network."""
    fake = FakeGitHubApp()
    # PyGithub sleeps between requests, as GitHub asks; the fake needs no wait. time.sleep is all PyGithub's
    # Requester uses of the time module.
    with responses.RequestsMock(assert_all_requests_are_fired=False) as requests_mock, mock.patch(
        "github.Requester.time"
    ):
        fake.register(requests_mock)
        yield fake


@pytest.fixture(name="logs")
def _logs() -> Iterator[RecordList]:
    """
    The log records of a command run with the real ``setup_logging()``, in the worst state of the loggers that the
    command can meet. After ``setup_logging()``, called as the group calls it:

    - a :class:`RecordList` is on the root logger, which every record reaches;
    - each of :data:`ANSWER_LOGGERS` is at DEBUG itself, so the level of a parent doesn't count;
    - the ``github`` logger has a handler of its own for stderr, as PyGithub up to 2.10 gives it when imported. It
      writes on the run's stderr, whatever the root logger's handlers do.

    The handlers and levels are restored afterwards.
    """
    records = RecordList()
    root, library = logging.getLogger(), logging.getLogger("github")
    loggers = [logging.getLogger(name) for name in ANSWER_LOGGERS]
    saved = (list(root.handlers), root.level, list(library.handlers), [logger.level for logger in loggers])
    real_setup_logging = GROUP.setup_logging

    def _setup_logging(**kwargs: Any) -> None:
        """
        :param kwargs: ``setup_logging()``'s arguments.
        """
        real_setup_logging(**kwargs)
        root.addHandler(records)
        for logger in loggers:
            logger.setLevel(logging.DEBUG)
        library.addHandler(logging.StreamHandler())

    with mock.patch.object(GROUP, "setup_logging", side_effect=_setup_logging):
        yield records
    root.handlers, library.handlers = saved[0], saved[2]
    root.setLevel(saved[1])
    for logger, level in zip(loggers, saved[3]):
        logger.setLevel(level)


@pytest.fixture(name="cli")
def _cli(logs: RecordList, github_app: FakeGitHubApp, token_source: FakeTokenSource) -> CommandLine:
    """
    The command line, with the fake token source, the ``logs`` fixture's loggers, and the fake GitHub App API, which
    keeps every test off the network.
    """
    assert github_app.token_requests == []
    return CommandLine(token_source, logs)


@pytest.mark.parametrize(
    "kms_key_arn, region",
    [
        (KMS_KEY_ARN, "us-west-1"),
        (KMS_MULTI_REGION_KEY_ARN, "us-east-2"),
        (KMS_ALIAS_ARN, "eu-central-1"),
        (KMS_LONGEST_ALIAS_ARN, "ap-southeast-2"),
    ],
    ids=["key", "multi-region-key", "alias", "longest-alias"],
)
def test_prints_the_token(cli: CommandLine, token_source: FakeTokenSource, kms_key_arn: str, region: str) -> None:
    """
    stdout is the token and a newline. The token is the organization's, asked for with the one permission and no
    repositories, as the App, with a signer for the key in its ARN's region: a key's ARN or an alias's.
    """
    result = cli.run(kms_key_arn=kms_key_arn)

    cli.assert_token_alone(result)
    cli.signer_class.assert_called_once_with(kms_key_arn, region=region)
    cli.source_class.assert_called_once_with(APP_ID, cli.signer_class.return_value)
    assert token_source.requests == [
        {"github_org_name": ORGANIZATION, "permissions": PERMISSIONS, "repositories": None}
    ]


@pytest.mark.parametrize(
    "option, value",
    [
        ("app_id", "example-app"),
        ("app_id", "0"),
        ("app_id", "-5"),
        ("app_id", "1.5"),
        ("app_id", ""),
        # A key's ID and an alias's name: kms:Sign takes them, but they name no region.
        ("kms_key_arn", "1234abcd-12ab-34cd-56ef-1234567890ab"),
        ("kms_key_arn", "alias/github-app-example"),
        ("kms_key_arn", "arn:aws:kms:us-west-1:123456789012:key/"),
        ("kms_key_arn", "arn:aws:kms:us-west-1:123456789012:key/github-app-example"),
        ("kms_key_arn", "arn:aws:kms:us-west-1:123456789012:alias/"),
        # An alias name of 257 characters, alias/ included: one more than KMS allows.
        ("kms_key_arn", f"arn:aws:kms:us-west-1:123456789012:alias/{'a' * 251}"),
        # Regions that aren't of the form the aws partition's have.
        ("kms_key_arn", "arn:aws:kms::123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"),
        ("kms_key_arn", "arn:aws:kms:-:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"),
        ("kms_key_arn", "arn:aws:kms:us-west:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"),
        ("kms_key_arn", "arn:aws:kms:us-west-1a:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"),
        ("kms_key_arn", "arn:aws:kms:US-WEST-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"),
        ("kms_key_arn", "arn:aws:kms:us-gov-west-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"),
        ("kms_key_arn", "arn:aws:kms:uswest1:123456789012:alias/github-app-example"),
        # Regions of the aws partition's form that botocore puts in another partition, China's, or in none.
        ("kms_key_arn", "arn:aws:kms:cn-north-1:123456789012:alias/github-app-example"),
        ("kms_key_arn", "arn:aws:kms:cn-northwest-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"),
        ("kms_key_arn", "arn:aws:kms:zz-west-1:123456789012:alias/github-app-example"),
        ("kms_key_arn", "arn:aws:kms:us-west-1:1234:key/1234abcd-12ab-34cd-56ef-1234567890ab"),
        ("kms_key_arn", "arn:aws:kms:us-west-1:123456789012:1234abcd-12ab-34cd-56ef-1234567890ab"),
        ("kms_key_arn", "arn:aws:secretsmanager:us-west-1:123456789012:secret:github-app-example"),
        ("kms_key_arn", f"{KMS_KEY_ARN} "),
        ("kms_key_arn", f"{KMS_KEY_ARN}\n"),
        ("kms_key_arn", ""),
        ("org", "example-org/example-repository"),
        ("org", "https://github.com/example-org"),
        ("org", "example org"),
        ("org", f"{ORGANIZATION}\n"),
        ("org", "-example-org"),
        ("org", "example-org-"),
        ("org", "-"),
        ("org", "e" * 40),
        ("org", ""),
    ],
)
def test_malformed_input_signs_nothing(
    cli: CommandLine, token_source: FakeTokenSource, logs: RecordList, option: str, value: str
) -> None:
    """A value of the wrong form exits 2 and says which option, before anything is signed or asked for."""
    result = cli.run(**{option: value})

    assert result.exit_code == 2
    assert result.stdout == ""
    assert f"Invalid value for '--{option.replace('_', '-')}'" in result.stderr
    cli.signer_class.assert_not_called()
    cli.source_class.assert_not_called()
    assert token_source.requests == []
    assert logs.records == []


@pytest.mark.parametrize(
    "region, where",
    [("cn-north-1", "the partition aws-cn"), ("cn-northwest-1", "the partition aws-cn"), ("zz-west-1", "no partition")],
)
def test_region_of_another_partition_is_refused(
    cli: CommandLine, token_source: FakeTokenSource, logs: RecordList, region: str, where: str
) -> None:
    """
    botocore calls KMS in the partition that it puts the region in, so a key's region must be one of the aws
    partition's as botocore sees it. The error names the partition botocore found, and botocore's lookup, which logs
    at DEBUG as it loads its data, made no log record.
    """
    kms_key_arn = f"arn:aws:kms:{region}:123456789012:alias/github-app-example"

    result = cli.run(debug=True, kms_key_arn=kms_key_arn)

    assert result.exit_code == 2
    assert result.stdout == ""
    message = f"isn't an ARN of the aws partition: botocore puts its region, {region}, in {where}."
    assert message in " ".join(result.stderr.split())
    cli.signer_class.assert_not_called()
    assert token_source.requests == []
    assert logs.records == []


@pytest.mark.parametrize("how", BROKEN_AWS_CONFIGURATIONS.keys())
def test_region_check_reads_no_aws_configuration(
    cli: CommandLine, aws_configuration: AWSConfiguration, logs: RecordList, how: str
) -> None:
    """
    The check of --kms-key-arn's region reads botocore's data of the partitions and no AWS configuration: with one
    that botocore can't use, a region of China's is still refused as a bad value, exit 2, and nothing is signed.
    """
    aws_configuration.break_it(how)

    result = cli.run(kms_key_arn="arn:aws:kms:cn-north-1:123456789012:alias/github-app-example")

    assert result.exit_code == 2
    assert result.stdout == ""
    assert "botocore puts its region, cn-north-1, in the partition aws-cn." in " ".join(result.stderr.split())
    cli.signer_class.assert_not_called()
    assert logs.records == []


@pytest.mark.parametrize("debug", [False, True], ids=["no-debug", "debug"])
@pytest.mark.parametrize("how, error", BROKEN_AWS_CONFIGURATIONS.items(), ids=BROKEN_AWS_CONFIGURATIONS.keys())
def test_aws_configuration_botocore_cant_use(
    cli: CommandLine,
    github_app: FakeGitHubApp,
    aws_configuration: AWSConfiguration,
    how: str,
    error: str,
    debug: bool,
) -> None:
    """
    An AWS profile that doesn't exist, or a config or credentials file that isn't INI, with valid options: the
    region's check passes, and botocore can't make the KMS client that infrahouse-core's KMSSigner asks for. So
    nothing is signed, no request reaches AWS or GitHub, and the command fails with its one line, exit 1, as for any
    other botocore failure.
    """
    aws_configuration.break_it(how)
    request_to_aws = mock.patch(
        "botocore.httpsession.URLLib3Session.send", side_effect=AssertionError("A request to AWS")
    )

    with request_to_aws as send:
        result = cli.run(debug=debug, real_token_source=True, real_signer=True)

    cli.assert_failed(result, f"{NOT_SIGNED}: botocore couldn't call it, {error}.")
    cli.signer_class.assert_called_once_with(KMS_KEY_ARN, region="us-west-1")
    send.assert_not_called()
    assert github_app.requests == []


@pytest.mark.parametrize("debug", [False, True], ids=["no-debug", "debug"])
def test_region_lookup_failure_is_one_line(cli: CommandLine, token_source: FakeTokenSource, debug: bool) -> None:
    """
    botocore can't read its own data of the partitions, as only a broken installation of botocore can't: the check
    of --kms-key-arn's region fails with one line and exit 1, not as a bad value, and nothing is signed. The line has
    the class of botocore's error, not its text.
    """
    loader = mock.Mock(**{"load_data.side_effect": DataNotFoundError(data_path=f"endpoints {SENTINEL_TOKEN}")})

    with mock.patch.object(PARAMS, "create_loader", return_value=loader):
        result = cli.run(debug=debug)

    cli.assert_failed(result, "botocore couldn't look up the partition of the region us-west-1: DataNotFoundError.")
    cli.signer_class.assert_not_called()
    assert token_source.requests == []


@pytest.mark.parametrize("organization", ["e", "Example-Org-2", "example--org", "e" * 39])
def test_organization_as_github_allows_it(cli: CommandLine, token_source: FakeTokenSource, organization: str) -> None:
    """An organization's name is 39 letters, digits and hyphens at most, with no hyphen first or last."""
    result = cli.run(org=organization)

    cli.assert_token_alone(result)
    assert [request["github_org_name"] for request in token_source.requests] == [organization]


@pytest.mark.parametrize("option", ["app_id", "kms_key_arn", "org"])
def test_missing_input_signs_nothing(cli: CommandLine, token_source: FakeTokenSource, option: str) -> None:
    """Each input is required: without one, the command exits 2 before anything is signed or asked for."""
    result = cli.run(**{option: None})

    assert result.exit_code == 2
    assert result.stdout == ""
    assert f"Missing option '--{option.replace('_', '-')}'" in result.stderr
    cli.signer_class.assert_not_called()
    cli.source_class.assert_not_called()
    assert token_source.requests == []


@pytest.mark.parametrize("debug", [False, True], ids=["no-debug", "debug"])
def test_noisy_token_source_logs_nothing(cli: CommandLine, token_source: FakeTokenSource, debug: bool) -> None:
    """
    A token source that logs as the libraries can, at DEBUG, INFO and WARNING, on loggers that are at DEBUG
    themselves and under a handler of the library's own: stdout is the token alone, stderr is empty, and no record
    was made, with and without --debug. So the token and the JWT's signature are in no log.
    """
    token_source.noisy = True

    result = cli.run(debug=debug)

    cli.assert_token_alone(result)


@pytest.mark.parametrize("debug", [False, True], ids=["no-debug", "debug"])
@pytest.mark.parametrize("fail", [False, True], ids=["token", "failure"])
def test_output_of_a_process(debug: bool, fail: bool) -> None:
    """
    The same in a process of its own, run and captured as runnerd runs its ``token_command``, with the noisy token
    source: click's runner replaces ``sys.stdout`` and ``sys.stderr``, and a library's own handler writes on the
    process's. stdout is the token alone and stderr is empty; or, when the token source fails, stdout is empty and
    stderr is the one line.
    """
    arguments = [*(["--debug"] if debug else []), "runner-app-token", "--app-id", str(APP_ID)]
    arguments += ["--kms-key-arn", KMS_KEY_ARN, "--org", ORGANIZATION]

    result = subprocess.run(
        [sys.executable, "-c", PROGRAM.format(arguments=arguments, fail=fail)],
        check=False,
        capture_output=True,
        text=True,
    )

    if fail:
        expected = (1, "", f"Error: {NOT_SIGNED}: botocore couldn't call it, NoCredentialsError.\n")
    else:
        expected = (0, f"{SENTINEL_TOKEN}\n", "")
    assert (result.returncode, result.stdout, result.stderr) == expected


@pytest.mark.parametrize("fail", [False, True], ids=["token", "failure"])
def test_loggers_log_again_afterwards(
    cli: CommandLine, token_source: FakeTokenSource, logs: RecordList, fail: bool
) -> None:
    """
    The silence ends with the request for the token, whether it gave one or failed: a record made afterwards is
    logged, the one before it and the token source's own aren't.
    """
    token_source.noisy = True
    token_source.error = NoCredentialsError() if fail else None
    logger = logging.getLogger("infrahouse_toolkit.cli")

    result = cli.run()
    logger.debug("A record made after the command.")

    assert result.exit_code == int(fail), result.output
    assert logs.text == "infrahouse_toolkit.cli DEBUG A record made after the command."


def test_noisy_token_source_leaks_without_the_silence(cli: CommandLine, token_source: FakeTokenSource) -> None:
    """
    The control of ``test_noisy_token_source_logs_nothing``: with the command's silence patched out, the same token
    source puts INFO records on stdout, and the token, the signature and a warning on stderr. So that test fails if
    the command stops keeping the loggers silent.
    """
    token_source.noisy = True

    with mock.patch.object(CMD, "NoLogging", contextlib.nullcontext):
        result = cli.run(debug=True)

    assert result.exit_code == 0, result.output
    for record in (TOOLKIT_INFO, LIBRARY_INFO):
        assert record in result.stdout
    for record in (SENTINEL_TOKEN, SENTINEL_SIGNATURE, LIBRARY_WARNING):
        assert record in result.stderr


@pytest.mark.parametrize("debug", [False, True], ids=["no-debug", "debug"])
def test_core_token_source(cli: CommandLine, github_app: FakeGitHubApp, debug: bool) -> None:
    """
    With infrahouse-core's GitHubAppTokenSource, a fake signer in KMS's place, and PyGithub's own logging, on a
    ``github.Requester`` logger that is at DEBUG itself: GitHub is asked for a token with the one permission and no
    repositories, as the App; stdout is the token alone, stderr is empty, and no log record was made.
    """
    result = cli.run(debug=debug, real_token_source=True)

    cli.assert_token_alone(result)
    cli.signer_class.assert_called_once_with(KMS_KEY_ARN, region="us-west-1")
    cli.source_class.assert_called_once_with(APP_ID, cli.signer_class.return_value)
    assert cli.signer_class.return_value.payloads
    assert all(payload["iss"] == str(APP_ID) for payload in cli.signer_class.return_value.payloads)
    assert github_app.token_requests == [{"permissions": PERMISSIONS}]


def test_pygithub_logs_the_token_without_the_silence(cli: CommandLine, logs: RecordList) -> None:
    """
    The control of ``test_core_token_source``, and why the command keeps the loggers silent: without that, PyGithub
    logs GitHub's answer, the token in it, on ``github.Requester``, and it is on stderr, by the ``github`` logger's
    own handler and, with --debug, by the root logger's.

    If PyGithub stops logging answers, this fails, and the token no longer depends on the silence.
    """
    with mock.patch.object(CMD, "NoLogging", contextlib.nullcontext):
        result = cli.run(debug=True, real_token_source=True)

    assert result.exit_code == 0, result.output
    assert result.stdout == f"{SENTINEL_TOKEN}\n"
    assert result.stderr.count(SENTINEL_TOKEN) == 2
    assert [record.name for record in logs.records if SENTINEL_TOKEN in record.getMessage()] == ["github.Requester"]


@pytest.mark.parametrize("debug", [False, True], ids=["no-debug", "debug"])
@pytest.mark.parametrize("error, _, line", FAILURES.values(), ids=FAILURES.keys())
def test_failure_is_one_line_on_stderr(
    cli: CommandLine,
    token_source: FakeTokenSource,
    error: Exception,
    _: Type[IHRunnerAppTokenError],
    line: str,
    debug: bool,
) -> None:
    """
    KMS didn't sign, the App isn't installed in the organization, GitHub gave no token, or its answer can't be used:
    exit 1, nothing on stdout, and stderr is one line that says what failed, with and without --debug, though the
    token source logs as the libraries can before it fails. The error under the failure has the token in every text
    of GitHub's or AWS's answer; the line has none of it.
    """
    token_source.error = error
    token_source.noisy = True

    result = cli.run(debug=debug)

    cli.assert_failed(result, line)


@pytest.mark.parametrize("error, named, line", FAILURES.values(), ids=FAILURES.keys())
def test_error_names_the_failure_and_shows_no_answer(
    token_source: FakeTokenSource, error: Exception, named: Type[IHRunnerAppTokenError], line: str
) -> None:
    """
    ``RunnerAppToken.mint()`` raises the error that names the failure, with the command's line as its message. The
    error under it isn't chained, so the traceback of the one raised, causes included, has nothing of GitHub's or
    AWS's answer.
    """
    token_source.error = error
    signer_patch = mock.patch.object(CMD, "KMSSigner")
    source_patch = mock.patch.object(CMD, "GitHubAppTokenSource", return_value=token_source)

    with signer_patch, source_patch, pytest.raises(IHRunnerAppTokenError) as raised:
        CMD.RunnerAppToken(APP_ID, KMS_KEY_ARN, ORGANIZATION).mint()

    assert type(raised.value) is named
    assert str(raised.value) == line
    assert raised.value.__cause__ is None
    shown = "".join(traceback.format_exception(raised.value))
    assert line in shown
    assert SENTINEL_TOKEN not in shown
    assert type(error).__name__ not in shown.replace(line, "")


def test_bug_in_the_token_source_is_not_a_failure_to_report(cli: CommandLine, token_source: FakeTokenSource) -> None:
    """A subclass of RuntimeError is a bug, not a missing installation: it is raised as it is, and nothing printed."""
    token_source.error = NotImplementedError("This source can't limit a token to repositories.")

    result = cli.run()

    assert result.exit_code == 1
    assert result.stdout == ""
    assert isinstance(result.exception, NotImplementedError)


@pytest.mark.parametrize(
    "token",
    [None, "", 12345, [SENTINEL_TOKEN], "two\nlines", "ends-with-a-newline\n", "has a space", "tab\tbed", "na\u00efve"],
    ids=["none", "empty", "number", "list", "two-lines", "newline", "space", "tab", "not-ascii"],
)
def test_unusable_token_is_not_printed(cli: CommandLine, token_source: FakeTokenSource, token: object) -> None:
    """
    A token that isn't a string of visible ASCII characters can't be one line of stdout, nor sent in a header: it
    counts as no token. Nothing is on stdout, and the one line on stderr doesn't show it.
    """
    token_source.token = token

    result = cli.run()

    cli.assert_failed(result, UNUSABLE)


@pytest.mark.parametrize("debug", [False, True], ids=["no-debug", "debug"])
@pytest.mark.parametrize("attribute, value, line", GITHUB_FAILURES.values(), ids=GITHUB_FAILURES.keys())
def test_core_token_source_failures(
    cli: CommandLine, github_app: FakeGitHubApp, attribute: str, value: Any, line: str, debug: bool
) -> None:
    """
    The failures as infrahouse-core's GitHubAppTokenSource and PyGithub raise them, against the fake GitHub App API:
    a refusal, with the token in its message; an answer that isn't JSON, or isn't of the shape GitHub's API
    documents, with the token in it. Each is the command's one line, with nothing of the answer, and none is a
    traceback.
    """
    setattr(github_app, attribute, value)

    result = cli.run(debug=debug, real_token_source=True)

    cli.assert_failed(result, line)


def test_help_says_what_stdout_is() -> None:
    """ih-github lists the command, and its --help names the inputs and says what stdout, the logs and a failure are."""
    runner = CliRunner()

    # The width of the names' column depends on the other commands.
    assert "runner-app-token Print an installation token of the runner GitHub App." in " ".join(
        runner.invoke(ih_github, ["--help"]).output.split()
    )
    result = runner.invoke(ih_github, ["runner-app-token", "--help"])

    assert result.exit_code == 0, result.output
    help_text = " ".join(result.output.split())
    for text in (
        "Print an installation token of the runner GitHub App, and nothing else.",
        "--app-id",
        "--kms-key-arn",
        "--org",
        "organization_self_hosted_runners: write and no other",
        "stdout is the token and a newline",
        "Nothing is logged while the token is asked for, so --debug adds nothing here",
        "one line on stderr that says what failed, and exits 1",
        "The line has no text from GitHub's or AWS's answers.",
        "A value of the wrong form exits 2 before anything is signed.",
    ):
        assert text in help_text
