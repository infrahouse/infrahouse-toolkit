"""
cli module exceptions.
"""

from infrahouse_toolkit.cli.exceptions import IHCLIError


class IHGithubError(IHCLIError):
    """ih-github errors."""


class IHVariableNotFound(IHGithubError):
    """GitHub variable doesn't exist."""


class IHRunnerAppTokenError(IHGithubError):
    """
    ``ih-github runner-app-token`` got no installation token of the runner App. The message says what failed, on one
    line. It holds no token and no text from GitHub's or AWS's answers, and the error under it isn't chained: that
    one can hold both.
    """


class IHRunnerAppJWTNotSigned(IHRunnerAppTokenError):
    """AWS didn't sign the App's JWT: KMS refused to, or couldn't be called."""


class IHRunnerAppNotInstalled(IHRunnerAppTokenError):
    """The App has no installation in the organization."""


class IHRunnerAppTokenNotGranted(IHRunnerAppTokenError):
    """GitHub gave no token: it refused the App's JWT or the request for the token, or didn't answer."""


class IHRunnerAppTokenUnusable(IHRunnerAppTokenError):
    """
    GitHub's answers can't be used: one isn't what its API documents, or it holds no token of visible ASCII
    characters.
    """
