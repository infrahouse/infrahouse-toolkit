"""
Delete the resources ``ih-aws resources delete`` found, dependents first, in passes.

AWS refuses to delete a resource while another one still uses it: a target group
in use by a listener, a security group that an instance or a Lambda network
interface is in.  :class:`DeletionPlan` puts the resources in dependency order,
by the rank :data:`DELETE_ORDER` gives their service and type, and
:class:`ResourceDeleter` deletes them in that order.  It waits for the
instances it terminated to be ``terminated`` before it goes on past them, and
retries what failed in further passes, until nothing is left to retry or the
time budget (``--max-wait``) is used up.
"""

from dataclasses import dataclass
from enum import Enum
from logging import getLogger
from time import monotonic, sleep
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from infrahouse_core.aws.exceptions import IHAWSException, IHSecretNotFound

from infrahouse_toolkit.aws.owned_secret import OwnedSecret
from infrahouse_toolkit.aws.rds_deletion import (
    RDSClusterWithProtectionCheck,
    RDSInstanceWithProtectionCheck,
)
from infrahouse_toolkit.aws.resource_discovery import parse_arn

LOG = getLogger(__name__)

# Rank of each resource type, keyed on (service, resource type) as parse_arn() gives them: lower goes first.
# A resource goes before the ones it uses, so that nothing still uses a resource when its turn comes.
DELETE_ORDER: Dict[Tuple[str, Optional[str]], int] = {
    # Force-deleted: the group's instances are terminated with it, and it doesn't launch replacements.
    ("autoscaling", "autoScalingGroup"): 10,
    ("ecs", "service"): 20,
    # A capacity provider can't be deleted while a cluster uses it.
    ("ecs", "cluster"): 21,
    ("ecs", "capacity-provider"): 22,
    # ResourceDeleter waits here until the instances are terminated.
    ("ec2", "instance"): 30,
    ("lambda", "function"): 40,
    # Like a Lambda function, an application in a VPC holds network interfaces in its security groups.  Its IAM
    # role and its log groups (the default rank) go after it too.
    ("emr-serverless", "applications"): 41,
    # An RDS instance's network interfaces hold its security groups, and the instances and clusters in a DB subnet
    # group hold the group.  A cluster's delete() deletes its member instances first.
    ("rds", "cluster"): 44,
    ("rds", "db"): 45,
    ("elasticloadbalancing", "listener-rule"): 50,
    ("elasticloadbalancing", "listener"): 51,
    ("elasticloadbalancing", "loadbalancer"): 60,
    ("elasticloadbalancing", "targetgroup"): 70,
    ("elasticfilesystem", "file-system"): 80,
    # Within a VPC: an interface endpoint's network interfaces are in subnets and security groups.
    ("ec2", "vpc-endpoint"): 82,
    ("ec2", "vpc-flow-log"): 83,
    # A NAT gateway holds its elastic IP and its network interface in a subnet.
    ("ec2", "natgateway"): 85,
    ("ec2", "network-interface"): 90,
    ("ec2", "volume"): 100,
    ("ec2", "security-group-rule"): 110,
    ("ec2", "security-group"): 120,
    # A DB subnet group holds its subnets; RDS deletes it once its instances and clusters are gone.
    ("rds", "subgrp"): 121,
    # An elastic IP is released once nothing is associated with it, and an internet gateway is detached once no
    # public address in its VPC is mapped (an elastic IP's included).
    ("ec2", "elastic-ip"): 122,
    ("ec2", "internet-gateway"): 123,
    # A subnet goes once no network interface is in it; a route table once no subnet is associated with it.
    ("ec2", "subnet"): 124,
    ("ec2", "route-table"): 125,
    # The VPC goes last of what is in it, with its default security group, main route table and default network ACL.
    ("ec2", "vpc"): 126,
    ("ec2", "launch-template"): 130,
    ("ec2", "key-pair"): 131,
    # A distribution goes before the policies and functions it uses.
    ("cloudfront", "distribution"): 135,
    ("iam", "instance-profile"): 140,
    ("iam", "role"): 141,
    ("iam", "policy"): 142,
    # KMS keys go last: other resources may be encrypted with them.
    ("kms", "key"): 200,
}

