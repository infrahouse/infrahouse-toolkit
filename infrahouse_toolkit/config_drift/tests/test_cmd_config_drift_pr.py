"""
Tests for ``ih-github config-drift-pr``, against a fake GitHub API and a fake token source (see ``conftest.py``).

They cover the ticket's cases (IH-215): a new pull request; a new commit on an open one; a stale branch without a
pull request replaced; a fork's pull request ignored; a failed token, with nothing pushed; a missing label; and the
token in no output or log, with and without ``--debug``.
"""

import logging

import pytest
from botocore.exceptions import ClientError, NoCredentialsError
from github import GithubException
from infrahouse_core.exceptions import IHGitHubTokenScopeError
from requests import HTTPError

from infrahouse_toolkit.config_drift.tests.conftest import (
    APP_ID,
    BRANCH,
    FORK,
    KMS_ALIAS_ARN,
    OWNER,
    PERMISSIONS,
    REPOSITORY,
    REPOSITORY_NAME,
    RUN_URL,
    SENTINEL_TOKEN,
)

#: The texts of github-control's drift workflow (modules/service-repo/templates/terraform-drift.yml), unchanged.
COMMIT_MESSAGE = (
    "[config-drift] Reconcile configuration drift in production\n"
    "\n"
    f"The drift check found that production differs from its configuration: {RUN_URL}\n"
)
PULL_REQUEST_TITLE = "[config-drift] Reconcile Terraform configuration drift in production"
PULL_REQUEST_BODY = (
    f"The daily drift check found that production differs from its configuration: {RUN_URL}\n"
    "\n"
    "Merging this pull request applies the configuration again. The GitHub App infrahouse-config-drift\n"
    "opened it, so CI plans it like any other pull request. A later drift check that still finds changes\n"
    "pushes a new empty commit here, and CI plans production again.\n"
)
PULL_URL = f"https://github.com/{REPOSITORY}/pull"


def assert_drift_commit(github, sha: str, parent: str) -> None:
    """
    Assert that ``sha`` is the one commit the command created, and that it is the drift commit: empty, on ``parent``,
    and created with no author or committer of its own, so that GitHub makes it the App's bot's.
    """
    tree = github.commits[parent]["tree"]
    assert github.created_commits == [{"message": COMMIT_MESSAGE, "tree": tree, "parents": [parent]}]
    assert github.commits[sha] == {"tree": tree, "parents": [parent], "message": COMMIT_MESSAGE}


def test_new_pull_request(cli, github, token_source):
    """No drift branch and no pull request: the commit goes on the planned commit, and a pull request opens."""
    result = cli()

    assert result.exit_code == 0, result.output
    assert result.stdout == f"Opened {PULL_URL}/1\n"
    cli.signer_class.assert_called_once_with(KMS_ALIAS_ARN, region="us-west-1")
    cli.source_class.assert_called_once_with(APP_ID, cli.signer_class.return_value)
    assert token_source.requests == [
        {"github_org_name": OWNER, "permissions": PERMISSIONS, "repositories": [REPOSITORY_NAME]}
    ]
    assert list(github.refs) == [BRANCH]
    assert_drift_commit(github, github.refs[BRANCH], github.planned)
    [pull] = github.pulls
    assert (pull["branch"], pull["head_repository"], pull["state"]) == (BRANCH, REPOSITORY, "open")
    assert (pull["title"], pull["body"], pull["labels"]) == (PULL_REQUEST_TITLE, PULL_REQUEST_BODY, ["config-drift"])


def test_new_commit_on_open_pull_request(cli, github):
    """An open pull request from the drift branch: a commit on top of the branch, as a fast forward."""
    earlier = github.add_commit(COMMIT_MESSAGE, parents=(github.add_commit("An earlier planned commit"),))
    github.refs[BRANCH] = earlier
    pull = github.add_pull(BRANCH, REPOSITORY)
    pull["labels"].append("config-drift")

    result = cli()

    assert result.exit_code == 0, result.output
    assert result.stdout == (
        f"Pushed a new commit to pull request #1 ({BRANCH}), so that CI plans production again: {PULL_URL}/1\n"
    )
    assert_drift_commit(github, github.refs[BRANCH], earlier)
    [update] = [request for request in github.writes if request.method == "PATCH"]
    assert update.body["force"] is False
    assert github.pulls == [pull]


def test_open_pull_request_needs_no_label(cli, github):
    """Without the label, a new commit still goes on the open pull request: only a new pull request needs it."""
    github.labels.clear()
    github.refs[BRANCH] = github.add_commit(COMMIT_MESSAGE, parents=(github.planned,))
    github.add_pull(BRANCH, REPOSITORY)

    result = cli()

    assert result.exit_code == 0, result.output
    assert result.stdout.startswith("Pushed a new commit to pull request #1")


