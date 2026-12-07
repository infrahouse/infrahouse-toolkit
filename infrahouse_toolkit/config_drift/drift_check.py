"""
The drift check that found changes in an environment.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class DriftCheck:
    """
    A drift check that found changes: where it ran, the commit it planned, and its environment's drift branch.

    :param repository: The repository, ``owner/name``.
    :type repository: str
    :param environment: The environment's name.
    :type environment: str
    :param branch: The environment's drift branch, ``config-drift/<environment>``.
    :type branch: str
    :param sha: The commit it planned.
    :type sha: str
    :param run_id: Its workflow run.
    :type run_id: int
    :param run_attempt: The run's attempt.
    :type run_attempt: int
    """

    repository: str
    environment: str
    branch: str
    sha: str
    run_id: int
    run_attempt: int

    @property
    def owner(self) -> str:
        """
        :return: The repository's owner.
        :rtype: str
        """
        return self.repository.split("/")[0]

    @property
    def repository_name(self) -> str:
        """
        :return: The repository's name, without the owner.
        :rtype: str
        """
        return self.repository.split("/")[1]

    @property
    def run_url(self) -> str:
        """
        :return: The URL of the workflow run, at its attempt.
        :rtype: str
        """
        return f"https://github.com/{self.repository}/actions/runs/{self.run_id}/attempts/{self.run_attempt}"
