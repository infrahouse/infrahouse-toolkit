"""Tests for :class:`infrahouse_toolkit.aws.resource_deletion.ResourceDeleter`: passes, waits, outcomes."""

from typing import List
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, WaiterError
from infrahouse_core.aws import ASG
from infrahouse_core.aws.exceptions import IHEFSMountTargetsTimeout, IHSecretNotFound

from infrahouse_toolkit.aws.exceptions import IHRootVolumeInUse
from infrahouse_toolkit.aws.resource_deletion import DeletionState, ResourceDeleter
from infrahouse_toolkit.aws.resource_discovery import resource_for_arn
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


def test_lambda_security_group_is_retried_until_it_goes(session, clock) -> None:
    """
    The issue's Lambda case: the function goes in pass 1, and its security group fails until Lambda releases the
    network interfaces.  Passes that delete nothing don't end the run.
    """
    function = resource()
    group = resource(delete_effect=[_in_use(), _in_use(), _in_use(), None])
    targets = [target(f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:pmm-raft", function), target(SG_ARN, group)]

    _deleter(session, clock).delete(targets)

    assert [t.state for t in targets] == [DeletionState.DELETED, DeletionState.DELETED]
    assert group.delete.call_count == 4
    assert clock.sleeps == [15, 30, 60]


def test_always_failing_resource_is_retried_until_max_wait(session, clock) -> None:
    """A resource that keeps failing is retried until the next pass would start after --max-wait."""
    stuck = resource(delete_effect=_in_use("still in use"))
    targets = [target(SG_ARN, stuck)]
    lines: List[str] = []

    _deleter(session, clock, max_wait=900, lines=lines).delete(targets)

    # Passes at 0, 15, 45, then every 60 s from 105 s up to 885 s; the next would start at 945 s.
    assert sum(clock.sleeps) == 885
    assert clock.sleeps[:4] == [15, 30, 60, 60]
    assert stuck.delete.call_count == 17
    assert targets[0].state is DeletionState.FAILED
    assert targets[0].last_error == "still in use"
    assert "1 resource(s) failed; the --max-wait of 900 s is used up.\n" in lines


def test_raised_max_wait_lets_a_slow_resource_go_late(session, clock) -> None:
    """
    A raised --max-wait is used in full: a security group whose Lambda network interfaces take over half an hour to
    be released is deleted when they are.
    """
    start = clock.now

    def _slow_delete():
        if clock.now - start < 2000:
            raise _in_use()

    group = resource(delete_effect=_slow_delete)
    targets = [target(SG_ARN, group)]

    _deleter(session, clock, max_wait=2400).delete(targets)

    assert targets[0].state is DeletionState.DELETED
    # The first pass at or after 2000 s: 105 s + 32 * 60 s.
    assert sum(clock.sleeps) == 2025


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


def test_secret_scheduled_for_deletion_is_deleted_on_a_rerun(session, clock) -> None:
    """
    A secret an earlier run scheduled for deletion still exists, so a rerun tries it, and its forced delete
    finishes the deletion.
    """
    secretsmanager = MagicMock()
    secretsmanager.describe_secret.return_value = {"ARN": SECRET_ARN, "DeletedDate": "2026-12-01T00:00:00Z"}
    secret_session = MagicMock()
    secret_session.client.return_value = secretsmanager
    targets = [target(SECRET_ARN, resource_for_arn(SECRET_ARN, session=secret_session))]

    _deleter(session, clock).delete(targets)

    assert targets[0].state is DeletionState.DELETED
    secretsmanager.delete_secret.assert_called_once_with(SecretId=SECRET_ARN, ForceDeleteWithoutRecovery=True)


def _scheduled_secret(force: bool, describe_error: ClientError = None):
    """
    A secret an earlier run scheduled for deletion, as resource_for_arn() gives it, and its Secrets Manager client.

    :param describe_error: What DescribeSecret raises instead, e.g. the resource policy's deny.
    """
    secretsmanager = MagicMock()
    secretsmanager.describe_secret.return_value = {"ARN": SECRET_ARN, "DeletedDate": "2026-12-01T00:00:00Z"}
    secretsmanager.describe_secret.side_effect = describe_error
    secret_session = MagicMock()
    secret_session.client.return_value = secretsmanager
    return resource_for_arn(SECRET_ARN, session=secret_session, force_secrets=force), secretsmanager


def test_scheduled_secret_without_force_is_in_progress(session, clock) -> None:
    """
    Without force, a secret already scheduled for deletion is in progress: it isn't deleted again, and isn't counted
    as deleted on every rerun.
    """
    secret, secretsmanager = _scheduled_secret(force=False)
    targets = [target(SECRET_ARN, secret)]
    lines: List[str] = []

    _deleter(session, clock, lines=lines).delete(targets)

    assert targets[0].state is DeletionState.IN_PROGRESS
    assert targets[0].last_error is None
    assert "  Deletion already in progress.\n" in lines
    secretsmanager.delete_secret.assert_not_called()


def test_secret_not_scheduled_without_force_is_scheduled(session, clock) -> None:
    """Without force, a secret not scheduled for deletion yet is scheduled, and counted as deleted."""
    secret, secretsmanager = _scheduled_secret(force=False)
    secretsmanager.describe_secret.return_value = {"ARN": SECRET_ARN}
    targets = [target(SECRET_ARN, secret)]

    _deleter(session, clock).delete(targets)

    assert targets[0].state is DeletionState.DELETED
    secretsmanager.delete_secret.assert_called_once_with(SecretId=SECRET_ARN)


def test_scheduled_secret_with_force_is_not_in_progress(session, clock) -> None:
    """With force, the default, a scheduled secret is no deletion in progress: its forced delete finishes it."""
    secret, secretsmanager = _scheduled_secret(force=True)
    targets = [target(SECRET_ARN, secret)]

    _deleter(session, clock).delete(targets)

    assert targets[0].state is DeletionState.DELETED
    secretsmanager.delete_secret.assert_called_once_with(SecretId=SECRET_ARN, ForceDeleteWithoutRecovery=True)


def test_secret_whose_policy_denies_describe_goes_on_to_delete(session, clock) -> None:
    """
    When the resource policy denies the admin's DescribeSecret, whether the secret is scheduled can't be told: its
    delete() is tried, where the owner-role path takes over.
    """
    denied = client_error("AccessDeniedException", "with an explicit deny in a resource-based policy", "DescribeSecret")
    secret, secretsmanager = _scheduled_secret(force=False, describe_error=denied)
    targets = [target(SECRET_ARN, secret)]

    _deleter(session, clock, max_wait=0).delete(targets)

    assert targets[0].state is DeletionState.FAILED
    assert "no owner tag" in targets[0].last_error
    secretsmanager.delete_secret.assert_not_called()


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
        (
            IHRootVolumeInUse("vol-0abcdef1234567890", "i-0123456789abcdef0", "running"),
            "Volume vol-0abcdef1234567890 is the root volume of instance i-0123456789abcdef0, which is running: "
            "terminate the instance first.",
        ),
        (
            IHRootVolumeInUse("vol-0abcdef1234567890", "i-0123456789abcdef0", "shutting-down"),
            "Volume vol-0abcdef1234567890 is the root volume of instance i-0123456789abcdef0, which is shutting-down: "
            "wait for it to terminate.",
        ),
        (client_error("ResourceInUse", "Target group is in use"), "Target group is in use"),
    ],
)
def test_one_error_doesnt_stop_the_others(session, clock, error: Exception, message: str) -> None:
    """ClientError, IHAWSException (core's, or a toolkit error that is one) and TimeoutError fail one resource."""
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


