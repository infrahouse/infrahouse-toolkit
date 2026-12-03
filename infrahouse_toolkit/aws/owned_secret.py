"""
:class:`OwnedSecret`, the class ``ih-aws resources delete`` deletes Secrets Manager secrets with.

The ``infrahouse/secret/aws`` Terraform module protects a secret with a resource policy whose last statement denies
every action to every principal except the role that created the secret, the access-analyzer roles and the secret's
``admins``, ``writers`` and ``readers``.  An account administrator can't delete such a secret, nor remove the policy.
The module records the creating role in the secret's ``owner`` tag: when the resource policy denies the delete,
:class:`OwnedSecret` retries it once as that role.

The ``owner`` tag is data on the resource, so it is trusted only as far as the secret's own account: only an IAM
role ARN in the partition and account of the secret is assumed.
"""

import re
from logging import getLogger
from typing import Optional

import boto3
from botocore.exceptions import ClientError
from infrahouse_core.aws import get_session
from infrahouse_core.aws.secretsmanager import Secret

from infrahouse_toolkit.aws.client_config import AWSClientConfig
from infrahouse_toolkit.aws.exceptions import (
    IHSecretOwnerRoleDenied,
    IHSecretOwnerRoleError,
)

LOG = getLogger(__name__)

# The tag in which the infrahouse/secret/aws module records the role that created the secret.
OWNER_TAG = "owner"

# RoleSessionName of the owner role's session, as CloudTrail shows it.
OWNER_SESSION_NAME = "ih-aws-resources-delete"

# How AccessDeniedException's message tells a deny from a resource-based policy (the secret's own policy) from
# one in an identity-based policy, or from no policy allowing the action.
_RESOURCE_POLICY_DENY = re.compile(r"explicit\s+deny\s+in\s+a\s+resource-based\s+policy", re.IGNORECASE)

# An IAM role ARN: arn:<partition>:iam::<account>:role/<optional path/><name>.
_ROLE_ARN = re.compile(r"arn:(?P<partition>[a-z][a-z-]*):iam::(?P<account>\d{12}):role/[\w+=,.@/-]+")


