"""
Click parameter types of ``ih-github`` commands.
"""

import math
import re
from typing import Any, Optional

import click
from botocore.exceptions import BotoCoreError, UnknownRegionError
from botocore.loaders import create_loader
from botocore.regions import EndpointResolver

from infrahouse_toolkit.cli.ih_github.silence import NoLogging


class PatternType(click.ParamType):
    """
    A string that a regular expression matches in full.

    :param name: The type's name, for ``--help``.
    :type name: str
    :param pattern: The regular expression.
    :type pattern: str
    :param description: What a value is, for the error: "<value> isn't <description>."
    :type description: str
    """

    def __init__(self, name: str, pattern: str, description: str):
        self.name = name
        self._pattern = re.compile(pattern)
        self._description = description

    def convert(self, value: Any, param: Optional[click.Parameter], ctx: Optional[click.Context]) -> str:
        """
        :param value: The value.
        :param param: The parameter.
        :param ctx: The context.
        :return: The value, as given.
        """
        if not isinstance(value, str) or not self._pattern.fullmatch(value):
            self.fail(f"{value!r} isn't {self._description}.", param, ctx)
        return value


class AWSPartitionARN(PatternType):
    """
    An ARN that a regular expression matches in full, whose region, its fourth field, botocore puts in the ``aws``
    partition.

    botocore calls a service at an endpoint of the partition that it puts the region in: for ``cn-north-1`` it would
    call the China partition's, whatever the ARN's own partition field says. So the region is looked up as botocore
    looks it up, with its own data of the partitions' regions, and a region of another partition, or of none, is
    refused as a bad value.

    The lookup reads that data and nothing else: no botocore session is made, so no AWS profile or configuration is
    read, and one that botocore can't use fails later, where the command calls AWS. If botocore can't read its data,
    which only a broken installation of botocore does, the command fails with one line and exit 1, not as a bad
    value. The lookup makes no log record: botocore logs at DEBUG as it loads its data.

    :param name: The type's name, for ``--help``.
    :type name: str
    :param pattern: The regular expression. Its fourth field, between the third and fourth colon, is the region.
    :type pattern: str
    :param description: What a value is, for the error: "<value> isn't <description>."
    :type description: str
    """

    #: The partition that the ARN's region must be in.
    PARTITION = "aws"

    def convert(self, value: Any, param: Optional[click.Parameter], ctx: Optional[click.Context]) -> str:
        """
        :param value: The value.
        :param param: The parameter.
        :param ctx: The context.
        :return: The value, as given.
        """
        arn = super().convert(value, param, ctx)
        region = arn.split(":")[3]
        with NoLogging():
            try:
                partition = self._partition(region)
            except UnknownRegionError:
                partition = None
            except BotoCoreError as err:
                raise click.ClickException(
                    f"botocore couldn't look up the partition of the region {region}: {type(err).__name__}."
                ) from None
        if partition != self.PARTITION:
            where = f"the partition {partition}" if partition else "no partition"
            self.fail(
                f"{value!r} isn't an ARN of the {self.PARTITION} partition: botocore puts its region, {region}, in"
                f" {where}.",
                param,
                ctx,
            )
        return arn

    @staticmethod
    def _partition(region: str) -> str:
        """
        :param region: A region's name.
        :type region: str
        :return: The partition that botocore puts the region in, by its data of the partitions' regions alone.
        :rtype: str
        :raises UnknownRegionError: If botocore puts the region in no partition.
        :raises BotoCoreError: If botocore can't read its data.
        """
        return EndpointResolver(create_loader().load_data("endpoints")).get_partition_for_region(region)


class FiniteSeconds(click.FloatRange):
    """
    A number of seconds, zero or more and finite: :class:`click.FloatRange` lets ``nan`` and ``inf`` through.
    """

    name = "seconds"

    def convert(self, value: Any, param: Optional[click.Parameter], ctx: Optional[click.Context]) -> float:
        """
        Convert the value to a float, and fail on ``nan``, ``inf`` and negative numbers.

        :param value: The value.
        :type value: Any
        :param param: The parameter.
        :type param: click.Parameter
        :param ctx: The context.
        :type ctx: click.Context
        :return: The number of seconds.
        :rtype: float
        """
        seconds = super().convert(value, param, ctx)
        if not math.isfinite(seconds):
            self.fail(f"{value!r} is not a finite number of seconds.", param, ctx)
        return seconds


#: An AWS region's name.
AWS_REGION = PatternType("region", r"[a-z]{2}(?:-[a-z]+)+-[0-9]{1,2}", "an AWS region's name, such as us-west-1")
#: A commit's full SHA, as ``GITHUB_SHA`` has it.
COMMIT_SHA = PatternType("sha", r"[0-9a-f]{40}", "a commit's full SHA, 40 lowercase hex digits")
#: A drift branch. Only such a branch is ever moved by force.
DRIFT_BRANCH = PatternType("branch", r"config-drift/[A-Za-z0-9._-]+", "a drift branch, config-drift/<environment>")
#: An environment's name, as the drift workflows have it.
ENVIRONMENT_NAME = PatternType(
    "environment", r"[A-Za-z0-9._-]+", "an environment's name: letters, digits, '.', '_' and '-'"
)
#: The ARN of a KMS key's alias. Its fourth field is the key's region.
KMS_ALIAS_ARN = PatternType(
    "arn",
    r"arn:aws:kms:[a-z0-9-]+:[0-9]{12}:alias/[A-Za-z0-9/_-]+",
    "a KMS alias ARN, arn:aws:kms:<region>:<account>:alias/<name>",
)
#: The ARN of a KMS key, or of a key's alias, in the ``aws`` partition. Its fourth field is the key's region, of the
#: form that partition's regions have, ``us-west-1``, and one that botocore puts in that partition. A key's ID is as
#: AWS writes it: a UUID in lowercase, or ``mrk-`` and 32 hex digits for a multi-Region key. An alias's name,
#: ``alias/`` included, is 256 characters at most, as KMS allows.
KMS_KEY_ARN = AWSPartitionARN(
    "arn",
    r"arn:aws:kms:[a-z]{2}-[a-z]+-[0-9]{1,2}:[0-9]{12}:"
    r"(?:key/(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|mrk-[0-9a-f]{32})|alias/[A-Za-z0-9/_-]{1,250})",
    "a KMS key ARN, arn:aws:kms:<region>:<account>:key/<key ID>, or a KMS alias ARN, "
    "arn:aws:kms:<region>:<account>:alias/<name>, with a region such as us-west-1 and an alias name of 256 "
    "characters at most",
)
#: A GitHub organization's name, as GitHub allows one: 39 letters, digits and hyphens at most, with no hyphen first
#: or last.
ORGANIZATION = PatternType(
    "organization",
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?",
    "an organization's name: 39 letters, digits and '-' at most, and neither the first nor the last is '-'",
)
#: A bucket's name, by S3's rules for the characters and the length.
S3_BUCKET = PatternType(
    "bucket",
    r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]",
    "a bucket's name: 3 to 63 lowercase letters, digits, '.' and '-', with a letter or a digit first and last",
)
#: A repository, ``owner/name``, as ``GITHUB_REPOSITORY`` has it.
REPOSITORY = PatternType("owner/name", r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+", "a repository, owner/name")
