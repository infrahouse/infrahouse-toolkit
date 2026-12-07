"""
Fixtures for the drift pull request tests: a fake of GitHub's REST API, a fake token source, and the command line.

Nothing here reaches GitHub or AWS. Every value that looks like a credential is fake, and the AWS account in the KMS
alias ARN is AWS's documented example account.
"""

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass
from importlib import import_module
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from unittest import mock
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
import responses
from click.testing import CliRunner, Result
from infrahouse_core.github import GitHubTokenSource

from infrahouse_toolkit.cli.ih_github import ih_github

#: A fake installation token. Long and unique, so that a search for it can't match by accident, and not shaped like a
#: real one (``ghs_...``), so that no secret scanner takes it for one.
SENTINEL_TOKEN = "fake-installation-token-sentinel-6b1f0c2e9d4a7f35"

OWNER = "infrahouse"
REPOSITORY_NAME = "drift-example"
#: The repository the drift check runs in.
REPOSITORY = f"{OWNER}/{REPOSITORY_NAME}"
#: A fork of it, with a branch of the drift branch's name.
FORK = "someone/drift-example"
BRANCH = "config-drift/production"
ENVIRONMENT = "production"
APP_ID = 123456
KMS_ALIAS_ARN = "arn:aws:kms:us-west-1:123456789012:alias/github-app-example"
RUN_ID = 987654321
RUN_ATTEMPT = 2
RUN_URL = f"https://github.com/{REPOSITORY}/actions/runs/{RUN_ID}/attempts/{RUN_ATTEMPT}"
#: The permissions the token is requested with.
PERMISSIONS = {"contents": "write", "issues": "write", "pull_requests": "write"}

API = "https://api.github.com"

#: The command's module. mock.patch() can't find it by name: ih_github's attributes are the click commands.
CMD = import_module("infrahouse_toolkit.cli.ih_github.cmd_config_drift_pr")
#: The ih-github group's module, which calls setup_logging().
GROUP = import_module("infrahouse_toolkit.cli.ih_github")


@dataclass
class FakeRequest:
    """A request that reached :class:`FakeGitHub`."""

    method: str
    url: str
    authorization: Optional[str]
    body: Any