class OwnedSecret(Secret):
    """
    A :class:`~infrahouse_core.aws.secretsmanager.Secret` that ``delete()`` deletes, by default, without a recovery
    window, and as its owner role when its resource policy denies the caller.

    :param secret_arn: The secret's full ARN.  A forced delete by full ARN deletes a secret already scheduled for
        deletion, too.
    :param region: The secret's region.
    :param role_arn: IAM role to create the default session with, when *session* is ``None``.
    :param session: Session to work with, e.g. the ``--aws-profile`` session.  The owner role is assumed with it.
    :param owner: The secret's ``owner`` tag: the role to retry as when the resource policy denies the delete.
    :param force: Delete without a recovery window (``ForceDeleteWithoutRecovery``).  Without it, the secret is
        scheduled for deletion with the default recovery window of 30 days.
    """

    def __init__(  # pylint: disable=too-many-arguments
        self,
        secret_arn: str,
        region: Optional[str] = None,
        role_arn: Optional[str] = None,
        session: Optional[boto3.Session] = None,
        owner: Optional[str] = None,
        force: bool = True,
    ):
        super().__init__(secret_arn, region=region, role_arn=role_arn, session=session)
        self._owner = owner
        self._force = force

    @property
    def deletion_scheduled(self) -> bool:
        """
        Whether the secret is scheduled for deletion: ``DescribeSecret`` gives a ``DeletedDate`` then.

        :raise ClientError: If the secret can't be described.
        """
        return "DeletedDate" in self._client().describe_secret(SecretId=self.name)

    @property
    def force(self) -> bool:
        """
        Whether ``delete()`` deletes without a recovery window by default.  Without it, a secret already scheduled
        for deletion has nothing left to do: its deletion is in progress.
        """
        return self._force

    def delete(self, force: Optional[bool] = None, recovery_window_days: Optional[int] = None) -> None:
        """
        Delete the secret; when its resource policy denies that, retry once as its owner role.

        A forced delete deletes a secret already scheduled for deletion, too.  Without force, a secret already
        scheduled for deletion is left as it is: Secrets Manager refuses to schedule it again.

        :param force: Delete without a recovery window.  ``None``: as the constructor's *force* says.
        :param recovery_window_days: Days before the deletion (7-30), without force.
        :raise IHSecretOwnerRoleError: The resource policy denies the delete, and the owner role can't be assumed:
            the secret has no ``owner`` tag, the tag isn't an IAM role in the secret's account, or AssumeRole fails.
        :raise IHSecretOwnerRoleDenied: The resource policy denies the delete, and the owner role is denied it too.
            It is the owner role's ``AccessDeniedException``.
        :raise IHSecretNotFound: The secret doesn't exist.
        :raise ClientError: For other errors, and for the owner role's.
        """
        force = self._force if force is None else force
        try:
            self._delete_once(self, force, recovery_window_days)
        except ClientError as err:
            if not self._denied_by_resource_policy(err):
                raise
            owner_session = self._owner_session(err)
            LOG.info("Deleting secret %s as its owner role %s", self.name, self._owner)
            # Once only: the owner role's own errors are raised as they are, its access denied as
            # IHSecretOwnerRoleDenied.
            try:
                self._delete_once(
                    OwnedSecret(self.name, region=self._region, session=owner_session), force, recovery_window_days
                )
            except ClientError as owner_err:
                if owner_err.response.get("Error", {}).get("Code") == "AccessDeniedException":
                    raise IHSecretOwnerRoleDenied(owner_err, secret_arn=self.name, owner=self._owner) from owner_err
                raise

    def _assume_owner(self) -> boto3.Session:
        """
        Assume the owner role with this secret's session, the ``--aws-profile`` one.

        :return: A session as the owner role, with :class:`~infrahouse_toolkit.aws.client_config.AWSClientConfig`'s
            retry configuration.
        :raise IHSecretOwnerRoleError: If AssumeRole fails.
        """
        base_session = self._session or get_session(role_arn=self._role_arn, region=self._region)
        try:
            response = base_session.client("sts", region_name=self._region).assume_role(
                RoleArn=self._owner, RoleSessionName=OWNER_SESSION_NAME
            )
        except ClientError as err:
            message = err.response.get("Error", {}).get("Message") or str(err)
            raise IHSecretOwnerRoleError(
                f"Can't assume the owner role {self._owner} of secret {self.name}: {message}.  Deleting the secret "
                "needs that role or a principal in the secret's admins list.",
                secret_arn=self.name,
                owner=self._owner,
            ) from err
        credentials = response["Credentials"]
        # A new session doesn't inherit the client configuration of the session the role was assumed with.
        return AWSClientConfig.apply(
            boto3.Session(
                aws_access_key_id=credentials["AccessKeyId"],
                aws_secret_access_key=credentials["SecretAccessKey"],
                aws_session_token=credentials["SessionToken"],
                region_name=self._region,
            )
        )

    @staticmethod
    def _delete_once(secret: "OwnedSecret", force: bool, recovery_window_days: Optional[int]) -> None:
        """Delete *secret* with its own session, once; without force, leave a scheduled deletion as it is."""
        if not force and secret.deletion_scheduled:
            LOG.info("Secret %s is already scheduled for deletion.", secret.name)
            return
        Secret.delete(secret, force=force, recovery_window_days=recovery_window_days)

    @staticmethod
    def _denied_by_resource_policy(err: ClientError) -> bool:
        """Whether *err* is an ``AccessDeniedException`` that a resource-based policy's explicit deny caused."""
        error = err.response.get("Error", {})
        return error.get("Code") == "AccessDeniedException" and bool(
            _RESOURCE_POLICY_DENY.search(error.get("Message") or "")
        )

    def _owner_session(self, denied: ClientError) -> boto3.Session:
        """
        A session as the owner role, after the resource policy denied *denied*.

        :raise IHSecretOwnerRoleError: The secret has no owner tag, the tag isn't an IAM role ARN in the secret's
            partition and account, or the role can't be assumed.
        """
        if not self._owner:
            message = denied.response.get("Error", {}).get("Message") or str(denied)
            raise IHSecretOwnerRoleError(
                f"The resource policy of secret {self.name} denies deleting it ({message}), and the secret has no "
                f"{OWNER_TAG} tag to retry as: deleting it needs a principal in the secret's admins list.",
                secret_arn=self.name,
                owner=None,
            ) from denied
        partition, account = self._partition_and_account()
        match = _ROLE_ARN.fullmatch(self._owner)
        if match is None or (match["partition"], match["account"]) != (partition, account):
            raise IHSecretOwnerRoleError(
                f"Not assuming the owner role {self._owner!r} of secret {self.name}: the {OWNER_TAG} tag must be an "
                f"IAM role in the secret's account {account}.  Deleting the secret needs its owner role or a "
                "principal in the secret's admins list.",
                secret_arn=self.name,
                owner=self._owner,
            ) from denied
        return self._assume_owner()

    def _partition_and_account(self) -> tuple:
        """The partition and account of the secret's ARN; ``(None, None)`` if the name isn't an ARN."""
        parts = self.name.split(":")
        if len(parts) < 7 or parts[0] != "arn" or parts[2] != "secretsmanager":
            return None, None
        return parts[1], parts[4]