# Rank of the types DELETE_ORDER doesn't name: after IAM, before KMS keys.
DEFAULT_DELETE_RANK = 150

# Resources ranked above this are deleted only after the instances are terminated.
EC2_INSTANCE_RANK = DELETE_ORDER[("ec2", "instance")]

# Seconds between passes: the first, the second, then the last one for every later pass.
PASS_DELAYS: Tuple[int, ...] = (15, 30, 60)

# Seconds between checks while waiting for instances to terminate; the instance_terminated waiter's delay.
TERMINATION_POLL_INTERVAL = 15

# Default --max-wait, in seconds.
DEFAULT_MAX_WAIT = 900

# Instance states other than terminated, for the instance-state-name filter.
_NOT_TERMINATED_STATES = ["pending", "running", "shutting-down", "stopping", "stopped"]


class DeletionState(Enum):
    """Where a resource is in a deletion run."""

    TO_DELETE = "to delete"
    DELETED = "deleted"
    GONE = "already gone"
    IN_PROGRESS = "deletion in progress"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass
class DeletionTarget:
    """
    A resource to delete.

    :param arn: The resource's ARN.
    :param tags: The resource's tags.
    :param resource: The infrahouse-core (or toolkit) object with ``exists`` and ``delete()``, ``None`` when no
        class is available for the ARN.
    :param state: Where the resource is in the run.
    :param last_error: The error of the last failed attempt, or why the resource is left.
    """

    arn: str
    tags: Dict[str, str]
    resource: Optional[Any]
    state: DeletionState = DeletionState.TO_DELETE
    last_error: Optional[str] = None

    @property
    def rank(self) -> int:
        """
        :return: The resource's rank in :data:`DELETE_ORDER`.
        """
        return DeletionPlan.rank(self.arn)