def test_stale_branch_without_pull_request_is_replaced(cli, github):
    """A drift branch whose pull request was closed: it moves to a new commit on the planned commit."""
    stale = github.add_commit(COMMIT_MESSAGE, parents=(github.add_commit("A commit of last week"),))
    github.refs[BRANCH] = stale
    closed = github.add_pull(BRANCH, REPOSITORY, state="closed")

    result = cli()

    assert result.exit_code == 0, result.output
    assert result.stdout == f"Opened {PULL_URL}/2\n"
    assert_drift_commit(github, github.refs[BRANCH], github.planned)
    assert stale not in github.ancestors(github.refs[BRANCH])
    [update] = [request for request in github.writes if request.method == "PATCH"]
    assert update.body["force"] is True
    assert closed["state"] == "closed"
    assert [pull["number"] for pull in github.pulls if pull["state"] == "open"] == [2]


@pytest.mark.parametrize("head_repository", [FORK, None], ids=["fork", "deleted-fork"])
def test_fork_pull_request_is_ignored(cli, github, head_repository):
    """An open pull request from a fork's branch of the same name isn't the drift pull request."""
    fork_pull = github.add_pull(BRANCH, head_repository, sha="f" * 40)

    result = cli()

    assert result.exit_code == 0, result.output
    assert result.stdout == f"Opened {PULL_URL}/2\n"
    assert_drift_commit(github, github.refs[BRANCH], github.planned)
    assert github.pulls[0] == fork_pull
    assert github.pulls[1]["head_repository"] == REPOSITORY


@pytest.mark.parametrize(
    "error",
    [
        ClientError({"Error": {"Code": "AccessDeniedException", "Message": "not allowed to kms:Sign"}}, "Sign"),
        NoCredentialsError(),
        GithubException(401, {"message": "A JSON web token could not be decoded"}),
        HTTPError("422 Client Error: Unprocessable Entity for url: https://api.github.com/app/installations/1"),
        IHGitHubTokenScopeError("GitHub granted a token with permissions {}; it was revoked"),
        RuntimeError("Could not find installation of 123456 in organization infrahouse"),
    ],
    ids=["kms-refused", "no-credentials", "jwt-refused", "token-refused", "token-too-wide", "not-installed"],
)
def test_failed_token_pushes_nothing(cli, github, token_source, caplog, error):
    """Without a token, nothing reaches GitHub, and the error says what failed."""
    token_source.error = error

    result = cli()

    assert result.exit_code == 1
    assert result.stdout == ""
    assert github.requests == []
    assert f"Couldn't get the App's token for {REPOSITORY}" in caplog.text
    assert str(error) in caplog.text
    assert "Nothing was pushed." in caplog.text


def test_missing_label_pushes_nothing(cli, github, caplog):
    """
    No config-drift label in the repository: nothing is pushed, and the error says who creates the label.

    Decided: the command checks for the label before it creates anything, rather than let GitHub's API decide
    (its docs don't say what adding a label that doesn't exist does), or open a pull request without it.
    """
    github.labels.clear()

    result = cli()

    assert result.exit_code == 1
    assert github.writes == []
    assert (github.refs, github.pulls) == ({}, [])
    assert f"{REPOSITORY} has no label config-drift" in caplog.text
    assert "github-control" in caplog.text
    assert "Nothing was pushed." in caplog.text


def test_label_lookup_refused_pushes_nothing(cli, github, caplog):
    """GitHub doesn't say whether the label exists: nothing is pushed, and the error says what failed."""
    github.refuse("GET", r"^/labels/", 401, "Bad credentials")

    result = cli()

    assert result.exit_code == 1
    assert github.writes == []
    assert "Couldn't check for the label config-drift" in caplog.text
    assert "Nothing was pushed." in caplog.text


def test_pull_request_refused_after_push(cli, github, caplog):
    """
    GitHub refuses the pull request after the branch is pushed: the error says so, and the next run opens it.
    """
    github.refuse("POST", r"^/pulls$", 422, "Validation Failed")

    result = cli()

    assert result.exit_code == 1
    assert f"Pushed {BRANCH}, but couldn't open its pull request" in caplog.text
    assert "Validation Failed" in caplog.text
    assert BRANCH in github.refs
    assert github.pulls == []

    github.refusals.clear()
    result = cli()

    assert result.exit_code == 0, result.output
    assert result.stdout == f"Opened {PULL_URL}/1\n"


def test_label_refused_after_pull_request(cli, github, caplog):
    """GitHub refuses the label: the pull request is open, and the error names it."""
    github.refuse("POST", r"^/issues/[0-9]+/labels$", 422, "Validation Failed")

    result = cli()

    assert result.exit_code == 1
    assert f"Opened {PULL_URL}/1, but couldn't add the label config-drift" in caplog.text
    assert [pull["number"] for pull in github.pulls] == [1]


def test_branch_moved_under_open_pull_request(cli, github, caplog):
    """The branch moved after it was read: the update isn't forced, and the error says to re-run."""
    github.refs[BRANCH] = github.add_commit(COMMIT_MESSAGE, parents=(github.planned,))
    github.add_pull(BRANCH, REPOSITORY)
    github.refuse("PATCH", r"^/git/refs/heads/", 422, "Update is not a fast forward")

    result = cli()

    assert result.exit_code == 1
    assert f"Couldn't push the new commit to {BRANCH}" in caplog.text
    assert "Update is not a fast forward" in caplog.text
    assert "re-run the drift check" in caplog.text


