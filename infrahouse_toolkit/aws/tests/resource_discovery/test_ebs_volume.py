"""Tests for :class:`infrahouse_toolkit.aws.ebs_volume.EBSVolume`."""

from collections import defaultdict
from typing import Dict, List, Optional
from unittest import mock
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError, WaiterError
from infrahouse_core.aws.exceptions import IHAWSException

from infrahouse_toolkit.aws.ebs_volume import (
    EBS_WAIT_DELAY,
    EBS_WAIT_TIMEOUT,
    EBSVolume,
)
from infrahouse_toolkit.aws.exceptions import IHRootVolumeInUse

VOLUME_ID = "vol-0abcdef1234567890"
INSTANCE_ID = "i-0123456789abcdef0"
ROOT_DEVICE = "/dev/xvda"
DATA_DEVICE = "/dev/xvdf"


@pytest.fixture()
def mock_ec2_client() -> MagicMock:
    """Return a mock EC2 client."""
    return MagicMock()


@pytest.fixture()
def waiters(mock_ec2_client: MagicMock) -> Dict[str, MagicMock]:
    """The client's waiters, by name."""
    by_name: Dict[str, MagicMock] = defaultdict(MagicMock)
    mock_ec2_client.get_waiter.side_effect = lambda name: by_name[name]
    return by_name


@pytest.fixture()
def vol(mock_ec2_client: MagicMock) -> EBSVolume:
    """Return an EBSVolume with a mocked EC2 client."""
    v = EBSVolume(VOLUME_ID, region="us-east-1")
    v._client_instance = mock_ec2_client
    return v


def _volume(state: str, attachments: Optional[List[Dict]] = None) -> Dict:
    """A describe_volumes response for the volume."""
    return {"Volumes": [{"VolumeId": VOLUME_ID, "State": state, "Attachments": attachments or []}]}


def _attachment(device: str, delete_on_termination: bool = False) -> Dict:
    """The volume's attachment to the instance."""
    return {
        "InstanceId": INSTANCE_ID,
        "VolumeId": VOLUME_ID,
        "Device": device,
        "State": "attached",
        "DeleteOnTermination": delete_on_termination,
    }


def _instance(state: str) -> Dict:
    """A describe_instances response for the instance, whose root device is ROOT_DEVICE."""
    return {
        "Reservations": [
            {
                "Instances": [
                    {"InstanceId": INSTANCE_ID, "State": {"Name": state}, "RootDeviceName": ROOT_DEVICE},
                ]
            }
        ]
    }


