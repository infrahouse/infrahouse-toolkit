"""
Click parameter types of ``ih-ec2`` commands.
"""

from typing import Any, Optional

import click
from infrahouse_core.validation import validate_instance_id


class InstanceIdType(click.ParamType):
    """
    An EC2 instance ID, such as ``i-0123456789abcdef0``, checked by infrahouse-core's ``validate_instance_id()``.
    """

    name = "instance_id"

    def convert(self, value: Any, param: Optional[click.Parameter], ctx: Optional[click.Context]) -> str:
        """
        :param value: The argument.
        :param param: The parameter.
        :param ctx: The context.
        :return: The instance ID.
        """
        if not value:
            self.fail("an EC2 instance ID is required, such as i-0123456789abcdef0.", param, ctx)
        try:
            validate_instance_id(value)
        except ValueError as err:
            self.fail(str(err), param, ctx)
        return value


class ShellCommandType(click.ParamType):
    """A shell command line that isn't empty or blank."""

    name = "command"

    def convert(self, value: Any, param: Optional[click.Parameter], ctx: Optional[click.Context]) -> str:
        """
        :param value: The argument.
        :param param: The parameter.
        :param ctx: The context.
        :return: The command line, as given.
        """
        if not str(value).strip():
            self.fail("the command is empty.", param, ctx)
        return value


INSTANCE_ID = InstanceIdType()
SHELL_COMMAND = ShellCommandType()
