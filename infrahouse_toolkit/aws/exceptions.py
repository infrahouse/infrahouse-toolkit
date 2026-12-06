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


class IHECSTaskDefinitionDeletionRefused(IHAWSException, IHCoreAWSException):
    """
    ECS refused to delete a task definition revision.

    ``DeleteTaskDefinitions`` is a batch call: when it can't delete a revision, it doesn't fail, it succeeds and
    lists the revision under ``failures`` with a reason and a detail.  ECS doesn't model the reasons (botocore's
    ``Failure`` shape has a free-form ``reason``), so this is raised when the revision is listed there and isn't
    ``DELETE_IN_PROGRESS`` afterwards.  It isn't a ``ClientError``: ECS gave no error code, and returned the failure
    in a successful response, so there is no AWS exception to chain to.

    It is also infrahouse-core's ``IHAWSException``, the error ``ResourceDeleter`` fails one resource on.

    :param task_definition_arn: The revision.
    :param reason: The failure's ``reason``.
    :param detail: The failure's ``detail``, ``None`` without one.
    """

    def __init__(self, task_definition_arn: str, reason: Optional[str], detail: Optional[str] = None):
        self.task_definition_arn = task_definition_arn
        self.reason = reason
        self.detail = detail
        message = f"ECS refused to delete task definition {task_definition_arn}: {reason or 'no reason given'}"
        if detail:
            message = f"{message} ({detail})"
        super().__init__(f"{message}.")


class IHSessionManagerPluginError(IHAWSException):
    """
    AWS's ``session-manager-plugin``, which carries a Session Manager session on this side, can't be run.

    :param message: What failed, and how to fix it.
    """


class IHSessionManagerPluginNotFound(IHSessionManagerPluginError):
    """
    ``session-manager-plugin`` isn't on ``PATH``.

    AWS distributes the plugin apart from the AWS CLI and from Ubuntu's archive, so it is a prerequisite, not a
    dependency of the toolkit's packages.

    :param executable: The plugin's executable, ``session-manager-plugin``.
    :param install_url: AWS's install instructions.
    """

    def __init__(self, executable: str, install_url: str):
        self.executable = executable
        self.install_url = install_url
        super().__init__(
            f"{executable} is not installed: it isn't on PATH. Session Manager sessions need AWS's Session Manager"
            f" plugin. Install it: {install_url}"
        )


class IHRemoteCommandError(IHAWSException):
    """
    A command run on an instance with SSM Run Command has no exit code to report.

    :param message: What happened.
    :param instance_id: The instance the command was sent to.
    """

    def __init__(self, message: str, instance_id: str):
        self.instance_id = instance_id
        super().__init__(message)


class IHRemoteCommandTimeout(IHRemoteCommandError):
    """
    No result came from the instance in time: the command wasn't delivered within ``send_timeout`` seconds, or
    didn't finish within ``timeout`` seconds after that.

    Giving up the wait doesn't stop the command. If the instance received it, it keeps running until it finishes or
    reaches the ``executionTimeout`` of ``AWS-RunShellScript``.

    The message ends with ``reason``, infrahouse-core's own message. Since core 1.11 it says which wait ran out, and
    names the command once SSM accepted it, so that the user can check on it or cancel it.

    :param instance_id: The instance.
    :param timeout: Seconds the command was given to finish.
    :param send_timeout: Seconds the command was given to be delivered.
    :param execution_timeout: ``AWS-RunShellScript``'s ``executionTimeout``, in seconds.
    :param reason: The message of core's ``TimeoutError``; empty for none.
    """

    def __init__(  # pylint: disable=too-many-arguments
        self, instance_id: str, timeout: int, send_timeout: int, execution_timeout: int, reason: str = ""
    ):
        self.timeout = timeout
        self.send_timeout = send_timeout
        self.execution_timeout = execution_timeout
        self.reason = reason
        message = (
            f"Timed out waiting for the command on {instance_id}: it didn't finish within {timeout} seconds, or"
            f" wasn't delivered within {send_timeout} seconds. That doesn't stop it: if {instance_id} received the"
            f" command, it keeps running until it finishes or reaches AWS-RunShellScript's executionTimeout of"
            f" {execution_timeout} seconds."
        )
        super().__init__(f"{message} {reason}" if reason else message, instance_id)


class IHRemoteCommandNoResult(IHRemoteCommandError):
    """
    The command couldn't be sent, or its result couldn't be read: the instance is terminated or shutting down
    (infrahouse-core's ``RuntimeError``), AWS refused a request (``ClientError``), or AWS couldn't be reached or the
    credentials couldn't be refreshed (another ``BotoCoreError``). If the failure came after SSM accepted the
    command, the command may still be running.

    :param instance_id: The instance.
    :param error: The error, which this one is chained to.
    """

    def __init__(self, instance_id: str, error: Exception):
        self.error = error
        super().__init__(f"No result from {instance_id}: {error}", instance_id)


class IHRemoteCommandNoExitCode(IHRemoteCommandError):
    """
    The command's invocation ended without an exit code: SSM's ``ResponseCode`` is negative (-1).

    SSM reports -1 for a command that timed out or was cancelled on the instance, or that never started there.

    :param instance_id: The instance.
    :param response_code: The ``ResponseCode`` SSM returned.
    """

    def __init__(self, instance_id: str, response_code: int):
        self.response_code = response_code
        super().__init__(
            f"The command on {instance_id} ended without an exit code: SSM returned ResponseCode {response_code},"
            " as it does for a command that timed out or was cancelled on the instance, or that never started there.",
            instance_id,
        )
