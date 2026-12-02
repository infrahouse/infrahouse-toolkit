"""Tests for :class:`infrahouse_toolkit.aws.resource_deletion.ResourceDeleter`: passes, waits, outcomes."""

from typing import List
from unittest.mock import MagicMock

import pytest
from infrahouse_core.aws.exceptions import IHEFSMountTargetsTimeout, IHSecretNotFound

from infrahouse_toolkit.aws.resource_deletion import DeletionState, ResourceDeleter
from infrahouse_toolkit.aws.tests.resource_deletion.conftest import (
    ACCOUNT,
    ALARM_ARN,
    ASG_ARN,
    DISTRIBUTION_ARN,
    INSTANCE_ARN,
    REGION,
    SG_ARN,
    TOPIC_ARN,
    FakeClock,
    client_error,
    resource,
    target,
)

SECRET_ARN = f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:pmm-admin-AbCdEf"


def _deleter(session, clock: FakeClock, max_wait: float = 900, lines: List[str] = None) -> ResourceDeleter:
    return ResourceDeleter(
        session, max_wait, (lines if lines is not None else []).append, sleeper=clock.sleep, clock=clock
    )


def _in_use(message: str = "resource sg-0abcdef1234567890 has a dependent object"):
    return client_error("DependencyViolation", message, "DeleteSecurityGroup")


def test_all_deleted_in_one_pass(session, clock) -> None:
    """Resources that delete cleanly take one pass and no waiting."""
    targets = [target(ALARM_ARN, resource()), target(TOPIC_ARN, resource())]

    _deleter(session, clock).delete(targets)

    assert [t.state for t in targets] == [DeletionState.DELETED, DeletionState.DELETED]
    assert clock.sleeps == []


def test_failure_is_retried_after_a_wait(session, clock) -> None:
    """A security group that fails while Lambda network interfaces linger is deleted on the next pass."""
    group = resource(delete_effect=[_in_use(), None])
    targets = [target(ALARM_ARN, resource()), target(SG_ARN, group)]

    _deleter(session, clock).delete(targets)

    assert targets[1].state is DeletionState.DELETED
    assert targets[1].last_error is None
    assert group.delete.call_count == 2
    assert clock.sleeps == [15]


def test_passes_back_off(session, clock) -> None:
    """Passes are 15 s, then 30 s, then 60 s apart, and 60 s after that."""
    targets = [target(f"{TOPIC_ARN}-{n}", resource(delete_effect=[_in_use()] * n + [None])) for n in range(5)]

    _deleter(session, clock).delete(targets)

    assert all(t.state is DeletionState.DELETED for t in targets)
    assert clock.sleeps == [15, 30, 60, 60]


def test_stops_when_a_pass_deletes_nothing(session, clock) -> None:
    """A pass that deletes nothing ends the run: the failure is kept, with its last error."""
    stuck = resource(delete_effect=_in_use("still in use"))
    targets = [target(ALARM_ARN, resource()), target(SG_ARN, stuck)]
    lines: List[str] = []

    _deleter(session, clock, lines=lines).delete(targets)

    assert stuck.delete.call_count == 2
    assert clock.sleeps == [15]
    assert targets[1].state is DeletionState.FAILED
    assert targets[1].last_error == "still in use"
    assert "Pass 2 deleted nothing; not retrying.\n" in lines


def test_first_pass_without_progress_doesnt_wait(session, clock) -> None:
    """When the first pass deletes nothing, there's no second pass and no waiting."""
    stuck = resource(delete_effect=_in_use())

    _deleter(session, clock).delete([target(SG_ARN, stuck)])

    assert stuck.delete.call_count == 1
    assert clock.sleeps == []


def test_stops_when_max_wait_is_used_up(session, clock) -> None:
    """No pass starts after --max-wait: 15 s fits in 40 s, 15 + 30 s doesn't."""
    targets = [target(f"{TOPIC_ARN}-{n}", resource(delete_effect=[_in_use()] * n + [None])) for n in range(4)]
    lines: List[str] = []

    _deleter(session, clock, max_wait=40, lines=lines).delete(targets)

    assert clock.sleeps == [15]
    assert [t.state for t in targets] == [DeletionState.DELETED] * 2 + [DeletionState.FAILED] * 2
    assert "2 resource(s) failed; the --max-wait of 40 s is used up.\n" in lines


def test_max_wait_zero_makes_one_pass(session, clock) -> None:
    """With --max-wait 0 there's one pass and no sleep."""
    group = resource(delete_effect=[_in_use(), None])

    _deleter(session, clock, max_wait=0).delete([target(ALARM_ARN, resource()), target(SG_ARN, group)])

    assert group.delete.call_count == 1
    assert clock.sleeps == []


