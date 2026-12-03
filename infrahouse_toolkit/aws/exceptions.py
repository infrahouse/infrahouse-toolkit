"""Top level exceptions.

The exception hierarchy repeats the structure of the infrahouse_toolkit package.
Each module in the package has its own exceptions.py module.
The module exceptions are inherited from the upper module exceptions.

"""

from typing import Callable, Optional, Tuple

from botocore.exceptions import ClientError
from infrahouse_core.aws.exceptions import IHAWSException as IHCoreAWSException

from infrahouse_toolkit.exceptions import IHException


class IHAWSException(IHException):
    """AWS related InfraHouse exception"""


class IHRootVolumeInUse(IHAWSException, IHCoreAWSException):
    """
    An EBS volume is the root volume of an instance that isn't terminated, so it can't be detached.

    While the instance is ``shutting-down``, the volume is released (or deleted, with ``DeleteOnTermination``)
    once it terminates: try again later.  In any other state, the instance has to be terminated first.

    It is also infrahouse-core's ``IHAWSException``, the error ``ResourceDeleter`` fails one resource on.

    :param volume_id: The volume.
    :param instance_id: The instance whose root volume it is.
    :param instance_state: The instance's state, e.g. ``running``.
    """

    def __init__(self, volume_id: str, instance_id: str, instance_state: str):
        self.volume_id = volume_id
        self.instance_id = instance_id
        self.instance_state = instance_state
        if instance_state == "shutting-down":
            action = "wait for it to terminate"
        else:
            action = "terminate the instance first"
        super().__init__(
            f"Volume {volume_id} is the root volume of instance {instance_id}, which is {instance_state}: {action}."
        )


class IHSecretOwnerRoleError(IHAWSException, IHCoreAWSException):
    """
    A secret's resource policy denies deleting it, and its owner role can't be assumed to retry: the secret has no
    ``owner`` tag, the tag isn't an IAM role in the secret's account, or AssumeRole failed.

    It is also infrahouse-core's ``IHAWSException``, the error ``ResourceDeleter`` fails one resource on.

    :param message: What happened, naming the role and who else can delete the secret.
    :param secret_arn: The secret.
    :param owner: The secret's ``owner`` tag, ``None`` without one.
    """

    def __init__(self, message: str, secret_arn: str, owner: Optional[str]):
        self.secret_arn = secret_arn
        self.owner = owner
        super().__init__(message)


class IHSecretOwnerRoleDenied(IHAWSException, IHCoreAWSException, ClientError):
    """
    A secret's resource policy denies deleting it, and its owner role, assumed to retry, is denied the delete too.

    Raised instead of the ``AccessDeniedException`` the owner role's ``DeleteSecret`` returned, and chained to it.
    It still is that ``ClientError``: ``response["Error"]["Code"]`` is ``AccessDeniedException`` and
    ``operation_name`` the original one.  ``response["Error"]["Message"]`` names the role and who else can delete
    the secret.  It is also infrahouse-core's ``IHAWSException``, the error ``ResourceDeleter`` fails one resource on.

    :param error: The ``AccessDeniedException`` of the owner role's delete.
    :param secret_arn: The secret.
    :param owner: The owner role.
    """

    def __init__(self, error: ClientError, secret_arn: str, owner: str):
        reason = error.response.get("Error", {}).get("Message") or str(error)
        message = (
            f"The owner role {owner} of secret {secret_arn} is denied deleting it too: {reason}.  Deleting the "
            "secret needs a principal in the secret's admins list."
        )
        response = dict(error.response)
        response["Error"] = {**error.response.get("Error", {}), "Message": message}
        super().__init__(response, error.operation_name)
        self.message = message
        self.original_error = error
        self.secret_arn = secret_arn
        self.owner = owner

    def __reduce__(self) -> Tuple[Callable[..., "IHSecretOwnerRoleDenied"], tuple]:
        """Pickle as this class, not as the plain ``ClientError`` that ``ClientError.__reduce__`` gives."""
        return self.__class__, (self.original_error, self.secret_arn, self.owner)


class IHDeletionProtected(IHAWSException, IHCoreAWSException):
    """
    A resource has deletion protection on, or belongs to something that has, so it isn't deleted.
    ``ih-aws resources delete`` never turns the protection off: that is the owner's decision.

    It is also infrahouse-core's ``IHAWSException``, the error ``ResourceDeleter`` fails one resource on.

    :param kind: What the resource is, for people, e.g. ``RDS DB instance``.
    :param resource_id: The resource's identifier.
    :param protected_by: What has the protection on, when it isn't the resource itself, e.g. ``RDS DB cluster
        my-aurora`` for an Aurora instance: Aurora sets deletion protection on the cluster, and AWS deletes the
        instances of a protected cluster.
    """

    def __init__(self, kind: str, resource_id: str, protected_by: Optional[str] = None):
        self.kind = kind
        self.resource_id = resource_id
        self.protected_by = protected_by
        if protected_by:
            what = f"{kind} {resource_id} is in {protected_by}, which has deletion protection on: turn it off"
        else:
            what = f"{kind} {resource_id} has deletion protection on: turn it off"
        super().__init__(f"{what} to delete it.  ih-aws resources delete doesn't change it.")
