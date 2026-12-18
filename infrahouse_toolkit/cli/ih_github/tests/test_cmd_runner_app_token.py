"""
Tests for ``ih-github runner-app-token`` (SEC-94), through click's runner, with the token source stubbed.

Nothing here reaches GitHub or AWS. Every value that looks like a credential is fake, and the AWS account in the ARNs
is AWS's documented example account.
"""

import inspect
import json
import logging
import re
from importlib import import_module
from typing import Any, Callable, Iterator, List, Optional, Tuple
from unittest import mock
from urllib.parse import urlsplit

import pytest
import responses
from click.testing import CliRunner, Result
from infrahouse_core.github import GitHubTokenSource

from infrahouse_toolkit.cli.ih_github import ih_github

#: A fake installation token. Long and unique, so that a search for it can't match by accident, and not shaped like a
#: real one (``ghs_...``), so that no secret scanner takes it for one.
SENTINEL_TOKEN = "fake-installation-token-sentinel-3c9e1a7b5d2f4086"

APP_ID = 123456
ORGANIZATION = "example-org"
KMS_KEY_ARN = "arn:aws:kms:us-west-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"
KMS_MULTI_REGION_KEY_ARN = "arn:aws:kms:us-east-2:123456789012:key/mrk-1234abcd12ab34cd56ef1234567890ab"
KMS_ALIAS_ARN = "arn:aws:kms:eu-central-1:123456789012:alias/github-app-example"
#: The one permission the token is requested with.
PERMISSIONS = {"organization_self_hosted_runners": "write"}

#: A fake signature of the App's JWT, as KMS would return it. Unique, like :data:`SENTINEL_TOKEN`.
SENTINEL_SIGNATURE = "fake-kms-signature-sentinel-8d2b6f4a1c9e7035"
#: INFO records that a noisy token source logs: one of the toolkit, and PyGithub's of a request it retries.
TOOLKIT_INFO = "An INFO record of the toolkit."
LIBRARY_INFO = "Request GET /app/installations failed with 502: Bad Gateway"
#: The start of the command's own DEBUG record.
COMMAND_DEBUG = "Asking GitHub for an installation token"

API = "https://api.github.com"
#: The App JWT that :class:`FakeSigner` signs, and the App's installation in :data:`ORGANIZATION`.
FAKE_JWT = "fake-header.fake-payload.fake-signature"
INSTALLATION_ID = 42

#: The command's module. mock.patch() can't find it by name: ih_github's attributes are the click commands.
CMD = import_module("infrahouse_toolkit.cli.ih_github.cmd_runner_app_token")
#: The ih-github group's module, which calls setup_logging().
GROUP = import_module("infrahouse_toolkit.cli.ih_github")


class FakeGitHubApp:
    """
    GitHub's REST API for a GitHub App with one installation, in :data:`ORGANIZATION`, in memory: as much of it as
    infrahouse-core's ``GitHubAppTokenSource`` uses. It answers through :mod:`responses`, so PyGithub's own requests
    reach it, and only the requests made with :data:`FAKE_JWT`.

    It grants :data:`SENTINEL_TOKEN` with the permissions requested, plus ``metadata: read``, as GitHub does.
    """

    def __init__(self):
        #: The bodies of the requests for an installation token.
        self.token_requests: List[Any] = []

    def register(self, requests_mock: responses.RequestsMock) -> None:
        """
        Answer every request to GitHub's API that ``requests_mock`` intercepts.

        :param requests_mock: The :mod:`responses` mock.
        """
        for method in ("GET", "POST"):
            # PyGithub names the port: https://api.github.com:443/...
            requests_mock.add_callback(method, re.compile(rf"{re.escape(API)}(:443)?/.*"), callback=self._answer)

    def _answer(self, request) -> Tuple[int, dict, str]:
        path = urlsplit(request.url).path
        if request.headers.get("Authorization") != f"Bearer {FAKE_JWT}":
            return self._json(401, {"message": "A JSON web token could not be decoded"})
        installation = {"id": INSTALLATION_ID, "target_type": "Organization", "account": {"login": ORGANIZATION}}
        if (request.method, path) == ("GET", "/app/installations"):
            return self._json(200, [installation])
        if (request.method, path) == ("GET", f"/app/installations/{INSTALLATION_ID}"):
            return self._json(200, installation)
        if (request.method, path) == ("POST", f"/app/installations/{INSTALLATION_ID}/access_tokens"):
            body = json.loads(request.body)
            self.token_requests.append(body)
            answer = {
                "token": SENTINEL_TOKEN,
                "expires_at": "2026-12-18T03:00:00Z",
                "permissions": {**body["permissions"], "metadata": "read"},
                "repository_selection": "all",
            }
            return self._json(201, answer)
        return self._json(404, {"message": "Not Found"})

    @staticmethod
    def _json(status: int, data: Any) -> Tuple[int, dict, str]:
        return status, {"Content-Type": "application/json"}, json.dumps(data)