def test_real_asg_is_force_deleted_and_its_instances_waited_for(session, clients, clock) -> None:
    """
    With infrahouse-core's ASG, as resource_for_arn() builds it from the ARN, the group is found by its name,
    force-deleted, and its instances are waited for before the security group.
    """
    autoscaling = clients["autoscaling"]

    def _describe(AutoScalingGroupNames):  # pylint: disable=invalid-name
        if AutoScalingGroupNames != ["pmm-test"]:
            return {"AutoScalingGroups": []}
        return {
            "AutoScalingGroups": [
                {"AutoScalingGroupName": "pmm-test", "Instances": [{"InstanceId": "i-0aaaaaaaaaaaaaaaa"}], "Tags": []}
            ]
        }

    autoscaling.describe_auto_scaling_groups.side_effect = _describe
    _instance_states(clients, ["i-0aaaaaaaaaaaaaaaa"], [])
    group = resource_for_arn(ASG_ARN, region=REGION, session=session)
    targets = [target(ASG_ARN, group), target(SG_ARN, resource())]

    _deleter(session, clock).delete(targets)

    assert isinstance(group, ASG)
    assert targets[0].state is DeletionState.DELETED
    autoscaling.delete_auto_scaling_group.assert_called_once_with(AutoScalingGroupName="pmm-test", ForceDelete=True)
    first_call = clients["ec2"].get_paginator.return_value.paginate.call_args_list[0]
    assert first_call.kwargs["Filters"][0]["Values"] == ["i-0aaaaaaaaaaaaaaaa"]
    assert clock.sleeps == [15]