def test_resource_already_gone_is_not_deleted(session, clock) -> None:
    """A resource that no longer exists counts as already gone, not as failed, and its delete() isn't called."""
    gone = resource(exists=False)
    targets = [target(ALARM_ARN, gone)]

    _deleter(session, clock).delete(targets)

    gone.delete.assert_not_called()
    assert targets[0].state is DeletionState.GONE


def test_failure_that_goes_away_counts_as_gone(session, clock) -> None:
    """A resource that failed and is gone by the next pass counts as gone, and that pass made progress."""
    flaky = MagicMock()
    type(flaky).exists = property(MagicMock(side_effect=[True, False]))
    flaky.delete.side_effect = client_error("ResourceInUse", "busy")
    targets = [target(ALARM_ARN, resource()), target(TOPIC_ARN, flaky)]

    _deleter(session, clock).delete(targets)

    assert targets[1].state is DeletionState.GONE
    assert targets[1].last_error is None
    assert flaky.delete.call_count == 1


def test_exists_that_cant_be_read_still_tries_delete(session, clock) -> None:
    """When exists raises a ClientError, delete() is tried, and its outcome counts."""
    unknown = MagicMock()
    type(unknown).exists = property(MagicMock(side_effect=client_error("AccessDenied", "denied")))
    targets = [target(ALARM_ARN, unknown)]

    _deleter(session, clock).delete(targets)

    unknown.delete.assert_called_once_with()
    assert targets[0].state is DeletionState.DELETED


def test_secret_not_found_counts_as_gone(session, clock) -> None:
    """A secret that disappears between discovery and deletion counts as gone."""
    secret = resource(delete_effect=IHSecretNotFound("Secret not found"))
    targets = [target(SECRET_ARN, secret)]

    _deleter(session, clock).delete(targets)

    assert targets[0].state is DeletionState.GONE
    assert clock.sleeps == []


@pytest.mark.parametrize(
    "error, message",
    [
        (TimeoutError("Executing timed out after 1800 seconds"), "Executing timed out after 1800 seconds"),
        (TimeoutError(), "TimeoutError"),
        (IHEFSMountTargetsTimeout("Mount targets still there"), "Mount targets still there"),
        (client_error("ResourceInUse", "Target group is in use"), "Target group is in use"),
    ],
)
def test_one_error_doesnt_stop_the_others(session, clock, error: Exception, message: str) -> None:
    """ClientError, IHAWSException and TimeoutError fail one resource; the others are still deleted."""
    failing = resource(delete_effect=error)
    after = resource()
    targets = [target(DISTRIBUTION_ARN, failing), target(TOPIC_ARN, after)]

    _deleter(session, clock).delete(targets)

    after.delete.assert_called_once_with()
    assert targets[0].state is DeletionState.FAILED
    assert targets[0].last_error == message


def test_other_exceptions_propagate(session, clock) -> None:
    """An error the deleter can't handle isn't muted."""
    with pytest.raises(ValueError):
        _deleter(session, clock).delete([target(TOPIC_ARN, resource(delete_effect=ValueError("bug")))])


def test_deleted_resource_is_not_retried(session, clock) -> None:
    """A resource whose delete() returned isn't tried again, though it still exists (a key pending deletion)."""
    key = resource()
    group = resource(delete_effect=[_in_use(), None])
    targets = [target(SG_ARN, group), target(f"arn:aws:kms:{REGION}:{ACCOUNT}:key/1234abcd", key)]

    _deleter(session, clock).delete(targets)

    key.delete.assert_called_once_with()
    assert group.delete.call_count == 2


def test_group_being_deleted_is_in_progress(session, clients, clock) -> None:
    """An auto scaling group with a Status is being deleted: it isn't deleted again, nor retried."""
    clients["autoscaling"].describe_auto_scaling_groups.return_value = {
        "AutoScalingGroups": [{"Status": "Delete in progress", "Instances": []}]
    }
    group = resource()
    targets = [target(ASG_ARN, group)]

    _deleter(session, clock).delete(targets)

    group.delete.assert_not_called()
    assert targets[0].state is DeletionState.IN_PROGRESS
    clients["autoscaling"].describe_auto_scaling_groups.assert_called_once_with(AutoScalingGroupNames=["pmm-test"])