class FakeSigner:
    """A JWT signer, in KMSSigner's place, that signs every payload as :data:`FAKE_JWT`."""

    def __init__(self):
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

    With ``noisy``, it first logs as the libraries under GitHubAppTokenSource can: at DEBUG, GitHub's answer with
    the token, as PyGithub logs it, and KMS's with the signature, as botocore logs it; at INFO, a record of the
    toolkit and PyGithub's of a request it retries.

    :param token: The token it returns. Tests may set another, of any type.
    :param error: The exception it raises instead. Tests may set it later.
    :param noisy: Whether it logs. Tests may set it later.
    """

    def __init__(self, token: object = SENTINEL_TOKEN, error: Optional[Exception] = None, noisy: bool = False):
        self.requests: List[dict] = []
        self.token = token
        self.error = error
        self.noisy = noisy

    def installation_token(
        self, github_org_name: str, permissions: Optional[dict] = None, repositories: Optional[List[str]] = None
    ) -> str:
        self.requests.append(
            {"github_org_name": github_org_name, "permissions": permissions, "repositories": repositories}
        )
        if self.noisy:
            logging.getLogger("botocore.parsers").debug('Response body: {"Signature": "%s"}', SENTINEL_SIGNATURE)
            for name in ("github", "github.Requester"):
                logging.getLogger(name).debug('POST %s/app/installations ==> 201 {"token": "%s"}', API, self.token)
            logging.getLogger("github.GithubRetry").info(LIBRARY_INFO)
            logging.getLogger("infrahouse_toolkit.cli").info(TOOLKIT_INFO)
        if self.error is not None:
            raise self.error
        return self.token


class RecordList(logging.Handler):
    """A log handler that keeps every record it gets."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records: List[logging.LogRecord] = []

    @property
    def text(self) -> str:
        """Every record, formatted with its exception and stack, if any."""
        formatter = logging.Formatter("%(name)s %(levelname)s %(message)s")
        return "\n".join(formatter.format(record) for record in self.records)

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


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
    The log records of a command run with the real ``setup_logging()``: it is called as the group calls it, and then
    a :class:`RecordList` is added to the root logger.

    As the worst the command can meet, PyGithub's and botocore's loggers are then at DEBUG: PyGithub 2.5 and later
    leave theirs to the root logger, which ``setup_logging()`` sets to DEBUG, and ``setup_logging()`` keeps
    botocore's above DEBUG only for a caller that doesn't ask for ``debug_botocore``.

    The root logger's handlers and level, and those two loggers' levels, are restored afterwards.
    """
    records = RecordList()
    root = logging.getLogger()
    libraries = [logging.getLogger(name) for name in ("botocore", "github")]
    saved = (list(root.handlers), root.level, [library.level for library in libraries])
    real_setup_logging = GROUP.setup_logging

    def _setup_logging(**kwargs):
        real_setup_logging(**kwargs)
        for library in libraries:
            library.setLevel(logging.DEBUG)
        root.addHandler(records)

    with mock.patch.object(GROUP, "setup_logging", side_effect=_setup_logging):
        yield records
    root.handlers = saved[0]
    root.setLevel(saved[1])
    for library, level in zip(libraries, saved[2]):
        library.setLevel(level)


@pytest.fixture(name="cli")
def _cli(logs, github_app, token_source) -> Callable[..., Result]:  # pylint: disable=unused-argument
    """
    Run ``ih-github [--debug] runner-app-token --app-id APP_ID --kms-key-arn KMS_KEY_ARN --org ORGANIZATION``. A
    keyword argument replaces an option's value, ``kms_key_arn="..."``, or leaves the option out, ``org=None``.

    ``setup_logging()`` is the real one (see the ``logs`` fixture), and stdout and stderr are click's runner's, apart.
    ``KMSSigner`` is mocked in the command, ``cli.signer_class``: it makes a :class:`FakeSigner`. So is
    ``GitHubAppTokenSource``, ``cli.source_class``, which makes the fake token source, unless ``real_token_source``
    is set: then infrahouse-core's mints the token, from the fake GitHub App API.
    """

    def _run(debug: bool = False, real_token_source: bool = False, **replaced: Optional[str]) -> Result:
        options = {"app_id": str(APP_ID), "kms_key_arn": KMS_KEY_ARN, "org": ORGANIZATION, **replaced}
        arguments = [*(["--debug"] if debug else []), "runner-app-token"]
        for name, value in options.items():
            if value is not None:
                arguments += [f"--{name.replace('_', '-')}", value]
        # Click 8.1 mixes stderr into stdout unless mix_stderr=False; click 8.2 removed the argument and keeps
        # them apart.
        split = {"mix_stderr": False} if "mix_stderr" in inspect.signature(CliRunner.__init__).parameters else {}
        signer_patch = mock.patch.object(CMD, "KMSSigner", return_value=FakeSigner())
        source_patch = (
            mock.patch.object(CMD, "GitHubAppTokenSource", wraps=CMD.GitHubAppTokenSource)
            if real_token_source
            else mock.patch.object(CMD, "GitHubAppTokenSource", return_value=token_source)
        )
        with signer_patch as signer_class, source_patch as source_class:
            _run.signer_class, _run.source_class = signer_class, source_class
            return CliRunner(**split).invoke(ih_github, arguments)

    return _run


@pytest.mark.parametrize(
    "kms_key_arn, region",
    [(KMS_KEY_ARN, "us-west-1"), (KMS_MULTI_REGION_KEY_ARN, "us-east-2"), (KMS_ALIAS_ARN, "eu-central-1")],
    ids=["key", "multi-region-key", "alias"],
)
def test_prints_the_token(cli, token_source, kms_key_arn, region):
    """
    stdout is the token and a newline. The token is the organization's, asked for with the one permission and no
    repositories, as the App, with a signer for the key in its ARN's region: a key's ARN or an alias's.
    """
    result = cli(kms_key_arn=kms_key_arn)

    assert result.exit_code == 0, result.output
    assert result.stdout == f"{SENTINEL_TOKEN}\n"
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
        ("kms_key_arn", "arn:aws:kms::123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"),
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
        ("org", ""),
    ],
)
def test_malformed_input_signs_nothing(cli, token_source, option, value):
    """A value of the wrong form exits 2 and says which option, before anything is signed or asked for."""
    result = cli(**{option: value})

    assert result.exit_code == 2
    assert result.stdout == ""
    assert f"Invalid value for '--{option.replace('_', '-')}'" in result.stderr
    cli.signer_class.assert_not_called()
    cli.source_class.assert_not_called()
    assert token_source.requests == []


@pytest.mark.parametrize("option", ["app_id", "kms_key_arn", "org"])
def test_missing_input_signs_nothing(cli, token_source, option):
    """Each input is required: without one, the command exits 2 before anything is signed or asked for."""
    result = cli(**{option: None})

    assert result.exit_code == 2
    assert result.stdout == ""
    assert f"Missing option '--{option.replace('_', '-')}'" in result.stderr
    cli.signer_class.assert_not_called()
    assert token_source.requests == []


@pytest.mark.parametrize("debug", [False, True], ids=["no-debug", "debug"])
def test_stdout_is_the_token_alone(cli, token_source, logs, debug):
    """
    With a token source that logs as the libraries can, stdout is still the token and nothing else, and the token
    and the JWT's signature are in no output and in no log record, with and without --debug.

    The INFO records, which ``setup_logging()`` sends to stdout, are on stderr instead. With --debug the other
    loggers' DEBUG records are on stderr too, the command's own among them: so PyGithub's and botocore's would be,
    had they been logged.
    """
    token_source.noisy = True

    result = cli(debug=debug)

    assert result.exit_code == 0, result.output
    assert result.stdout == f"{SENTINEL_TOKEN}\n"
    assert TOOLKIT_INFO in result.stderr
    assert LIBRARY_INFO in result.stderr
    assert (COMMAND_DEBUG in result.stderr) is debug
    for secret in (SENTINEL_TOKEN, SENTINEL_SIGNATURE):
        assert secret not in result.stderr
        assert secret not in logs.text
    assert COMMAND_DEBUG in logs.text


@pytest.mark.parametrize(
    "unprotected, leak",
    [
        ("_keep_logs_off_stdout", lambda result: TOOLKIT_INFO in result.stdout and LIBRARY_INFO in result.stdout),
        (
            "_keep_bodies_out_of_logs",
            lambda result: SENTINEL_TOKEN in result.stderr and SENTINEL_SIGNATURE in result.stderr,
        ),
    ],
    ids=["info-on-stdout", "bodies-on-stderr"],
)
def test_noisy_token_source_leaks_without_the_command_s_care(cli, token_source, unprotected, leak):
    """
    The control of ``test_stdout_is_the_token_alone``: with either of the command's two changes to logging patched
    out, the same token source puts INFO records on stdout, or the token and the signature on stderr. So that test
    fails if the command stops making either change.
    """
    token_source.noisy = True

    with mock.patch.object(CMD, unprotected):
        result = cli(debug=True)

    assert result.exit_code == 0, result.output
    assert leak(result)


@pytest.mark.parametrize("debug", [False, True], ids=["no-debug", "debug"])
def test_core_token_source(cli, github_app, logs, debug):
    """
    With infrahouse-core's GitHubAppTokenSource, a fake signer in KMS's place, and PyGithub's own logging: GitHub is
    asked for a token with the one permission and no repositories, as the App; stdout is the token alone; and the
    token is in no other output and in no log record, with and without --debug.
    """
    result = cli(debug=debug, real_token_source=True)

    assert result.exit_code == 0, result.output
    assert result.stdout == f"{SENTINEL_TOKEN}\n"
    cli.signer_class.assert_called_once_with(KMS_KEY_ARN, region="us-west-1")
    cli.source_class.assert_called_once_with(APP_ID, cli.signer_class.return_value)
    assert cli.signer_class.return_value.payloads
    assert all(payload["iss"] == str(APP_ID) for payload in cli.signer_class.return_value.payloads)
    assert github_app.token_requests == [{"permissions": PERMISSIONS}]
    assert SENTINEL_TOKEN not in result.stderr
    assert SENTINEL_TOKEN not in logs.text
    assert (COMMAND_DEBUG in result.stderr) is debug


def test_pygithub_logs_the_token_without_the_command_s_care(cli, logs):
    """
    The control of ``test_core_token_source``, and why the command keeps PyGithub's logger above DEBUG: without
    that, PyGithub logs GitHub's answer, the token in it, and --debug prints it on stderr.

    If PyGithub stops logging answers, this fails, and the command needs that care no more.
    """
    with mock.patch.object(CMD, "_keep_bodies_out_of_logs"):
        result = cli(debug=True, real_token_source=True)

    assert result.exit_code == 0, result.output
    assert result.stdout == f"{SENTINEL_TOKEN}\n"
    assert SENTINEL_TOKEN in result.stderr
    assert [record.name for record in logs.records if SENTINEL_TOKEN in record.getMessage()] == ["github.Requester"]