def test_instances_of_a_group_whose_delete_failed_arent_waited_for(session, clients, clock) -> None:
    """A group whose delete() failed terminates nothing: its instances aren't waited for, and it is retried."""
    clients["autoscaling"].describe_auto_scaling_groups.return_value = {
        "AutoScalingGroups": [{"Instances": [{"InstanceId": "i-0aaaaaaaaaaaaaaaa"}]}]
    }
    group = resource(delete_effect=[client_error("ScalingActivityInProgress", "Scaling activity in progress"), None])
    targets = [target(ASG_ARN, group), target(SG_ARN, resource())]

    _deleter(session, clock, max_wait=0).delete(targets)

    clients["ec2"].get_paginator.assert_not_called()
    assert targets[0].state is DeletionState.FAILED
    assert targets[1].state is DeletionState.DELETED


def test_instances_of_a_group_being_deleted_are_waited_for(session, clients, clock) -> None:
    """A group already being deleted is terminating its instances: they are waited for."""
    clients["autoscaling"].describe_auto_scaling_groups.return_value = {
        "AutoScalingGroups": [{"Status": "Delete in progress", "Instances": [{"InstanceId": "i-0aaaaaaaaaaaaaaaa"}]}]
    }
    _instance_states(clients, [])

    _deleter(session, clock).delete([target(ASG_ARN, resource()), target(SG_ARN, resource())])

    first_call = clients["ec2"].get_paginator.return_value.paginate.call_args_list[0]
    assert first_call.kwargs["Filters"][0]["Values"] == ["i-0aaaaaaaaaaaaaaaa"]


def test_waiter_error_fails_one_resource(session, clock) -> None:
    """A WaiterError (a BotoCoreError) from delete() fails that resource; the next one is still deleted."""
    error = WaiterError(
        name="NetworkInterfaceAvailable",
        reason="Waiter encountered a terminal failure state",
        last_response={},
    )
    interface = resource(delete_effect=error)
    after = resource()
    targets = [
        target(f"arn:aws:ec2:{REGION}:{ACCOUNT}:network-interface/eni-0123456789abcdef0", interface),
        target(SG_ARN, after),
    ]

    _deleter(session, clock, max_wait=0).delete(targets)

    after.delete.assert_called_once_with()
    assert targets[0].state is DeletionState.FAILED
    assert targets[0].last_error == str(error)


def test_connection_error_in_exists_still_tries_delete(session, clock) -> None:
    """A BotoCoreError from exists doesn't end the run: delete() is tried."""
    unknown = MagicMock()
    type(unknown).exists = property(MagicMock(side_effect=EndpointConnectionError(endpoint_url="https://ec2")))
    targets = [target(SG_ARN, unknown)]

    _deleter(session, clock).delete(targets)

    unknown.delete.assert_called_once_with()
    assert targets[0].state is DeletionState.DELETED


def test_connection_error_in_deletion_check_still_tries_delete(session, clients, clock) -> None:
    """A BotoCoreError while checking whether a group is being deleted doesn't end the run: delete() is tried."""
    clients["autoscaling"].describe_auto_scaling_groups.side_effect = EndpointConnectionError(
        endpoint_url="https://autoscaling"
    )
    group = resource()

    _deleter(session, clock).delete([target(ASG_ARN, group)])

    group.delete.assert_called_once_with()


def test_instance_state_lookup_error_goes_on_and_retries_the_wait(session, clients, clock) -> None:
    """If the instances' state can't be read, the pass goes on, and the next pass waits for them again."""
    calls = []

    def _paginate(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise EndpointConnectionError(endpoint_url="https://ec2")
        return [{"Reservations": []}]

    clients["ec2"].get_paginator.return_value.paginate.side_effect = _paginate
    group = resource(delete_effect=[_in_use(), None])
    lines: List[str] = []
    targets = [target(INSTANCE_ARN, resource()), target(SG_ARN, group), target(ALARM_ARN, resource())]

    _deleter(session, clock, lines=lines).delete(targets)

    assert len(calls) == 2
    assert all(t.state is DeletionState.DELETED for t in targets)
    assert any(line.startswith("  Can't check the instances' state, going on:") for line in lines)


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
