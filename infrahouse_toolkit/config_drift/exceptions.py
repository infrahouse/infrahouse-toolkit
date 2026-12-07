"""
Configuration drift exceptions.
"""

from infrahouse_toolkit.exceptions import IHException


class IHConfigDriftError(IHException):
    """
    The drift pull request couldn't be opened or updated. The message says what failed, what was pushed, and what to
    do about it. It never holds the installation token.
    """
