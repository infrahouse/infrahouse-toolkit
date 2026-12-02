"""
:class:`EBSVolume`, the class ``ih-aws resources delete`` deletes EBS volumes with.

A data volume is force-detached before it is deleted.  A root volume can't be detached at all: it is released
only when its instance terminates, and with ``DeleteOnTermination`` EC2 then deletes it too.
"""

import math
from logging import getLogger
from time import monotonic
from typing import Dict, Optional

import boto3
from botocore.exceptions import ClientError

from infrahouse_toolkit.aws.exceptions import IHRootVolumeInUse

LOG = getLogger(__name__)

# Seconds between checks in EBSVolume.delete()'s waits: the EC2 waiters' own delay.
EBS_WAIT_DELAY = 15

# Default bound, in seconds, on all of EBSVolume.delete()'s waits together: the EC2 waiters' own (40 checks).
EBS_WAIT_TIMEOUT = 600


class EBSVolume:
    """
    Minimal wrapper for EBS volumes.

    :param volume_id: The volume.
    :param region: The volume's region.
    :param session: Session to create the EC2 client from.
    :param wait_timeout: Seconds :meth:`delete` may wait, in all: for the instance whose root volume it is to
        terminate, then for the volume to be available or deleted.  A wait that runs out raises ``WaiterError``.
    """

    def __init__(
        self,
        volume_id: str,
        region: str = None,
        session: boto3.Session = None,
        wait_timeout: float = EBS_WAIT_TIMEOUT,
    ):
        self._volume_id = volume_id
        self._region = region
        self._session = session
        self._wait_timeout = wait_timeout
        self._client_instance = None

    @property
    def exists(self) -> bool:
        """Return ``True`` if the volume still exists and is not deleted."""
        info = self._describe()
        if info is None:
            return False
        return info.get("State") != "deleted"

    def delete(self) -> None:
        """
        Delete the volume, releasing it from its instances first.

        A data volume is force-detached.  A root volume can't be detached: if its instance is shutting down,
        wait for it to terminate; otherwise raise :class:`IHRootVolumeInUse`.  A volume with
        ``DeleteOnTermination`` whose instance terminated, and a volume already ``deleting``, are deleted by EC2:
        wait until the volume is gone, and don't delete it.  Any other attached volume is deleted once it is
        ``available``.

        :raise IHRootVolumeInUse: The volume is the root volume of an instance that isn't terminating.
        :raise botocore.exceptions.WaiterError: A wait ran out, or the volume went into a state it can't leave.
        """
        info = self._describe()
        if info is None or info.get("State") == "deleted":
            return
        deadline = monotonic() + self._wait_timeout
        deleted_by_ec2 = info.get("State") == "deleting"
        if info.get("State") == "in-use":
            for attachment in info.get("Attachments", []):
                deleted_by_ec2 = self._release(attachment, deadline) or deleted_by_ec2
        if deleted_by_ec2:
            LOG.info("EC2 deletes %s with its instance: waiting until it is gone.", self._volume_id)
            self._wait("volume_deleted", deadline, VolumeIds=[self._volume_id])
            return
        if info.get("State") == "in-use":
            self._wait("volume_available", deadline, VolumeIds=[self._volume_id])
        self._client.delete_volume(VolumeId=self._volume_id)

    @property
    def _client(self):
        """Lazy-initialise the EC2 client."""
        if self._client_instance is None:
            self._client_instance = (self._session or boto3).client("ec2", region_name=self._region)
        return self._client_instance

    def _describe(self) -> Optional[Dict]:
        """Return the volume description dict or ``None`` if not found."""
        try:
            resp = self._client.describe_volumes(VolumeIds=[self._volume_id])
            volumes = resp.get("Volumes", [])
            return volumes[0] if volumes else None
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "InvalidVolume.NotFound":
                return None
            raise

    def _describe_instance(self, instance_id: str) -> Optional[Dict]:
        """Return the instance description dict or ``None`` if EC2 no longer knows the instance."""
        try:
            resp = self._client.describe_instances(InstanceIds=[instance_id])
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "InvalidInstanceID.NotFound":
                return None
            raise
        for reservation in resp.get("Reservations", []):
            for instance in reservation.get("Instances", []):
                return instance
        return None

    def _release(self, attachment: Dict, deadline: float) -> bool:
        """
        Release the volume from one instance: force-detach a data volume; for a root volume, wait for its
        shutting-down instance to terminate.

        :param attachment: The attachment, from ``describe_volumes``.
        :param deadline: :func:`time.monotonic` time by which the waits must end.
        :return: Whether EC2 deletes the volume with the instance (``DeleteOnTermination``).
        :raise IHRootVolumeInUse: The volume is the root volume of an instance that isn't terminating.
        """
        instance_id = attachment["InstanceId"]
        delete_on_termination = bool(attachment.get("DeleteOnTermination"))
        instance = self._describe_instance(instance_id)
        state = instance["State"]["Name"] if instance else "terminated"
        if state == "terminated":
            # The attachment is going or gone; with DeleteOnTermination, so is the volume.
            return delete_on_termination
        if attachment.get("Device") != instance.get("RootDeviceName"):
            self._client.detach_volume(VolumeId=self._volume_id, InstanceId=instance_id, Force=True)
            return False
        if state != "shutting-down":
            raise IHRootVolumeInUse(self._volume_id, instance_id, state)
        LOG.info("%s is the root volume of %s: waiting for the instance to terminate.", self._volume_id, instance_id)
        self._wait("instance_terminated", deadline, InstanceIds=[instance_id])
        return delete_on_termination

    def _wait(self, waiter_name: str, deadline: float, **kwargs) -> None:
        """
        Wait with the EC2 waiter *waiter_name* until *deadline*, checking at least once.

        :raise botocore.exceptions.WaiterError: The wait ran out or ended in a failure state.
        """
        attempts = max(1, math.ceil((deadline - monotonic()) / EBS_WAIT_DELAY))
        self._client.get_waiter(waiter_name).wait(
            WaiterConfig={"Delay": EBS_WAIT_DELAY, "MaxAttempts": attempts}, **kwargs
        )