def _config(attempts: int = EBS_WAIT_TIMEOUT // EBS_WAIT_DELAY) -> Dict:
    """The WaiterConfig of a wait with *attempts* checks."""
    return {"Delay": EBS_WAIT_DELAY, "MaxAttempts": attempts}


def test_exists_available(vol: EBSVolume, mock_ec2_client: MagicMock) -> None:
    """Available volume should return True."""
    mock_ec2_client.describe_volumes.return_value = {
        "Volumes": [{"VolumeId": "vol-0abcdef1234567890", "State": "available"}]
    }
    assert vol.exists is True


def test_exists_in_use(vol: EBSVolume, mock_ec2_client: MagicMock) -> None:
    """In-use volume should return True."""
    mock_ec2_client.describe_volumes.return_value = {
        "Volumes": [{"VolumeId": "vol-0abcdef1234567890", "State": "in-use"}]
    }
    assert vol.exists is True


def test_exists_not_found(vol: EBSVolume, mock_ec2_client: MagicMock) -> None:
    """Volume not found should return False."""
    mock_ec2_client.describe_volumes.side_effect = ClientError(
        {"Error": {"Code": "InvalidVolume.NotFound", "Message": "not found"}},
        "DescribeVolumes",
    )
    assert vol.exists is False


def test_exists_raises_on_unexpected_error(vol: EBSVolume, mock_ec2_client: MagicMock) -> None:
    """Unexpected ClientError should propagate."""
    mock_ec2_client.describe_volumes.side_effect = ClientError(
        {"Error": {"Code": "UnauthorizedAccess", "Message": "denied"}},
        "DescribeVolumes",
    )
    with pytest.raises(ClientError):
        _ = vol.exists


def test_delete_available_volume(vol: EBSVolume, mock_ec2_client: MagicMock) -> None:
    """Available volume should be deleted directly."""
    mock_ec2_client.describe_volumes.return_value = _volume("available")
    vol.delete()
    mock_ec2_client.detach_volume.assert_not_called()
    mock_ec2_client.describe_instances.assert_not_called()
    mock_ec2_client.delete_volume.assert_called_once_with(VolumeId=VOLUME_ID)


@pytest.mark.parametrize("instance_state", ["running", "stopped", "shutting-down"])
@pytest.mark.parametrize("delete_on_termination", [False, True])
def test_delete_data_volume(
    vol: EBSVolume,
    mock_ec2_client: MagicMock,
    waiters: Dict[str, MagicMock],
    instance_state: str,
    delete_on_termination: bool,
) -> None:
    """A data volume is force-detached, waited for until available, then deleted."""
    mock_ec2_client.describe_volumes.return_value = _volume("in-use", [_attachment(DATA_DEVICE, delete_on_termination)])
    mock_ec2_client.describe_instances.return_value = _instance(instance_state)

    vol.delete()

    mock_ec2_client.describe_instances.assert_called_once_with(InstanceIds=[INSTANCE_ID])
    mock_ec2_client.detach_volume.assert_called_once_with(VolumeId=VOLUME_ID, InstanceId=INSTANCE_ID, Force=True)
    waiters["volume_available"].wait.assert_called_once_with(VolumeIds=[VOLUME_ID], WaiterConfig=_config())
    assert "instance_terminated" not in waiters
    mock_ec2_client.delete_volume.assert_called_once_with(VolumeId=VOLUME_ID)


@pytest.mark.parametrize("instance_state", ["pending", "running", "stopping", "stopped"])
def test_delete_root_volume_of_live_instance(
    vol: EBSVolume, mock_ec2_client: MagicMock, waiters: Dict[str, MagicMock], instance_state: str
) -> None:
    """A root volume of an instance that isn't terminating can't be detached: the error names the instance."""
    mock_ec2_client.describe_volumes.return_value = _volume("in-use", [_attachment(ROOT_DEVICE, True)])
    mock_ec2_client.describe_instances.return_value = _instance(instance_state)

    with pytest.raises(IHRootVolumeInUse) as exc_info:
        vol.delete()

    assert exc_info.value.instance_id == INSTANCE_ID
    assert exc_info.value.instance_state == instance_state
    assert INSTANCE_ID in str(exc_info.value)
    assert VOLUME_ID in str(exc_info.value)
    assert instance_state in str(exc_info.value)
    # ResourceDeleter fails one resource on infrahouse-core's IHAWSException.
    assert isinstance(exc_info.value, IHAWSException)
    mock_ec2_client.detach_volume.assert_not_called()
    mock_ec2_client.delete_volume.assert_not_called()
    assert not waiters


def test_delete_root_volume_of_terminating_instance_deleted_with_it(
    vol: EBSVolume, mock_ec2_client: MagicMock, waiters: Dict[str, MagicMock]
) -> None:
    """
    A root volume with DeleteOnTermination of a shutting-down instance: wait for the instance to terminate, then
    for EC2 to delete the volume.  It is never detached nor deleted by us.
    """
    mock_ec2_client.describe_volumes.return_value = _volume("in-use", [_attachment(ROOT_DEVICE, True)])
    mock_ec2_client.describe_instances.return_value = _instance("shutting-down")

    vol.delete()

    waiters["instance_terminated"].wait.assert_called_once_with(InstanceIds=[INSTANCE_ID], WaiterConfig=_config())
    waiters["volume_deleted"].wait.assert_called_once_with(VolumeIds=[VOLUME_ID], WaiterConfig=_config())
    assert "volume_available" not in waiters
    mock_ec2_client.detach_volume.assert_not_called()
    mock_ec2_client.delete_volume.assert_not_called()


def test_delete_root_volume_of_terminating_instance_kept_after_it(
    vol: EBSVolume, mock_ec2_client: MagicMock, waiters: Dict[str, MagicMock]
) -> None:
    """
    A root volume without DeleteOnTermination of a shutting-down instance: wait for the instance to terminate,
    then for the volume to be available, then delete it.  It is never detached.
    """
    mock_ec2_client.describe_volumes.return_value = _volume("in-use", [_attachment(ROOT_DEVICE, False)])
    mock_ec2_client.describe_instances.return_value = _instance("shutting-down")

    vol.delete()

    waiters["instance_terminated"].wait.assert_called_once_with(InstanceIds=[INSTANCE_ID], WaiterConfig=_config())
    waiters["volume_available"].wait.assert_called_once_with(VolumeIds=[VOLUME_ID], WaiterConfig=_config())
    assert "volume_deleted" not in waiters
    mock_ec2_client.detach_volume.assert_not_called()
    mock_ec2_client.delete_volume.assert_called_once_with(VolumeId=VOLUME_ID)


def test_delete_root_volume_instance_doesnt_terminate_in_time(
    vol: EBSVolume, mock_ec2_client: MagicMock, waiters: Dict[str, MagicMock]
) -> None:
    """The instance_terminated wait running out fails the delete; the volume is left alone."""
    mock_ec2_client.describe_volumes.return_value = _volume("in-use", [_attachment(ROOT_DEVICE, False)])
    mock_ec2_client.describe_instances.return_value = _instance("shutting-down")
    waiters["instance_terminated"].wait.side_effect = WaiterError(
        name="InstanceTerminated", reason="Max attempts exceeded", last_response={}
    )

    with pytest.raises(WaiterError):
        vol.delete()

    mock_ec2_client.detach_volume.assert_not_called()
    mock_ec2_client.delete_volume.assert_not_called()


@pytest.mark.parametrize(
    "describe_instances",
    [
        pytest.param({"return_value": _instance("terminated")}, id="terminated"),
        pytest.param({"return_value": {"Reservations": []}}, id="no-reservations"),
        pytest.param(
            {
                "side_effect": ClientError(
                    {"Error": {"Code": "InvalidInstanceID.NotFound", "Message": "not found"}}, "DescribeInstances"
                )
            },
            id="not-found",
        ),
    ],
)
@pytest.mark.parametrize(
    "delete_on_termination, waiter, deleted_by_us",
    [(True, "volume_deleted", False), (False, "volume_available", True)],
)
def test_delete_volume_of_terminated_instance(  # pylint: disable=too-many-arguments
    vol: EBSVolume,
    mock_ec2_client: MagicMock,
    waiters: Dict[str, MagicMock],
    describe_instances: Dict,
    delete_on_termination: bool,
    waiter: str,
    deleted_by_us: bool,
) -> None:
    """
    The volume still shows an attachment to an instance that is terminated or gone: EC2 has released it, or
    deletes it with DeleteOnTermination.  Nothing is detached and nothing is waited for on the instance.
    """
    mock_ec2_client.describe_volumes.return_value = _volume("in-use", [_attachment(ROOT_DEVICE, delete_on_termination)])
    mock_ec2_client.describe_instances.configure_mock(**describe_instances)

    vol.delete()

    waiters[waiter].wait.assert_called_once_with(VolumeIds=[VOLUME_ID], WaiterConfig=_config())
    assert "instance_terminated" not in waiters
    mock_ec2_client.detach_volume.assert_not_called()
    assert mock_ec2_client.delete_volume.called is deleted_by_us


def test_delete_describe_instances_error_propagates(vol: EBSVolume, mock_ec2_client: MagicMock) -> None:
    """An error other than InvalidInstanceID.NotFound isn't taken for a terminated instance."""
    mock_ec2_client.describe_volumes.return_value = _volume("in-use", [_attachment(ROOT_DEVICE, True)])
    mock_ec2_client.describe_instances.side_effect = ClientError(
        {"Error": {"Code": "UnauthorizedOperation", "Message": "denied"}}, "DescribeInstances"
    )

    with pytest.raises(ClientError):
        vol.delete()

    mock_ec2_client.detach_volume.assert_not_called()
    mock_ec2_client.delete_volume.assert_not_called()


def test_delete_volume_being_deleted(vol: EBSVolume, mock_ec2_client: MagicMock, waiters: Dict[str, MagicMock]) -> None:
    """A volume EC2 is already deleting isn't deleted again: wait until it's gone."""
    mock_ec2_client.describe_volumes.return_value = _volume("deleting")

    vol.delete()

    waiters["volume_deleted"].wait.assert_called_once_with(VolumeIds=[VOLUME_ID], WaiterConfig=_config())
    mock_ec2_client.delete_volume.assert_not_called()


def test_delete_deleted_volume(vol: EBSVolume, mock_ec2_client: MagicMock, waiters: Dict[str, MagicMock]) -> None:
    """A deleted volume is left alone."""
    mock_ec2_client.describe_volumes.return_value = _volume("deleted")

    vol.delete()

    assert not waiters
    mock_ec2_client.delete_volume.assert_not_called()


def test_delete_waits_share_one_bound(mock_ec2_client: MagicMock, waiters: Dict[str, MagicMock]) -> None:
    """delete()'s waits together take at most wait_timeout: a later wait gets what an earlier one left."""
    vol = EBSVolume(VOLUME_ID, region="us-east-1", wait_timeout=120)
    vol._client_instance = mock_ec2_client
    mock_ec2_client.describe_volumes.return_value = _volume("in-use", [_attachment(ROOT_DEVICE, True)])
    mock_ec2_client.describe_instances.return_value = _instance("shutting-down")

    # delete() starts at 1000; the first wait starts then, the second 100 s later.
    with mock.patch("infrahouse_toolkit.aws.ebs_volume.monotonic", side_effect=[1000.0, 1000.0, 1100.0]):
        vol.delete()

    waiters["instance_terminated"].wait.assert_called_once_with(
        InstanceIds=[INSTANCE_ID], WaiterConfig=_config(120 // EBS_WAIT_DELAY)
    )
    # 20 s left: two checks, 15 s apart.
    waiters["volume_deleted"].wait.assert_called_once_with(VolumeIds=[VOLUME_ID], WaiterConfig=_config(2))


def test_delete_wait_checks_at_least_once(mock_ec2_client: MagicMock, waiters: Dict[str, MagicMock]) -> None:
    """With the bound used up, a wait still checks once, without sleeping."""
    vol = EBSVolume(VOLUME_ID, region="us-east-1", wait_timeout=0)
    vol._client_instance = mock_ec2_client
    mock_ec2_client.describe_volumes.return_value = _volume("deleting")

    vol.delete()

    waiters["volume_deleted"].wait.assert_called_once_with(VolumeIds=[VOLUME_ID], WaiterConfig=_config(1))


def test_delete_already_gone(vol: EBSVolume, mock_ec2_client: MagicMock) -> None:
    """Deleting an already-gone volume should be a no-op."""
    mock_ec2_client.describe_volumes.side_effect = ClientError(
        {"Error": {"Code": "InvalidVolume.NotFound", "Message": "not found"}},
        "DescribeVolumes",
    )
    vol.delete()
    mock_ec2_client.delete_volume.assert_not_called()