class DeletionPlan:
    """
    The resources to delete, in dependency order.

    :param found: The existing resources, as dicts with ``arn`` and ``tags`` keys.
    :param resource_factory: Returns the object to delete a resource with, from its ARN, or ``None``.
    """

    def __init__(self, found: Iterable[Dict], resource_factory: Callable[[str], Optional[Any]]):
        targets = []
        for item in found:
            resource = resource_factory(item["arn"])
            target = DeletionTarget(arn=item["arn"], tags=item["tags"], resource=resource)
            if resource is None:
                target.state = DeletionState.SKIPPED
                target.last_error = "no resource class available"
            targets.append(target)
        # sorted() is stable: resources of one rank stay in the order they were found.
        self._targets = sorted(targets, key=lambda t: t.rank)

    @property
    def failed(self) -> List[DeletionTarget]:
        """
        :return: The resources whose deletion failed, in deletion order.
        """
        return [t for t in self._targets if t.state is DeletionState.FAILED]

    @property
    def targets(self) -> List[DeletionTarget]:
        """
        :return: All resources of the plan, in deletion order.
        """
        return list(self._targets)

    @property
    def to_delete(self) -> List[DeletionTarget]:
        """
        :return: The resources still to delete, in deletion order.
        """
        return [t for t in self._targets if t.state is DeletionState.TO_DELETE]

    def confirm(self, ask: Callable[[str], str], echo: Callable[[str], None]) -> bool:
        """
        Ask about each resource, in deletion order, before deleting any.

        A resource the answer isn't ``y`` / ``yes`` for is skipped.

        :param ask: Shows a prompt and returns the answer.
        :param echo: Prints a line.
        :return: ``False`` if the user quit (``q``): then nothing is to be deleted.
        """
        total = len(self._targets)
        for idx, target in enumerate(self._targets, 1):
            self._echo_target(echo, f"[{idx}/{total}]", target)
            if target.state is not DeletionState.TO_DELETE:
                echo(f"  SKIPPED: {target.last_error}\n")
                continue
            response = ask("  Delete this resource? [y/n/q]").strip().lower()
            if response in ("q", "quit"):
                return False
            if response not in ("y", "yes"):
                target.state = DeletionState.SKIPPED
                echo("  Skipped.\n")
        return True

    def describe(self, echo: Callable[[str], None]) -> None:
        """
        Print the resources in the order they would be deleted.

        :param echo: Prints a line.
        """
        for idx, target in enumerate(self._targets, 1):
            self._echo_target(echo, f"{idx:>4}.", target)
            if target.state is DeletionState.SKIPPED:
                echo(f"  SKIPPED: {target.last_error}")
            echo("")

    @staticmethod
    def rank(arn: str) -> int:
        """
        :param arn: A resource's ARN.
        :return: Its rank in :data:`DELETE_ORDER`, :data:`DEFAULT_DELETE_RANK` for a type it doesn't name.
        """
        parsed = parse_arn(arn)
        if parsed is None:
            return DEFAULT_DELETE_RANK
        return DELETE_ORDER.get((parsed["service"], parsed["resource_type"]), DEFAULT_DELETE_RANK)

    def summarize(self, echo: Callable[[str], None]) -> None:
        """
        Print the counts, then each resource left with its last error.

        :param echo: Prints a line.
        """
        counts = {state: 0 for state in DeletionState}
        for target in self._targets:
            counts[target.state] += 1
        echo(
            f"Done. Deleted {counts[DeletionState.DELETED]}, "
            f"already gone {counts[DeletionState.GONE]}, "
            f"deletion in progress {counts[DeletionState.IN_PROGRESS]}, "
            f"failed {counts[DeletionState.FAILED]}, "
            f"skipped {counts[DeletionState.SKIPPED]}."
        )
        left = [t for t in self._targets if t.last_error is not None]
        if left:
            echo(f"\nLeft ({len(left)}):")
            for target in left:
                echo(f"  {target.arn}")
                echo(f"    {target.last_error}")

    @staticmethod
    def _echo_target(echo: Callable[[str], None], prefix: str, target: DeletionTarget) -> None:
        """Print a resource's ARN after *prefix*, then its tags."""
        echo(f"{prefix} {target.arn}")
        for key, value in sorted(target.tags.items()):
            echo(f"    {key}: {value}")


class InstanceTermination:  # pylint: disable=too-few-public-methods
    """
    Wait for EC2 instances to be ``terminated``.

    :param ec2_client: EC2 client.
    :param sleeper: Sleeps the given number of seconds.
    :param clock: Returns monotonic time in seconds.
    """

    def __init__(self, ec2_client: Any, sleeper: Callable[[float], None], clock: Callable[[], float]):
        self._ec2_client = ec2_client
        self._sleep = sleeper
        self._clock = clock

    def wait(self, instance_ids: Iterable[str], deadline: float) -> List[str]:
        """
        Wait until the instances are terminated, or until *deadline*.

        An instance EC2 no longer knows counts as terminated.

        :param instance_ids: The instances.
        :param deadline: When to stop waiting, on the *clock*'s scale.
        :return: The instances not terminated yet, sorted; empty if all are.
        """
        waiting = sorted(set(instance_ids))
        while waiting:
            waiting = self._not_terminated(waiting)
            remaining = deadline - self._clock()
            if not waiting or remaining <= 0:
                break
            LOG.info("Waiting for %d instance(s) to terminate: %s", len(waiting), ", ".join(waiting))
            self._sleep(min(TERMINATION_POLL_INTERVAL, remaining))
        return waiting

    def _not_terminated(self, instance_ids: List[str]) -> List[str]:
        """
        :return: Those of *instance_ids* that aren't terminated.  Filters, unlike ``InstanceIds``, don't fail on an
            instance EC2 no longer knows.
        """
        found = set()
        paginator = self._ec2_client.get_paginator("describe_instances")
        for page in paginator.paginate(
            Filters=[
                {"Name": "instance-id", "Values": instance_ids},
                {"Name": "instance-state-name", "Values": _NOT_TERMINATED_STATES},
            ]
        ):
            for reservation in page.get("Reservations", []):
                for instance in reservation.get("Instances", []):
                    found.add(instance["InstanceId"])
        return sorted(found)


