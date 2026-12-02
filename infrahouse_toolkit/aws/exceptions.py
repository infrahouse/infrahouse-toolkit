"""Top level exceptions.

The exception hierarchy repeats the structure of the infrahouse_toolkit package.
Each module in the package has its own exceptions.py module.
The module exceptions are inherited from the upper module exceptions.

"""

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
