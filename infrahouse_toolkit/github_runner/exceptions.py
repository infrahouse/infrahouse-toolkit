"""
GitHub Actions runner exceptions.
"""

from infrahouse_toolkit.exceptions import IHException


class IHRunnerHealthCheckError(IHException):
    """The health check of a runner's host couldn't run a command, or couldn't do what it decided."""


class IHRunnerRegistrationError(IHException):
    """The runner couldn't be registered. The message never holds the registration token."""