class ResourceDeleter:  # pylint: disable=too-few-public-methods,too-many-instance-attributes
    """
    Delete resources in dependency order, in passes.

    Each pass tries the resources left, in :class:`DeletionPlan` order.  Before a resource's ``delete()``, a
    resource that no longer ``exists`` counts as already gone, and an auto scaling group or a CloudFront
    distribution that is already being deleted, or a secret scheduled for deletion when secrets aren't forced,
    counts as in progress: none is deleted again.  A resource whose ``delete()`` returned is not tried again, so a
    delete that AWS completes in the background (a KMS key's scheduled deletion, a force-deleted group) doesn't
    loop.  Errors (``ClientError``, ``BotoCoreError`` such as a ``WaiterError``, ``IHAWSException``,
    ``TimeoutError``) fail that resource only; it is tried again in the next pass.  An error in the deleter's own
    lookups fails that lookup for this pass, never the run.  A throttled call isn't the passes' to retry: the
    clients of a session configured with :class:`~infrahouse_toolkit.aws.client_config.AWSClientConfig`, as
    ``ih-aws``'s is, retry it themselves, and only a call still throttled after their attempts fails a resource.

    Before going on past the EC2 instances, a pass waits until the instances that were terminated (by this run,
    or by the auto scaling groups it deleted or found being deleted) are ``terminated``: until then they hold their
    volumes, network interfaces and security groups.

    Passes go on while a resource has failed, and stop when none is left to retry or when the next pass would
    start after *max_wait* seconds from the start: *max_wait* alone bounds the retries, so a resource that is slow
    to become deletable (a security group whose Lambda network interfaces are still being released) gets all of it.
    Waiting for instances counts against *max_wait* too.  Waits inside a resource's own
    ``delete()``, such as a CloudFront distribution's deployment or an EMR Serverless application's stop, don't.
    infrahouse-core bounds those with its ``timeout()``, which uses ``SIGALRM``: the deleter calls ``delete()`` in
    the thread that calls :meth:`delete`, so that must be the main thread, as it is in the CLI.  An EMR Serverless
    application that is being created, starting or stopping can't be deleted yet: its ``delete()`` fails with a
    ``ValidationException``, and the passes retry it.  A root volume whose instance is still
    ``shutting-down`` (one this run didn't terminate, or one its wait gave up on) fails, without waiting, and is
    retried by the passes, within *max_wait*.

    :param session: Session for the lookups the deleter makes itself: auto scaling groups, CloudFront
        distributions, instance states.
    :param max_wait: Seconds the run may spend waiting, between passes and for instances.
    :param echo: Prints a line.
    :param sleeper: Sleeps the given number of seconds.  Default: :func:`time.sleep`.
    :param clock: Returns monotonic time in seconds.  Default: :func:`time.monotonic`.
    """

    def __init__(  # pylint: disable=too-many-arguments
        self,
        session: boto3.Session,
        max_wait: float,
        echo: Callable[[str], None],
        sleeper: Optional[Callable[[float], None]] = None,
        clock: Optional[Callable[[], float]] = None,
    ):
        self._session = session
        self._max_wait = max_wait
        self._echo = echo
        self._sleep = sleeper or sleep
        self._clock = clock or monotonic
        self._clients: Dict[str, Any] = {}
        self._terminating: Set[str] = set()
        # Instances of the auto scaling groups described before their delete(), by group ARN.
        self._group_instances: Dict[str, Set[str]] = {}

    def delete(self, targets: List[DeletionTarget]) -> None:
        """
        Delete *targets*, setting each one's ``state`` and ``last_error``.

        :param targets: The resources to delete, in deletion order (:attr:`DeletionPlan.to_delete`).
        """
        deadline = self._clock() + self._max_wait
        todo = list(targets)
        pass_number = 1
        while todo:
            if pass_number > 1:
                self._echo(f"Pass {pass_number}: retrying {len(todo)} resource(s).\n")
            self._run_pass(todo, deadline)
            todo = [t for t in todo if t.state is DeletionState.FAILED]
            if not todo:
                return
            delay = PASS_DELAYS[min(pass_number, len(PASS_DELAYS)) - 1]
            if self._clock() + delay > deadline:
                self._echo(f"{len(todo)} resource(s) failed; the --max-wait of {self._max_wait} s is used up.\n")
                return
            self._echo(f"{len(todo)} resource(s) failed; retrying in {delay} s.\n")
            self._sleep(delay)
            pass_number += 1

    def _attempt(self, target: DeletionTarget) -> None:
        """Delete one resource, unless it is gone or already being deleted."""
        if not self._exists(target):
            self._echo("  Already gone.\n")
            target.state = DeletionState.GONE
            target.last_error = None
            self._note_instances(target)
            return
        if self._in_progress(target):
            self._echo("  Deletion already in progress.\n")
            target.state = DeletionState.IN_PROGRESS
            target.last_error = None
            self._note_instances(target)
            return
        self._echo("  Deleting ...")
        try:
            target.resource.delete()
        except IHSecretNotFound:
            self._echo("  Already gone.\n")
            target.state = DeletionState.GONE
            target.last_error = None
            return
        except (ClientError, BotoCoreError, IHAWSException, TimeoutError) as exc:
            target.state = DeletionState.FAILED
            target.last_error = self._error_message(exc)
            self._echo(f"  FAILED: {target.last_error}\n")
            return
        self._echo(f"  OK: {type(target.resource).__name__} deleted.\n")
        target.state = DeletionState.DELETED
        target.last_error = None
        self._note_instances(target)

    def _client(self, service: str) -> Any:
        """The session's client for *service*, created once."""
        if service not in self._clients:
            self._clients[service] = self._session.client(service)
        return self._clients[service]

    def _distribution_deletion_in_progress(self, distribution_id: str) -> bool:
        """
        Whether a CloudFront distribution is being deleted.  The API reference documents ``Deployed`` and
        ``InProgress`` as its statuses; a status that names a deletion is taken as one in progress.
        """
        status = self._client("cloudfront").get_distribution(Id=distribution_id)["Distribution"]["Status"]
        return "delet" in status.lower()

    @staticmethod
    def _error_message(exc: Exception) -> str:
        """The message to show for a failed ``delete()``: AWS's ``Error.Message`` for a ``ClientError``."""
        if isinstance(exc, ClientError):
            return exc.response.get("Error", {}).get("Message") or str(exc)
        return str(exc) or type(exc).__name__

    @staticmethod
    def _exists(target: DeletionTarget) -> bool:
        """Whether the resource exists; ``True`` when that can't be told, so that its ``delete()`` is tried."""
        try:
            return bool(target.resource.exists)
        except (ClientError, BotoCoreError, IHAWSException) as exc:
            LOG.debug("Can't tell whether %s exists: %s", target.arn, exc)
            return True
        except IndexError:
            LOG.debug("%s not found (empty API response): treating it as gone", target.arn)
            return False

    def _group_deletion_in_progress(self, arn: str) -> bool:
        """
        Whether an auto scaling group is being deleted: ``Status`` is set while ``DeleteAutoScalingGroup`` is in
        progress.  Keeps the group's instances, to wait for once the group is being deleted (see
        :meth:`_note_instances`).
        """
        name = arn.split("autoScalingGroupName/", 1)[-1]
        groups = self._client("autoscaling").describe_auto_scaling_groups(AutoScalingGroupNames=[name])
        in_progress = False
        instances: Set[str] = set()
        for group in groups.get("AutoScalingGroups", []):
            instances.update(instance["InstanceId"] for instance in group.get("Instances", []))
            in_progress = in_progress or bool(group.get("Status"))
        self._group_instances[arn] = instances
        return in_progress

    def _in_progress(self, target: DeletionTarget) -> bool:
        """
        Whether AWS is already deleting the resource, for the types whose deletion takes a while and can't be
        asked for again: an auto scaling group (its ``Status``), a CloudFront distribution, an RDS DB instance or
        cluster (status ``deleting``), and a secret scheduled for deletion when secrets aren't forced (a forced
        delete finishes a scheduled one).  ``False`` when that can't be told, e.g. when a secret's resource policy
        denies ``DescribeSecret``: then ``delete()`` is tried.
        """
        parsed = parse_arn(target.arn) or {}
        key = (parsed.get("service"), parsed.get("resource_type"))
        try:
            if key == ("autoscaling", "autoScalingGroup"):
                return self._group_deletion_in_progress(target.arn)
            if key == ("cloudfront", "distribution"):
                return self._distribution_deletion_in_progress(parsed["resource_id"])
            if isinstance(target.resource, OwnedSecret) and not target.resource.force:
                return target.resource.deletion_scheduled
            if isinstance(target.resource, (RDSInstanceWithProtectionCheck, RDSClusterWithProtectionCheck)):
                return target.resource.deleting
        except (ClientError, BotoCoreError) as exc:
            LOG.debug("Can't tell whether %s is being deleted: %s", target.arn, exc)
        return False

    def _note_instances(self, target: DeletionTarget) -> None:
        """
        Note the instances a resource's deletion terminates, for the wait: an EC2 instance that was terminated or
        found shutting down, the instances of an auto scaling group that was deleted or found being deleted.
        Called only then: the instances of a group whose ``delete()`` failed aren't terminating.
        """
        parsed = parse_arn(target.arn) or {}
        key = (parsed.get("service"), parsed.get("resource_type"))
        if key == ("ec2", "instance"):
            self._terminating.add(parsed["resource_id"])
        elif key == ("autoscaling", "autoScalingGroup"):
            self._terminating.update(self._group_instances.pop(target.arn, set()))

    def _run_pass(self, todo: List[DeletionTarget], deadline: float) -> None:
        """Try each resource of *todo* once, in order."""
        waited = False
        for idx, target in enumerate(todo, 1):
            if not waited and target.rank > EC2_INSTANCE_RANK and self._terminating:
                self._wait_for_instances(deadline)
                waited = True
            self._echo(f"[{idx}/{len(todo)}] {target.arn}")
            self._attempt(target)

    def _wait_for_instances(self, deadline: float) -> None:
        """
        Wait for the noted instances to terminate, then forget them.  If their state can't be read, keep them for
        the next pass.
        """
        self._echo(f"Waiting for {len(self._terminating)} instance(s) to terminate ...")
        try:
            left = InstanceTermination(self._client("ec2"), self._sleep, self._clock).wait(self._terminating, deadline)
        except (ClientError, BotoCoreError) as exc:
            # The resources that depend on the instances fail and are retried in the next pass.
            self._echo(f"  Can't check the instances' state, going on: {exc}\n")
            return
        if left:
            self._echo(f"  Not terminated within --max-wait: {', '.join(left)}\n")
        else:
            self._echo("  Terminated.\n")
        # Ones still not terminated aren't waited for again: the budget is used up.
        self._terminating = set()
