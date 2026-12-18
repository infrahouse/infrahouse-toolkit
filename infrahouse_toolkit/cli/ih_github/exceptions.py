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
    line, and never holds a token.
    """


class IHRunnerAppJWTNotSigned(IHRunnerAppTokenError):
    """AWS didn't sign the App's JWT: KMS refused to, or couldn't be called."""


class IHRunnerAppNotInstalled(IHRunnerAppTokenError):
    """The App has no installation in the organization."""


class IHRunnerAppTokenNotGranted(IHRunnerAppTokenError):
    """GitHub gave no token: it refused the App's JWT or the request for the token, or couldn't be reached."""


class IHRunnerAppTokenUnusable(IHRunnerAppTokenError):
    """GitHub's answer holds no token that can be printed: none, or one that isn't visible ASCII characters."""