class FakeGitHub:
    """
    GitHub's REST API for one repository, :data:`REPOSITORY`, in memory: as much of it as ``ih-github
    config-drift-pr`` uses. It answers through :mod:`responses`, so PyGithub's own requests reach it.

    It answers only requests made with the installation token ``token``, and records every request. It lists open
    pull requests by the head branch's name, whatever owner ``head=owner:branch`` names, as ``gh pr list --head``
    does: so it is the command's own check of the head repository that leaves a fork's pull request out.

    Commits have a tree, parents and a message; trees are only names. A ref update that isn't forced must be a fast
    forward, as GitHub's.

    :param token: The installation token it accepts.
    """

    def __init__(self, token: str):
        self.commits: Dict[str, dict] = {}
        self.refs: Dict[str, str] = {}
        self.labels = {"config-drift"}
        self.pulls: List[dict] = []
        self.requests: List[FakeRequest] = []
        #: Whether the token was in an environment variable while a request was made.
        self.token_in_environment = False
        self._token = token
        self._refusals: List[Tuple[str, re.Pattern, int, str]] = []
        self._routes: List[Tuple[str, re.Pattern, Callable]] = [
            ("GET", re.compile(r"^/pulls$"), self._list_pulls),
            ("POST", re.compile(r"^/pulls$"), self._create_pull),
            ("GET", re.compile(r"^/git/ref/heads/(?P<branch>.+)$"), self._get_ref),
            ("PATCH", re.compile(r"^/git/refs/heads/(?P<branch>.+)$"), self._update_ref),
            ("POST", re.compile(r"^/git/refs$"), self._create_ref),
            ("GET", re.compile(r"^/git/commits/(?P<sha>[0-9a-f]{40})$"), self._get_commit),
            ("POST", re.compile(r"^/git/commits$"), self._create_commit),
            ("GET", re.compile(r"^/labels/(?P<name>[^/]+)$"), self._get_label),
            ("POST", re.compile(r"^/issues/(?P<number>[0-9]+)/labels$"), self._add_labels),
        ]

    # --- Public properties ---

    @property
    def created_commits(self) -> List[dict]:
        """The bodies of the requests that created a commit, in order."""
        return [request.body for request in self.requests if request.method == "POST" and "/git/commits" in request.url]

    @property
    def writes(self) -> List[FakeRequest]:
        """The requests that would change something on GitHub."""
        return [request for request in self.requests if request.method != "GET"]

    # --- Public methods ---

    def add_commit(self, message: str, parents: Tuple[str, ...] = ()) -> str:
        """
        Add a commit with a tree of its own.

        :param message: Its message.
        :param parents: Its parents' SHAs.
        :return: Its SHA.
        """
        return self._store_commit(f"tree-of-{message}", list(parents), message)

    def add_pull(self, branch: str, head_repository: Optional[str], state: str = "open", sha: str = "") -> dict:
        """
        Add a pull request into ``main``.

        :param branch: Its head branch.
        :param head_repository: The head branch's repository: :data:`REPOSITORY`, a fork, or ``None`` for a deleted
            fork.
        :param state: ``open`` or ``closed``.
        :param sha: The head commit of a branch in another repository than :data:`REPOSITORY`.
        :return: The pull request.
        """
        pull = {
            "number": len(self.pulls) + 1,
            "state": state,
            "branch": branch,
            "head_repository": head_repository,
            "sha": sha,
            "title": f"A pull request from {head_repository}:{branch}",
            "body": "",
            "labels": [],
        }
        self.pulls.append(pull)
        return pull

    def ancestors(self, sha: str) -> List[str]:
        """
        :param sha: A commit's SHA.
        :return: The commit and its ancestors' SHAs, the commit first.
        """
        result, todo = [], [sha]
        while todo:
            current = todo.pop(0)
            if current not in result:
                result.append(current)
                todo.extend(self.commits[current]["parents"])
        return result

    def refuse(self, method: str, path_pattern: str, status: int, message: str) -> None:
        """
        Answer the requests whose path in the repository matches ``path_pattern`` with an error.

        :param method: The requests' method.
        :param path_pattern: A regular expression, searched in the path after ``/repos/<owner>/<name>``.
        :param status: The error's HTTP status.
        :param message: The error's message.
        """
        self._refusals.append((method, re.compile(path_pattern), status, message))

    def register(self, requests_mock: responses.RequestsMock) -> None:
        """
        Answer every request to GitHub's API that ``requests_mock`` intercepts.

        :param requests_mock: The :mod:`responses` mock.
        """
        for method in ("GET", "POST", "PATCH", "PUT", "DELETE"):
            requests_mock.add_callback(method, re.compile(rf"{re.escape(API)}/.*"), callback=self._answer)

    # --- Private methods ---

    def _answer(self, request) -> Tuple[int, dict, str]:
        url = urlsplit(request.url)
        path = unquote(url.path)
        body = json.loads(request.body) if request.body else None
        authorization = request.headers.get("Authorization")
        self.requests.append(FakeRequest(request.method, request.url, authorization, body))
        self.token_in_environment |= any(self._token in value for value in os.environ.values())

        if authorization != f"token {self._token}":
            return self._json(401, {"message": "Bad credentials"})
        prefix = f"/repos/{REPOSITORY}"
        if not path.startswith(f"{prefix}/"):
            return self._json(404, {"message": "Not Found"})
        path = path[len(prefix) :]
        for method, pattern, status, message in self._refusals:
            if method == request.method and pattern.search(path):
                return self._json(status, {"message": message})
        for method, pattern, handler in self._routes:
            match = pattern.match(path)
            if method == request.method and match:
                return handler(match=match, query=parse_qs(url.query), body=body)
        return self._json(404, {"message": "Not Found"})

    def _add_labels(self, match: re.Match, body: Any, **_) -> Tuple[int, dict, str]:
        pull = self._pull(int(match["number"]))
        names = body["labels"] if isinstance(body, dict) else body
        if pull is None:
            return self._json(404, {"message": "Not Found"})
        if not set(names) <= self.labels:
            # GitHub's docs don't say what it does with a label that doesn't exist; the command checks first.
            return self._json(422, {"message": "Validation Failed"})
        pull["labels"].extend(name for name in names if name not in pull["labels"])
        return self._json(200, [{"name": name} for name in pull["labels"]])

    def _commit_json(self, sha: str) -> dict:
        commit = self.commits[sha]
        return {
            "sha": sha,
            "url": f"{API}/repos/{REPOSITORY}/git/commits/{sha}",
            "message": commit["message"],
            "tree": {"sha": commit["tree"], "url": f"{API}/repos/{REPOSITORY}/git/trees/{commit['tree']}"},
            "parents": [
                {"sha": parent, "url": f"{API}/repos/{REPOSITORY}/git/commits/{parent}"} for parent in commit["parents"]
            ],
        }

    def _create_commit(self, body: dict, **_) -> Tuple[int, dict, str]:
        if any(parent not in self.commits for parent in body.get("parents", [])):
            return self._json(422, {"message": "Parent SHA does not exist or is not a commit object"})
        if body.get("tree") not in {commit["tree"] for commit in self.commits.values()}:
            return self._json(422, {"message": "Tree SHA does not exist"})
        sha = self._store_commit(body["tree"], list(body["parents"]), body["message"])
        return self._json(201, self._commit_json(sha))

    def _create_pull(self, body: dict, **_) -> Tuple[int, dict, str]:
        branch = body["head"].split(":")[-1]
        if branch not in self.refs or body["base"] != "main":
            return self._json(422, {"message": "Validation Failed"})
        if any(self._is_open_here(pull, branch) for pull in self.pulls):
            return self._json(422, {"message": f"A pull request already exists for {OWNER}:{branch}."})
        pull = self.add_pull(branch, REPOSITORY)
        pull.update(title=body["title"], body=body["body"])
        return self._json(201, self._pull_json(pull))

    def _create_ref(self, body: dict, **_) -> Tuple[int, dict, str]:
        ref, sha = body["ref"], body["sha"]
        if not ref.startswith("refs/heads/") or sha not in self.commits:
            return self._json(422, {"message": "Validation Failed"})
        branch = ref[len("refs/heads/") :]
        if branch in self.refs:
            return self._json(422, {"message": "Reference already exists"})
        self.refs[branch] = sha
        return self._json(201, self._ref_json(branch))

    def _get_commit(self, match: re.Match, **_) -> Tuple[int, dict, str]:
        if match["sha"] not in self.commits:
            return self._json(404, {"message": "Not Found"})
        return self._json(200, self._commit_json(match["sha"]))

    def _get_label(self, match: re.Match, **_) -> Tuple[int, dict, str]:
        name = match["name"]
        if name not in self.labels:
            return self._json(404, {"message": "Not Found"})
        return self._json(200, {"name": name, "color": "d93f0b", "url": f"{API}/repos/{REPOSITORY}/labels/{name}"})

    def _get_ref(self, match: re.Match, **_) -> Tuple[int, dict, str]:
        if match["branch"] not in self.refs:
            return self._json(404, {"message": "Not Found"})
        return self._json(200, self._ref_json(match["branch"]))

    @staticmethod
    def _is_open_here(pull: dict, branch: str) -> bool:
        return pull["state"] == "open" and pull["branch"] == branch and pull["head_repository"] == REPOSITORY

    @staticmethod
    def _json(status: int, data: Any) -> Tuple[int, dict, str]:
        return status, {"Content-Type": "application/json"}, json.dumps(data)

    def _list_pulls(self, query: dict, **_) -> Tuple[int, dict, str]:
        state = query.get("state", ["open"])[0]
        branch = query["head"][0].split(":")[-1] if "head" in query else None
        pulls = [
            self._pull_json(pull)
            for pull in self.pulls
            if (state == "all" or pull["state"] == state) and (branch is None or pull["branch"] == branch)
        ]
        return self._json(200, pulls)

    def _pull(self, number: int) -> Optional[dict]:
        return next((pull for pull in self.pulls if pull["number"] == number), None)

    def _pull_json(self, pull: dict) -> dict:
        number, head_repository = pull["number"], pull["head_repository"]
        here = head_repository == REPOSITORY
        return {
            "number": number,
            "state": pull["state"],
            "title": pull["title"],
            "body": pull["body"],
            "url": f"{API}/repos/{REPOSITORY}/pulls/{number}",
            "html_url": f"https://github.com/{REPOSITORY}/pull/{number}",
            "issue_url": f"{API}/repos/{REPOSITORY}/issues/{number}",
            "head": {
                "ref": pull["branch"],
                "sha": self.refs.get(pull["branch"], "") if here else pull["sha"],
                "label": f"{(head_repository or 'ghost/unknown').split('/')[0]}:{pull['branch']}",
                "repo": self._repository_json(head_repository) if head_repository else None,
            },
            "base": {"ref": "main", "repo": self._repository_json(REPOSITORY)},
            "labels": [{"name": name} for name in pull["labels"]],
        }

    def _ref_json(self, branch: str) -> dict:
        sha = self.refs[branch]
        return {
            "ref": f"refs/heads/{branch}",
            "url": f"{API}/repos/{REPOSITORY}/git/refs/heads/{branch}",
            "object": {"sha": sha, "type": "commit", "url": f"{API}/repos/{REPOSITORY}/git/commits/{sha}"},
        }

    @staticmethod
    def _repository_json(full_name: str) -> dict:
        owner, name = full_name.split("/")
        return {
            "full_name": full_name,
            "name": name,
            "owner": {"login": owner},
            "url": f"{API}/repos/{full_name}",
            "fork": full_name != REPOSITORY,
        }

    def _store_commit(self, tree: str, parents: List[str], message: str) -> str:
        sha = hashlib.sha1(f"{len(self.commits)}\0{tree}\0{parents}\0{message}".encode()).hexdigest()
        self.commits[sha] = {"tree": tree, "parents": parents, "message": message}
        return sha

    def _update_ref(self, match: re.Match, body: dict, **_) -> Tuple[int, dict, str]:
        branch, sha = match["branch"], body["sha"]
        if branch not in self.refs:
            return self._json(422, {"message": "Reference does not exist"})
        if sha not in self.commits:
            return self._json(422, {"message": "Object does not exist"})
        if not body.get("force") and self.refs[branch] not in self.ancestors(sha):
            return self._json(422, {"message": "Update is not a fast forward"})
        self.refs[branch] = sha
        return self._json(200, self._ref_json(branch))