@pytest.mark.parametrize("status", ["Delete in progress", "Deleting"])
def test_distribution_being_deleted_is_in_progress(session, clients, clock, status: str) -> None:
    """A CloudFront distribution being deleted isn't deleted again, nor retried."""
    clients["cloudfront"].get_distribution.return_value = {"Distribution": {"Status": status}}
    distribution = resource()
    targets = [target(DISTRIBUTION_ARN, distribution)]

    _deleter(session, clock).delete(targets)

    distribution.delete.assert_not_called()
    assert targets[0].state is DeletionState.IN_PROGRESS
    clients["cloudfront"].get_distribution.assert_called_once_with(Id="E1A2B3C4D5E6F7")


def test_deployed_distribution_is_deleted(session, clock) -> None:
    """A distribution in Deployed status is deleted."""
    distribution = resource()

    _deleter(session, clock).delete([target(DISTRIBUTION_ARN, distribution)])

    distribution.delete.assert_called_once_with()


def _instance_states(clients, *pages_by_call) -> None:
    """Make describe_instances return, call after call, instances with the given ids as not terminated."""
    clients["ec2"].get_paginator.return_value.paginate.side_effect = [
        [{"Reservations": [{"Instances": [{"InstanceId": i} for i in ids]}]}] for ids in pages_by_call
    ]


def test_waits_for_instances_before_security_groups(session, clients, clock) -> None:
    """After terminating an instance, the deleter waits until it's terminated before deleting a security group."""
    events: List[str] = []
    instance = resource()
    instance.delete.side_effect = lambda: events.append("terminate")
    group = resource()
    group.delete.side_effect = lambda: events.append("security group")
    states = iter([["i-0123456789abcdef0"], []])

    def _paginate(**kwargs):
        events.append("describe")
        assert kwargs["Filters"][0] == {"Name": "instance-id", "Values": ["i-0123456789abcdef0"]}
        return [{"Reservations": [{"Instances": [{"InstanceId": i} for i in next(states)]}]}]

    clients["ec2"].get_paginator.return_value.paginate.side_effect = _paginate

    _deleter(session, clock).delete([target(INSTANCE_ARN, instance), target(SG_ARN, group)])

    assert events == ["terminate", "describe", "describe", "security group"]
    assert clock.sleeps == [15]


def test_instance_found_shutting_down_is_waited_for(session, clients, clock) -> None:
    """An instance already shutting down (exists is False) is gone, and still waited for."""
    _instance_states(clients, ["i-0123456789abcdef0"], [])
    targets = [target(INSTANCE_ARN, resource(exists=False)), target(SG_ARN, resource())]

    _deleter(session, clock).delete(targets)

    assert targets[0].state is DeletionState.GONE
    assert clock.sleeps == [15]


def test_group_instances_are_waited_for(session, clients, clock) -> None:
    """The instances of a force-deleted auto scaling group are waited for, though discovery didn't find them."""
    clients["autoscaling"].describe_auto_scaling_groups.return_value = {
        "AutoScalingGroups": [
            {"Instances": [{"InstanceId": "i-0aaaaaaaaaaaaaaaa"}, {"InstanceId": "i-0bbbbbbbbbbbbbbbb"}]}
        ]
    }
    _instance_states(clients, ["i-0aaaaaaaaaaaaaaaa"], [])
    group = resource()

    _deleter(session, clock).delete([target(ASG_ARN, group), target(SG_ARN, resource())])

    group.delete.assert_called_once_with()
    first_call = clients["ec2"].get_paginator.return_value.paginate.call_args_list[0]
    assert first_call.kwargs["Filters"][0]["Values"] == ["i-0aaaaaaaaaaaaaaaa", "i-0bbbbbbbbbbbbbbbb"]
    assert clock.sleeps == [15]


def test_instance_wait_is_bounded_by_max_wait(session, clients, clock) -> None:
    """Instances that don't terminate are waited for until --max-wait, then the run goes on."""
    clients["ec2"].get_paginator.return_value.paginate.side_effect = None
    clients["ec2"].get_paginator.return_value.paginate.return_value = [
        {"Reservations": [{"Instances": [{"InstanceId": "i-0123456789abcdef0"}]}]}
    ]
    group = resource()
    lines: List[str] = []

    _deleter(session, clock, max_wait=40, lines=lines).delete([target(INSTANCE_ARN, resource()), target(SG_ARN, group)])

    assert clock.sleeps == [15, 15, 10]
    group.delete.assert_called_once_with()
    assert "  Not terminated within --max-wait: i-0123456789abcdef0\n" in lines


def test_no_instances_no_wait(session, clients, clock) -> None:
    """Without instances to wait for, EC2 isn't asked about any."""
    _deleter(session, clock).delete([target(SG_ARN, resource())])

    clients["ec2"].get_paginator.assert_not_called()
