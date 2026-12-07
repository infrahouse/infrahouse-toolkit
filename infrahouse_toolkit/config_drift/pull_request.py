"""
The drift pull request of a Terraform environment, opened or updated as a GitHub App through GitHub's REST API.
"""

from contextlib import contextmanager
from logging import getLogger
from typing import Iterator, Optional

from botocore.exceptions import BotoCoreError, ClientError
from github import Auth, Github, GithubException, UnknownObjectException
from github.PullRequest import PullRequest
from github.Repository import Repository
from infrahouse_core.exceptions import IHGitHubTokenScopeError
from infrahouse_core.github import GitHubTokenSource
from requests import RequestException

from infrahouse_toolkit.config_drift.drift_check import DriftCheck
from infrahouse_toolkit.config_drift.exceptions import IHConfigDriftError

LOG = getLogger(__name__)


class ConfigDriftPullRequest:
    """
    Opens the drift pull request of an environment, or pushes a new commit to the open one, as a GitHub App.

    The drift check planned the environment at its commit and found changes. The drift is recorded as an empty commit
    on the environment's drift branch and proposed as a pull request into ``main``, so that merging it applies the
    configuration again. If the branch's pull request is open, the commit goes on top of the branch instead, as a
    fast forward, so that CI plans the environment again. Only a pull request whose head is the branch in this
    repository counts: a fork's branch of the same name is not the drift branch.

    Everything goes through GitHub's REST API with one installation token of the App, for this repository only,
    with :attr:`PERMISSIONS`: no checkout, no ``git``, no credential helper. GitHub starts workflows for what an App
    pushes or opens, unlike what a job's ``GITHUB_TOKEN`` does, so CI plans the pull request. The token stays in this
    process: it is handed to PyGithub, which sends it only in the ``Authorization`` header and masks it in its debug
    log, and is in no attribute, message or log of this class.

    The commits are created with no author or committer of their own. GitHub's API then makes the authenticated
    user their author, and the committer the same: with an installation token, the App's bot, ``<app>[bot]``.
    GitHub verifies a bot's commits only when the request has no custom author or committer.

    :param token_source: Where the App's installation token comes from.
    :type token_source: GitHubTokenSource
    :param check: The drift check that found changes. Its branch, with no pull request open from it, is moved by
        force.
    :type check: DriftCheck
    """

    #: The branch drift pull requests go into.
    BASE = "main"
    #: The label of a drift pull request. github-control creates it in the repositories that have a drift workflow.
    LABEL = "config-drift"
    #: What the token may do: push the branch, open the pull request and label it. Nothing else, even if the App is
    #: later given more.
    PERMISSIONS = {"contents": "write", "issues": "write", "pull_requests": "write"}

    def __init__(self, token_source: GitHubTokenSource, check: DriftCheck):
        self._token_source = token_source
        self._check = check

    # --- Public properties ---

    @property
    def commit_message(self) -> str:
        """
        :return: The drift commit's message: a subject, and the run's URL in the body.
        :rtype: str
        """
        environment = self._check.environment
        return (
            f"[config-drift] Reconcile configuration drift in {environment}\n"
            "\n"
            f"The drift check found that {environment} differs from its configuration: {self._check.run_url}\n"
        )

    @property
    def pull_request_body(self) -> str:
        """
        :return: A new drift pull request's body.
        :rtype: str
        """
        environment = self._check.environment
        return (
            f"The daily drift check found that {environment} differs from its configuration: {self._check.run_url}\n"
            "\n"
            "Merging this pull request applies the configuration again. The GitHub App infrahouse-config-drift\n"
            "opened it, so CI plans it like any other pull request. A later drift check that still finds changes\n"
            f"pushes a new empty commit here, and CI plans {environment} again.\n"
        )

    @property
    def pull_request_title(self) -> str:
        """
        :return: A new drift pull request's title.
        :rtype: str
        """
        return f"[config-drift] Reconcile Terraform configuration drift in {self._check.environment}"

    # --- Public methods ---

    def open_or_update(self) -> str:
        """
        Push the drift commit: on top of the open drift pull request's branch, or on the planned commit, with a new
        pull request.

        :return: What was done, with the pull request's URL.
        :rtype: str
        :raises IHConfigDriftError: If anything failed. The message says what, and what was pushed.
        """
        with Github(auth=Auth.Token(self._token())) as github:
            with self._github_call(
                f"Couldn't read {self._check.repository}", "Nothing was pushed. Re-run the drift check."
            ):
                repository = github.get_repo(self._check.repository)
            pull = self._open_pull_request(repository)
            if pull is None:
                return self._open(repository)
            return self._update(repository, pull)

    # --- Private methods ---

    def _check_label(self, repository: Repository) -> None:
        """
        Check that the repository has :attr:`LABEL`, before anything is pushed.

        :param repository: The repository.
        :type repository: Repository
        :raises IHConfigDriftError: If it hasn't, or GitHub didn't say.
        """
        try:
            # PyGithub reads the label in get_label() or when its name is read, by its version and laziness.
            name = repository.get_label(self.LABEL).name
        except UnknownObjectException as err:
            raise IHConfigDriftError(
                f"{self._check.repository} has no label {self.LABEL}, which a new drift pull request gets:"
                " github-control creates it in the repositories that have a drift workflow. Nothing was pushed."
            ) from err
        except (GithubException, RequestException) as err:
            raise IHConfigDriftError(
                f"Couldn't check for the label {self.LABEL} in {self._check.repository}: {err}. Nothing was pushed."
            ) from err
        LOG.debug("%s has the label %s.", self._check.repository, name)

    def _create_commit(self, repository: Repository, parent_sha: str) -> str:
        """
        Create the drift commit: empty, on ``parent_sha``. Creating it pushes nothing; no branch points at it yet.

        :param repository: The repository.
        :type repository: Repository
        :param parent_sha: The commit it goes on.
        :type parent_sha: str
        :return: The new commit's SHA.
        :rtype: str
        :raises IHConfigDriftError: If GitHub refused or didn't answer.
        """
        with self._github_call(
            f"Couldn't create the drift commit on {parent_sha}", "Nothing was pushed. Re-run the drift check."
        ):
            parent = repository.get_git_commit(parent_sha)
            # The parent's tree: the commit changes no file. No author or committer: GitHub makes them the App's bot.
            commit = repository.create_git_commit(self.commit_message, parent.tree, [parent])
        LOG.debug("Created the drift commit %s on %s.", commit.sha, parent_sha)
        return commit.sha

    @contextmanager
    def _github_call(self, failure: str, consequence: str) -> Iterator[None]:
        """
        Turn an error of GitHub's API, or of the connection to it, into :class:`IHConfigDriftError`.

        :param failure: What failed.
        :type failure: str
        :param consequence: What was pushed, and what to do.
        :type consequence: str
        :raises IHConfigDriftError: ``failure: <the error>. consequence``.
        """
        try:
            yield
        except (GithubException, RequestException) as err:
            raise IHConfigDriftError(f"{failure}: {err}. {consequence}") from err

    def _move_branch(self, repository: Repository, sha: str) -> None:
        """
        Point the drift branch at ``sha``: create it, or move it by force. No open pull request uses it.

        :param repository: The repository.
        :type repository: Repository
        :param sha: The commit.
        :type sha: str
        :raises IHConfigDriftError: If GitHub refused or didn't answer.
        """
        with self._github_call(f"Couldn't push {self._check.branch}", "Nothing was pushed. Re-run the drift check."):
            try:
                # PyGithub reads the ref in get_git_ref() or when its object is read, by its version and laziness.
                ref = repository.get_git_ref(f"heads/{self._check.branch}")
                current: Optional[str] = ref.object.sha
            except UnknownObjectException:
                current = None
            if current is None:
                repository.create_git_ref(f"refs/heads/{self._check.branch}", sha)
            else:
                ref.edit(sha, force=True)
        LOG.debug("Moved %s from %s to %s.", self._check.branch, current, sha)

    def _open(self, repository: Repository) -> str:
        """
        Open the drift pull request: the drift commit on the planned commit, the branch moved to it, and a pull
        request with :attr:`LABEL`.

        :param repository: The repository.
        :type repository: Repository
        :return: What was done, with the pull request's URL.
        :rtype: str
        :raises IHConfigDriftError: If anything failed.
        """
        self._check_label(repository)
        self._move_branch(repository, self._create_commit(repository, self._check.sha))
        with self._github_call(
            f"Pushed {self._check.branch}, but couldn't open its pull request",
            "Re-run the drift check: with no pull request open, it moves the branch again and opens one.",
        ):
            pull = repository.create_pull(
                base=self.BASE, head=self._check.branch, title=self.pull_request_title, body=self.pull_request_body
            )
        with self._github_call(
            f"Opened {pull.html_url}, but couldn't add the label {self.LABEL}", "Add the label by hand."
        ):
            pull.add_to_labels(self.LABEL)
        return f"Opened {pull.html_url}"

    def _open_pull_request(self, repository: Repository) -> Optional[PullRequest]:
        """
        :param repository: The repository.
        :type repository: Repository
        :return: The open pull request from the drift branch in this repository, or ``None``. A fork's pull request
            from a branch of the same name doesn't count.
        :rtype: PullRequest
        :raises IHConfigDriftError: If GitHub refused or didn't answer.
        """
        with self._github_call(
            f"Couldn't list the open pull requests from {self._check.branch}",
            "Nothing was pushed. Re-run the drift check.",
        ):
            for pull in repository.get_pulls(state="open", head=f"{self._check.owner}:{self._check.branch}"):
                head_repository = pull.head.repo
                if (
                    pull.head.ref == self._check.branch
                    and head_repository is not None
                    and head_repository.full_name.lower() == self._check.repository.lower()
                ):
                    LOG.debug("Pull request #%d is open from %s.", pull.number, self._check.branch)
                    return pull
        return None

    def _token(self) -> str:
        """
        :return: The App's installation token for this repository only, with :attr:`PERMISSIONS`.
        :rtype: str
        :raises IHConfigDriftError: If the token source failed, or GitHub granted more than requested.
        """
        try:
            token = self._token_source.installation_token(
                self._check.owner, permissions=self.PERMISSIONS, repositories=[self._check.repository_name]
            )
        except (
            BotoCoreError,
            ClientError,
            GithubException,
            IHGitHubTokenScopeError,
            RequestException,
            RuntimeError,
        ) as err:
            # infrahouse-core puts no token in its errors' messages.
            raise IHConfigDriftError(
                f"Couldn't get the App's token for {self._check.repository}: {err}. Nothing was pushed."
            ) from err
        LOG.debug("Got the App's token for %s.", self._check.repository)
        return token

    def _update(self, repository: Repository, pull: PullRequest) -> str:
        """
        Push the drift commit on top of the open pull request's branch, as a fast forward.

        :param repository: The repository.
        :type repository: Repository
        :param pull: The open drift pull request.
        :type pull: PullRequest
        :return: What was done, with the pull request's URL.
        :rtype: str
        :raises IHConfigDriftError: If anything failed, the branch having moved among it.
        """
        with self._github_call(f"Couldn't read {self._check.branch}", "Nothing was pushed. Re-run the drift check."):
            ref = repository.get_git_ref(f"heads/{self._check.branch}")
            head = ref.object.sha
        sha = self._create_commit(repository, head)
        with self._github_call(
            f"Couldn't push the new commit to {self._check.branch}",
            "Nothing was pushed. If the branch moved, re-run the drift check.",
        ):
            ref.edit(sha, force=False)
        return (
            f"Pushed a new commit to pull request #{pull.number} ({self._check.branch}), so that CI plans"
            f" {self._check.environment} again: {pull.html_url}"
        )