@pytest.mark.parametrize(
    "variable, value",
    [
        ("CONFIG_DRIFT_APP_ID", "infrahouse-config-drift"),
        ("CONFIG_DRIFT_KMS_ALIAS_ARN", "alias/github-app-example"),
        ("GITHUB_REPOSITORY", REPOSITORY_NAME),
        ("GITHUB_SHA", "main"),
        ("GITHUB_RUN_ID", "latest"),
    ],
)
def test_invalid_input_asks_for_nothing(cli, github, token_source, monkeypatch, variable, value):
    """A value of the wrong form fails the command before any token is requested."""
    monkeypatch.setenv(variable, value)

    result = cli()

    assert result.exit_code == 2
    assert "Invalid value" in result.stderr
    assert (token_source.requests, github.requests) == ([], [])


@pytest.mark.parametrize("branch", ["main", "config-drift", "config-drift/", "feature/config-drift/production"])
def test_branch_outside_config_drift_is_refused(cli, github, token_source, branch):
    """The branch may be moved by force, so it must be a drift branch: config-drift/<something>."""
    result = cli("--branch", branch)

    assert result.exit_code == 2
    assert "Invalid value for '--branch'" in result.stderr
    assert (token_source.requests, github.requests) == ([], [])


@pytest.mark.parametrize("debug", [False, True], ids=["no-debug", "debug"])
@pytest.mark.parametrize("case", ["new", "update", "refused"])
def test_token_in_no_output_or_log(cli, github, logs, debug, case):
    """
    The token is in the Authorization header of each request to GitHub, and nowhere else: not in stdout, stderr
    or any log record, at any level, with or without --debug; not in a URL or a request body; and in no
    environment variable while the command runs.
    """
    if case == "update":
        github.refs[BRANCH] = github.add_commit(COMMIT_MESSAGE, parents=(github.planned,))
        github.add_pull(BRANCH, REPOSITORY)
    if case == "refused":
        github.refuse("POST", r"^/pulls$", 422, "Validation Failed")

    result = cli(debug=debug)

    assert result.exit_code == (1 if case == "refused" else 0), result.output
    assert github.requests
    assert all(request.authorization == f"token {SENTINEL_TOKEN}" for request in github.requests)
    assert not any(SENTINEL_TOKEN in request.url or SENTINEL_TOKEN in str(request.body) for request in github.requests)
    assert not github.token_in_environment
    assert SENTINEL_TOKEN not in result.stdout
    assert SENTINEL_TOKEN not in result.stderr
    assert logs.records
    assert SENTINEL_TOKEN not in logs.text
    if debug and logging.getLogger("github").isEnabledFor(logging.DEBUG):
        # PyGithub logged its requests, with their headers, to stderr: the token's place says it was masked. (Older
        # PyGithub releases set their logger to INFO when imported, and log no requests.)
        assert f"{github.requests[0].method} https://api.github.com/repos/{REPOSITORY}/" in result.stderr
        assert "token (oauth token removed)" in result.stderr


@pytest.mark.parametrize("debug", [False, True], ids=["no-debug", "debug"])
def test_core_token_source(cli, github, logs, debug):
    """
    With infrahouse-core's GitHubAppTokenSource, a fake signer in KMS's place: the token is requested for this
    repository only, with the permissions the pull request needs; and it is in no output or log, with or without
    --debug, though PyGithub logs the App's requests too.
    """
    result = cli(debug=debug, real_token_source=True)

    assert result.exit_code == 0, result.output
    assert f"Opened {PULL_URL}/1\n" in result.stdout
    cli.signer_class.assert_called_once_with(KMS_ALIAS_ARN, region="us-west-1")
    assert cli.signer_class.return_value.payloads
    assert all(payload["iss"] == str(APP_ID) for payload in cli.signer_class.return_value.payloads)
    assert github.token_requests == [{"repositories": [REPOSITORY_NAME], "permissions": PERMISSIONS}]
    assert not github.token_in_environment
    assert SENTINEL_TOKEN not in result.stdout
    assert SENTINEL_TOKEN not in result.stderr
    assert SENTINEL_TOKEN not in logs.text
    if debug and logging.getLogger("github").isEnabledFor(logging.DEBUG):
        assert "GET https://api.github.com/app/installations" in result.stderr


def test_options_override_the_environment(cli, github):
    """Each input can be an option instead of the variable the workflows set."""
    other = github.add_commit("Another planned commit")

    result = cli("--sha", other, "--run-id", "5", "--run-attempt", "1")

    assert result.exit_code == 0, result.output
    [commit] = github.created_commits
    assert commit["parents"] == [other]
    assert commit["message"].endswith(f"https://github.com/{REPOSITORY}/actions/runs/5/attempts/1\n")
