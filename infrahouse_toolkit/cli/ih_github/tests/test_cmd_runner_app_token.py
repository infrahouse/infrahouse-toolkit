"""
Tests for ``ih-github runner-app-token`` (SEC-94), through click's runner, with the token source stubbed.

Nothing here reaches GitHub or AWS. Every value that looks like a credential is fake, and the AWS account in the ARNs
is AWS's documented example account.
"""

import inspect
import logging
from importlib import import_module
from typing import Callable, Iterator, List, Optional
from unittest import mock

import pytest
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

#: The command's module. mock.patch() can't find it by name: ih_github's attributes are the click commands.
CMD = import_module("infrahouse_toolkit.cli.ih_github.cmd_runner_app_token")
#: The ih-github group's module, which calls setup_logging().
GROUP = import_module("infrahouse_toolkit.cli.ih_github")


class FakeTokenSource(GitHubTokenSource):
    """
    A token source, in GitHubAppTokenSource's place, that returns ``token`` or raises ``error``, and records what it
    was asked for.

    :param token: The token it returns. Tests may set another, of any type.
    :param error: The exception it raises instead. Tests may set it later.
    """

    def __init__(self, token: object = SENTINEL_TOKEN, error: Optional[Exception] = None):
        self.requests: List[dict] = []
        self.token = token
        self.error = error

    def installation_token(
        self, github_org_name: str, permissions: Optional[dict] = None, repositories: Optional[List[str]] = None
    ) -> str:
        self.requests.append(
            {"github_org_name": github_org_name, "permissions": permissions, "repositories": repositories}
        )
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


@pytest.fixture(name="logs")
def _logs() -> Iterator[RecordList]:
    """
    The log records of a command run with the real ``setup_logging()``: it is called as the group calls it, and then
    a :class:`RecordList` is added to the root logger. The root logger's handlers and level, and the levels of the
    loggers that ``setup_logging()`` or the command change, are restored afterwards.
    """
    records = RecordList()
    root = logging.getLogger()
    libraries = [logging.getLogger(name) for name in ("botocore", "github")]
    saved = (list(root.handlers), root.level, [library.level for library in libraries])
    real_setup_logging = GROUP.setup_logging

    def _setup_logging(**kwargs):
        real_setup_logging(**kwargs)
        root.addHandler(records)

    with mock.patch.object(GROUP, "setup_logging", side_effect=_setup_logging):
        yield records
    root.handlers = saved[0]
    root.setLevel(saved[1])
    for library, level in zip(libraries, saved[2]):
        library.setLevel(level)


@pytest.fixture(name="cli")
def _cli(logs, token_source) -> Callable[..., Result]:  # pylint: disable=unused-argument
    """
    Run ``ih-github [--debug] runner-app-token --app-id APP_ID --kms-key-arn KMS_KEY_ARN --org ORGANIZATION``. A
    keyword argument replaces an option's value, ``kms_key_arn="..."``, or leaves the option out, ``org=None``.

    ``setup_logging()`` is the real one (see the ``logs`` fixture), and stdout and stderr are click's runner's, apart.
    ``KMSSigner`` and ``GitHubAppTokenSource`` are mocked in the command, as ``cli.signer_class`` and
    ``cli.source_class``; the latter makes the fake token source.
    """

    def _run(debug: bool = False, **replaced: Optional[str]) -> Result:
        options = {"app_id": str(APP_ID), "kms_key_arn": KMS_KEY_ARN, "org": ORGANIZATION, **replaced}
        arguments = [*(["--debug"] if debug else []), "runner-app-token"]
        for name, value in options.items():
            if value is not None:
                arguments += [f"--{name.replace('_', '-')}", value]
        # Click 8.1 mixes stderr into stdout unless mix_stderr=False; click 8.2 removed the argument and keeps
        # them apart.
        split = {"mix_stderr": False} if "mix_stderr" in inspect.signature(CliRunner.__init__).parameters else {}
        signer_patch = mock.patch.object(CMD, "KMSSigner")
        source_patch = mock.patch.object(CMD, "GitHubAppTokenSource", return_value=token_source)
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
