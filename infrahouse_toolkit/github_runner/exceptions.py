"""
GitHub Actions runner exceptions.
"""

from infrahouse_toolkit.exceptions import IHException


class IHRunnerRegistrationError(IHException):
    """The runner couldn't be registered. The message never holds the registration token."""
