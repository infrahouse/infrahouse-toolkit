"""
:py:mod:`infrahouse_toolkit.terraform` exceptions.
"""

from infrahouse_toolkit.exceptions import IHException


class IHTFException(IHException):
    """Terraform related exceptions."""


class IHParseError(IHTFException):
    """Error happening when parsing fails."""


class IHPlanError(IHTFException):
    """A Terraform plan that can't be read or interpreted, so it can't be summarized."""