class FakeTokenSource(GitHubTokenSource):
    """
    A token source that returns ``token`` or raises ``error``, and records what it was asked for.

    :param token: The token it returns.
    :param error: The exception it raises instead.
    """

    def __init__(self, token: str = SENTINEL_TOKEN, error: Optional[Exception] = None):
        self.requests: List[dict] = []
        self._token = token
        self._error = error

    def installation_token(
        self, github_org_name: str, permissions: Optional[dict] = None, repositories: Optional[List[str]] = None
    ) -> str:
        self.requests.append(
            {"github_org_name": github_org_name, "permissions": permissions, "repositories": repositories}
        )
        if self._error is not None:
            raise self._error
        return self._token


class RecordList(logging.Handler):
    """A log handler that keeps every record it gets."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records: List[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    @property
    def text(self) -> str:
        """Every record, formatted with its exception and stack, if any."""
        formatter = logging.Formatter("%(name)s %(levelname)s %(message)s")
        return "\n".join(formatter.format(record) for record in self.records)


@pytest.fixture(name="github")
def _github() -> Iterator[FakeGitHub]:
    """
    The fake GitHub API, with one commit, ``github.planned``: the commit the drift check planned. The drift branch
    doesn't exist, and there is no pull request. Any request that isn't to GitHub's API fails.
    """
    fake = FakeGitHub(SENTINEL_TOKEN)
    fake.planned = fake.add_commit("Merge pull request #41 from infrahouse/new-image")
    with responses.RequestsMock(assert_all_requests_are_fired=False) as requests_mock:
        fake.register(requests_mock)
        yield fake


@pytest.fixture(name="token_source")
def _token_source() -> FakeTokenSource:
    """A token source that returns :data:`SENTINEL_TOKEN`."""
    return FakeTokenSource()


@pytest.fixture(name="logs")
def _logs() -> Iterator[RecordList]:
    """
    The log records of a command run with the real ``setup_logging()``: it is called as the command calls it, and
    then a :class:`RecordList` is added to the root logger. The root logger's handlers and level, and those of the
    loggers ``setup_logging()`` changes, are restored afterwards.
    """
    records = RecordList()
    root, botocore = logging.getLogger(), logging.getLogger("botocore")
    saved = (list(root.handlers), root.level, botocore.level)
    real_setup_logging = GROUP.setup_logging

    def _setup_logging(**kwargs):
        real_setup_logging(**kwargs)
        root.addHandler(records)

    with mock.patch.object(GROUP, "setup_logging", side_effect=_setup_logging):
        yield records
    root.handlers, botocore.level = saved[0], saved[2]
    root.setLevel(saved[1])


@pytest.fixture(name="cli")
def _cli(monkeypatch, github, token_source) -> Callable[..., Result]:
    """
    Run ``ih-github [--debug] config-drift-pr --branch BRANCH --environment ENVIRONMENT`` with the environment a drift
    workflow's job has, against the fake GitHub API and with the fake token source.

    ``KMSSigner`` and ``GitHubAppTokenSource`` are mocked in the command: ``cli.signer_class`` and
    ``cli.source_class``. ``setup_logging()`` is patched out, unless the test uses the ``logs`` fixture.
    """
    environment = {
        "CONFIG_DRIFT_APP_ID": str(APP_ID),
        "CONFIG_DRIFT_KMS_ALIAS_ARN": KMS_ALIAS_ARN,
        "GITHUB_REPOSITORY": REPOSITORY,
        "GITHUB_SHA": github.planned,
        "GITHUB_RUN_ID": str(RUN_ID),
        "GITHUB_RUN_ATTEMPT": str(RUN_ATTEMPT),
    }
    for name, value in environment.items():
        monkeypatch.setenv(name, value)

    def _run(*options: str, debug: bool = False) -> Result:
        arguments = [*(["--debug"] if debug else []), "config-drift-pr", "--branch", BRANCH]
        arguments += ["--environment", ENVIRONMENT, *options]
        with mock.patch.object(CMD, "KMSSigner") as signer_class, mock.patch.object(
            CMD, "GitHubAppTokenSource", return_value=token_source
        ) as source_class:
            _run.signer_class, _run.source_class = signer_class, source_class
            if isinstance(GROUP.setup_logging, mock.Mock):
                return CliRunner().invoke(ih_github, arguments)
            with mock.patch.object(GROUP, "setup_logging"):
                return CliRunner().invoke(ih_github, arguments)

    return _run
