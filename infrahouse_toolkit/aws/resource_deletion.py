"""
Delete the resources ``ih-aws resources delete`` found, dependents first, in passes.

AWS refuses to delete a resource while another one still uses it: a target group
in use by a listener, a security group that an instance or a Lambda network
interface is in.  :class:`DeletionPlan` puts the resources in dependency order,
by the rank :data:`DELETE_ORDER` gives their service and type, and
:class:`ResourceDeleter` deletes them in that order.  It waits for the
instances it terminated to be ``terminated`` and the NAT gateways it deleted or
found ``deleting`` to be ``deleted`` before it goes on past them, and
retries what failed in further passes, until nothing is left to retry or the
time budget (``--max-wait``) is used up.  A failure that neither time nor the
run's own deletions can fix (:class:`FailureTriage`) is reported at once, with
its reason, and not retried.
"""

from dataclasses import dataclass
from enum import Enum
from logging import getLogger
from time import monotonic, sleep
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from infrahouse_core.aws.exceptions import (
    IHAWSException,
    IHCognitoUserPoolDeletionProtected,
    IHSecretNotFound,
    IHSecurityGroupInUse,
)
from infrahouse_core.aws.security_group import NetworkInterface

from infrahouse_toolkit.aws.exceptions import (
    IHDeletionProtected,
    IHSecretOwnerRoleDenied,
    IHSecretOwnerRoleError,
)
from infrahouse_toolkit.aws.owned_secret import OwnedSecret
from infrahouse_toolkit.aws.rds_deletion import (
    DELETING_STATUS,
    RDSClusterWithProtectionCheck,
    RDSInstanceWithProtectionCheck,
)
from infrahouse_toolkit.aws.resource_discovery import parse_arn
from infrahouse_toolkit.aws.resource_listing import NOT_CHECKED_NOTE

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
    # A user pool goes after the load balancer listeners that may authenticate with it.  Its custom domain is a
    # CloudFront distribution that holds an ACM certificate (the default rank), so it goes before that, and before its
    # IAM roles and KMS keys.  Its app clients and domains go with it.
    ("cognito-idp", "userpool"): 136,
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

# Resources ranked above this are deleted only after the NAT gateways are deleted.
NAT_GATEWAY_RANK = DELETE_ORDER[("ec2", "natgateway")]

# Seconds between passes: the first, the second, then the last one for every later pass.
PASS_DELAYS: Tuple[int, ...] = (15, 30, 60)

# Seconds between checks while waiting for instances to terminate; the instance_terminated waiter's delay.
TERMINATION_POLL_INTERVAL = 15

# Default --max-wait, in seconds.
DEFAULT_MAX_WAIT = 900

# Instance states other than terminated, for the instance-state-name filter.
_NOT_TERMINATED_STATES = ["pending", "running", "shutting-down", "stopping", "stopped"]

# NAT gateway states other than deleted (or failed), for the DescribeNatGateways state filter.
_NOT_DELETED_NAT_GATEWAY_STATES = ["pending", "available", "deleting"]

# The failures that neither time nor the run's own deletions can fix, with the reason the run reports.  A resource that
# fails with one is reported at once and not tried again.  An error goes here only when that is sure: any other error
# is retried until --max-wait, since a wrong "permanent" (a resource left that a later pass would have deleted) costs
# more than a wasted pass.  A security group held by network interfaces is decided by FailureTriage, from what holds
# it.
#
# Errors by the service of the resource's ARN and the error code.
PERMANENT_ERROR_CODES: Dict[Tuple[str, str], str] = {
    # What EC2 says for a VPC's default security group, which goes only with its VPC.  EC2 doesn't model its error
    # codes in botocore: this one is from the EC2 API reference.
    ("ec2", "CannotDelete"): "EC2 deletes it only with what it belongs to, as a VPC's default security group with "
    "its VPC",
}
# Errors by type: what the resource classes raise when their delete can't succeed.  Refusals that a batch call
# returns in a successful response aren't here, since a later pass may get past them: infrahouse-core's
# IHVPCEndpointDeletionRefused (a Gateway Load Balancer endpoint can be refused while routes to it exist; route tables
# go after VPC endpoints in DELETE_ORDER; EC2 doesn't model its codes, so none is known to be for good) and
# IHECSTaskDefinitionDeletionRefused (ECS doesn't model its failure reasons).
PERMANENT_ERROR_TYPES: Dict[type, str] = {
    IHDeletionProtected: "deletion protection is on, and this command never turns it off",
    IHCognitoUserPoolDeletionProtected: "deletion protection is on, and this command never turns it off",
    IHSecretOwnerRoleError: "the secret's owner role can't be assumed",
    IHSecretOwnerRoleDenied: "the secret's owner role is denied the delete too",
}

# How RDS describes the network interfaces of its DB instances.
RDS_INTERFACE_DESCRIPTION = "RDSNetworkInterface"

# Instance states in which an instance keeps its network interfaces until someone terminates it.
_LIVE_INSTANCE_STATES = ["pending", "running", "stopping", "stopped"]


class DeletionState(Enum):
    """Where a resource is in a deletion run."""

    TO_DELETE = "to delete"
    DELETED = "deleted"
    GONE = "already gone"
    IN_PROGRESS = "deletion in progress"
    FAILED = "failed"
    # Declined at the prompt.
    SKIPPED = "skipped"
    # No class to check or delete it with: it may already be deleted.
    NOT_CHECKED = "not checked"


@dataclass
class DeletionTarget:
    """
    A resource to delete.

    :param arn: The resource's ARN.
    :param tags: The resource's tags.
    :param resource: The infrahouse-core (or toolkit) object with ``exists`` and ``delete()``, ``None`` when no
        class is available for the ARN, or when discovery found it gone.
    :param state: Where the resource is in the run.
    :param last_error: The error of the last failed attempt.
    :param permanent_reason: Why its failure can't be fixed in this run, for a resource not tried again; ``None``
        while a later pass may succeed.
    """

    arn: str
    tags: Dict[str, str]
    resource: Optional[Any]
    state: DeletionState = DeletionState.TO_DELETE
    last_error: Optional[str] = None
    permanent_reason: Optional[str] = None

    @property
    def rank(self) -> int:
        """
        :return: The resource's rank in :data:`DELETE_ORDER`.
        """
        return DeletionPlan.rank(self.arn)


class DeletionPlan:
    """
    The resources to delete, in dependency order.

    A resource discovery found gone is already gone.  One no class is available for can be neither checked nor
    deleted: it is not checked, and may already be deleted (the Resource Groups Tagging API keeps returning some
    resources after they are gone).  Neither is to be deleted.

    :param found: The resources discovery found, as dicts with ``arn``, ``tags`` and ``exists`` keys.  A resource
        without ``exists`` is taken to exist.
    :param resource_factory: Returns the object to delete a resource with, from its ARN, or ``None``.  Not called
        for a resource found gone.
    """

    def __init__(self, found: Iterable[Dict], resource_factory: Callable[[str], Optional[Any]]):
        targets = []
        for item in found:
            if not item.get("exists", True):
                targets.append(
                    DeletionTarget(arn=item["arn"], tags=item["tags"], resource=None, state=DeletionState.GONE)
                )
                continue
            resource = resource_factory(item["arn"])
            target = DeletionTarget(arn=item["arn"], tags=item["tags"], resource=resource)
            if resource is None:
                target.state = DeletionState.NOT_CHECKED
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
    def gone(self) -> List[DeletionTarget]:
        """
        :return: The resources that are already gone, in deletion order.
        """
        return [t for t in self._targets if t.state is DeletionState.GONE]

    @property
    def not_checked(self) -> List[DeletionTarget]:
        """
        :return: The resources no class can check or delete, in deletion order.
        """
        return [t for t in self._targets if t.state is DeletionState.NOT_CHECKED]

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
        Ask about each resource to delete, in deletion order, before deleting any.

        A resource the answer isn't ``y`` / ``yes`` for is skipped.  The resources not to be deleted (already gone,
        not checked) aren't asked about.

        :param ask: Shows a prompt and returns the answer.
        :param echo: Prints a line.
        :return: ``False`` if the user quit (``q``): then nothing is to be deleted.
        """
        to_delete = self.to_delete
        for idx, target in enumerate(to_delete, 1):
            self._echo_target(echo, f"[{idx}/{len(to_delete)}]", target)
            response = ask("  Delete this resource? [y/n/q]").strip().lower()
            if response in ("q", "quit"):
                return False
            if response not in ("y", "yes"):
                target.state = DeletionState.SKIPPED
                echo("  Skipped.\n")
        return True

    def describe(self, echo: Callable[[str], None]) -> None:
        """
        Print the resources in the order they would be deleted, then the resources not checked.

        :param echo: Prints a line.
        """
        for idx, target in enumerate(self.to_delete, 1):
            self._echo_target(echo, f"{idx:>4}.", target)
            echo("")
        self._echo_not_checked(echo)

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
        Print the counts, then each resource left with its last error, then the resources not checked.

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
            f"skipped {counts[DeletionState.SKIPPED]}, "
            f"not checked {counts[DeletionState.NOT_CHECKED]}."
        )
        left = self.failed
        if left:
            echo(f"\nLeft ({len(left)}):")
            for target in left:
                echo(f"  {target.arn}")
                echo(f"    {target.last_error}")
                if target.permanent_reason:
                    echo(f"    Not retried: {target.permanent_reason}.")
        self._echo_not_checked(echo, lead="\n")

    def _echo_not_checked(self, echo: Callable[[str], None], lead: str = "") -> None:
        """
        Print the resources not checked, under their heading, saying they may already be deleted; nothing if there
        are none.  *lead* goes before the heading.
        """
        not_checked = self.not_checked
        if not not_checked:
            return
        echo(
            f"{lead}Not checked ({len(not_checked)}): no resource class to check whether they exist, or to delete them."
        )
        echo(NOT_CHECKED_NOTE)
        for target in not_checked:
            echo(f"  {target.arn}")

    @staticmethod
    def _echo_target(echo: Callable[[str], None], prefix: str, target: DeletionTarget) -> None:
        """Print a resource's ARN after *prefix*, then its tags."""
        echo(f"{prefix} {target.arn}")
        for key, value in sorted(target.tags.items()):
            echo(f"    {key}: {value}")


class FailureTriage:  # pylint: disable=too-few-public-methods
    """
    Tell a failure that neither time nor the run's own deletions can fix from one that a later pass may get past.

    A failure is permanent when its error is in :data:`PERMANENT_ERROR_TYPES` or :data:`PERMANENT_ERROR_CODES`, or
    when a security group is in use (``IHSecurityGroupInUse``) by a network interface whose owner the run won't
    remove, as told from the interface:

    - An RDS DB instance's interface, described ``RDSNetworkInterface``.  The interface doesn't name its instance,
      so the RDS instances whose VPC security groups include the group are looked up.  One holds the group for good
      when RDS isn't deleting it (status ``deleting``) and the run doesn't delete it: neither it nor its cluster is in
      the run, or its deletion there failed for good.
    - An instance's primary interface (device index 0, read with ``DescribeNetworkInterfaces``): it goes only with
      its instance.  The instance holds the group for good when the run didn't terminate it, doesn't delete it (or
      its termination failed for good) and its state is ``pending``, ``running``, ``stopping`` or ``stopped``.  A
      secondary interface, such as an ECS ``awsvpc`` task's on its container instance, goes when what attached it
      detaches it, and an interface the run deletes itself may still go: neither counts.  While the run has an
      auto scaling group it may still delete, the instances that group will terminate aren't all known: then no
      instance is taken to hold a group for good.

    Anything else is retried: a Lambda function's interfaces (AWS releases them in its own time, and one interface
    can serve several functions), an EFS mount target's, a load balancer's, a VPC endpoint's, an interface nothing
    recognisable owns or that is ``available``, a rule of another group, and anything a lookup fails for.

    :param targets: The resources of the run.
    :param terminated_instances: IDs of the instances the run terminated or found terminating.  The deleter adds to
        it as it goes.
    :param client: Returns the session's client for a service.
    """

    def __init__(self, targets: Iterable[DeletionTarget], terminated_instances: Set[str], client: Callable[[str], Any]):
        self._targets = list(targets)
        self._terminated_instances = terminated_instances
        self._client = client

    def permanent_reason(self, target: DeletionTarget, error: Exception) -> Optional[str]:
        """
        Why *target*'s failure can't be fixed in this run.

        :param target: The resource whose ``delete()`` failed.
        :param error: What ``delete()`` raised.
        :return: The reason, for the report; ``None`` if a later pass may succeed.
        """
        for error_type, reason in PERMANENT_ERROR_TYPES.items():
            if isinstance(error, error_type):
                return reason
        if isinstance(error, IHSecurityGroupInUse):
            return self._held_for_good(error)
        if isinstance(error, ClientError):
            service = (parse_arn(target.arn) or {}).get("service")
            return PERMANENT_ERROR_CODES.get((service, error.response.get("Error", {}).get("Code")))
        return None

    def _find(self, service: str, resource_type: str, resource_id: Optional[str]) -> Optional[DeletionTarget]:
        """The run's resource of that service, type and ID, or ``None``; ``None`` without an ID."""
        if resource_id is None:
            return None
        for target in self._targets:
            parsed = parse_arn(target.arn) or {}
            if (parsed.get("service"), parsed.get("resource_type"), parsed.get("resource_id")) == (
                service,
                resource_type,
                resource_id,
            ):
                return target
        return None

    def _held_by_instances(self, interfaces: Sequence[NetworkInterface]) -> List[str]:
        """
        :param interfaces: The interfaces in the group.
        :return: For each instance that holds the group for good, what holds it; empty if none does, or if that
            can't be told.
        """
        attached = [
            interface.network_interface_id
            for interface in interfaces
            if interface.instance_id
            and not self._may_remove("ec2", "network-interface", interface.network_interface_id)
        ]
        if not attached or self._may_remove_a_group():
            return []
        candidates = [
            instance_id
            for instance_id in self._primary_interface_instances(attached)
            if instance_id not in self._terminated_instances and not self._may_remove("ec2", "instance", instance_id)
        ]
        if not candidates:
            return []
        states: Dict[str, str] = {}
        try:
            paginator = self._client("ec2").get_paginator("describe_instances")
            for page in paginator.paginate(
                Filters=[
                    {"Name": "instance-id", "Values": candidates},
                    {"Name": "instance-state-name", "Values": _LIVE_INSTANCE_STATES},
                ]
            ):
                for reservation in page.get("Reservations", []):
                    for instance in reservation.get("Instances", []):
                        states[instance["InstanceId"]] = instance.get("State", {}).get("Name", "")
        except (ClientError, BotoCoreError) as exc:
            LOG.debug("Can't tell the state of instances %s: %s", ", ".join(candidates), exc)
            return []
        return [
            self._holder(f"instance {instance_id} ({states[instance_id]})", ("ec2", "instance", instance_id))
            for instance_id in sorted(states)
        ]

    def _held_by_rds(self, group_id: str) -> List[str]:
        """
        :return: For each RDS DB instance that holds the group for good, what holds it; empty if none does, or if
            that can't be told.
        """
        try:
            paginator = self._client("rds").get_paginator("describe_db_instances")
            holders = [
                instance
                for page in paginator.paginate()
                for instance in page.get("DBInstances", [])
                if any(group.get("VpcSecurityGroupId") == group_id for group in instance.get("VpcSecurityGroups", []))
            ]
        except (ClientError, BotoCoreError) as exc:
            LOG.debug("Can't tell which RDS DB instances use %s: %s", group_id, exc)
            return []
        held = []
        for instance in holders:
            instance_key = ("rds", "db", instance["DBInstanceIdentifier"])
            cluster_key = ("rds", "cluster", instance.get("DBClusterIdentifier"))
            status = instance.get("DBInstanceStatus", "")
            if status == DELETING_STATUS or self._may_remove(*instance_key) or self._may_remove(*cluster_key):
                continue
            held.append(self._holder(f"RDS DB instance {instance_key[2]} ({status})", instance_key, cluster_key))
        return held

    def _held_for_good(self, error: IHSecurityGroupInUse) -> Optional[str]:
        """Why a security group in use can't be deleted in this run, from what holds it; ``None`` if it may."""
        interfaces = error.network_interfaces
        held: List[str] = []
        if any(interface.description == RDS_INTERFACE_DESCRIPTION for interface in interfaces):
            held.extend(self._held_by_rds(error.group_id))
        held.extend(self._held_by_instances(interfaces))
        if not held:
            return None
        return f"the group is held by {'; '.join(held)}"

    def _holder(self, description: str, *keys: Tuple[str, str, Optional[str]]) -> str:
        """
        *description* of what holds a group for good, with why the run won't remove it: the run has it (under one
        of *keys*, as service, type and ID) and its deletion failed for good, or the run doesn't have it.
        """
        if any(self._find(*key) for key in keys):
            return f"{description}, whose deletion failed for good"
        return f"{description}, which this run doesn't delete"

    def _may_remove(self, service: str, resource_type: str, resource_id: Optional[str]) -> bool:
        """Whether the run has the resource and may still remove it: it isn't failed for good."""
        target = self._find(service, resource_type, resource_id)
        return target is not None and target.permanent_reason is None

    def _may_remove_a_group(self) -> bool:
        """Whether the run has an auto scaling group it may still delete, with instances it may terminate."""
        for target in self._targets:
            parsed = parse_arn(target.arn) or {}
            if (parsed.get("service"), parsed.get("resource_type")) == ("autoscaling", "autoScalingGroup"):
                if target.permanent_reason is None:
                    return True
        return False

    def _primary_interface_instances(self, interface_ids: List[str]) -> List[str]:
        """
        The instances whose primary interface (device index 0) is one of *interface_ids*, sorted.  Only a primary
        interface goes with its instance alone: a secondary one, such as an ECS ``awsvpc`` task's on its container
        instance, goes when what attached it detaches it.  Empty when the interfaces can't be described.
        """
        try:
            # A filter, unlike NetworkInterfaceIds, doesn't fail on an interface that is already gone.
            response = self._client("ec2").describe_network_interfaces(
                Filters=[{"Name": "network-interface-id", "Values": interface_ids}]
            )
        except (ClientError, BotoCoreError) as exc:
            LOG.debug("Can't describe network interfaces %s: %s", ", ".join(interface_ids), exc)
            return []
        instance_ids = set()
        for interface in response.get("NetworkInterfaces", []):
            attachment = interface.get("Attachment") or {}
            if attachment.get("DeviceIndex") == 0 and attachment.get("InstanceId"):
                instance_ids.add(attachment["InstanceId"])
        return sorted(instance_ids)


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


class NATGatewayDeletion:  # pylint: disable=too-few-public-methods
    """
    Wait for EC2 NAT gateways to be ``deleted``.

    :param ec2_client: EC2 client.
    :param sleeper: Sleeps the given number of seconds.
    :param clock: Returns monotonic time in seconds.
    """

    def __init__(self, ec2_client: Any, sleeper: Callable[[float], None], clock: Callable[[], float]):
        self._ec2_client = ec2_client
        self._sleep = sleeper
        self._clock = clock

    def wait(self, nat_gateway_ids: Iterable[str], deadline: float) -> List[str]:
        """
        Wait until the NAT gateways are deleted, or until *deadline*.

        A NAT gateway EC2 no longer knows counts as deleted.

        :param nat_gateway_ids: The NAT gateways.
        :param deadline: When to stop waiting, on the *clock*'s scale.
        :return: The NAT gateways not deleted yet, sorted; empty if all are.
        """
        waiting = sorted(set(nat_gateway_ids))
        while waiting:
            waiting = self._not_deleted(waiting)
            remaining = deadline - self._clock()
            if not waiting or remaining <= 0:
                break
            LOG.info("Waiting for %d NAT gateway(s) to be deleted: %s", len(waiting), ", ".join(waiting))
            self._sleep(min(TERMINATION_POLL_INTERVAL, remaining))
        return waiting

    def _not_deleted(self, nat_gateway_ids: List[str]) -> List[str]:
        """
        :return: Those of *nat_gateway_ids* that aren't deleted.  ``Filter``, unlike ``NatGatewayIds``, doesn't fail
            on a NAT gateway EC2 no longer knows.
        """
        found = set()
        paginator = self._ec2_client.get_paginator("describe_nat_gateways")
        for page in paginator.paginate(
            Filter=[
                {"Name": "nat-gateway-id", "Values": nat_gateway_ids},
                {"Name": "state", "Values": _NOT_DELETED_NAT_GATEWAY_STATES},
            ]
        ):
            for gateway in page.get("NatGateways", []):
                found.add(gateway["NatGatewayId"])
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
    volumes, network interfaces and security groups.  Before going on past the NAT gateways, it waits until the NAT
    gateways it deleted or found ``deleting`` are ``deleted``: until then they hold their elastic IPs and network
    interfaces.

    A failure that neither time nor the run's own deletions can fix (see :class:`FailureTriage`: a VPC's default
    security group, deletion protection, a secret's owner role that can't delete it, a security group held by
    something the run doesn't delete) is reported at once, with its reason, and not tried again.

    Passes go on while a resource has failed and can be retried, and stop when none is left to retry or when the
    next pass would start after *max_wait* seconds from the start: *max_wait* alone bounds the retries, so a
    resource that is slow to become deletable (a security group whose Lambda network interfaces are still being
    released, or that an RDS instance being deleted holds) gets all of it.
    Waiting for instances counts against *max_wait* too.  Waits inside a resource's own
    ``delete()``, such as a CloudFront distribution's deployment or an EMR Serverless application's stop, don't.
    infrahouse-core bounds those itself, with deadlines on ``time.monotonic()`` (1.11 and later), which hold in any
    thread and while an AWS call is in flight.  An EMR Serverless
    application that is being created, starting or stopping can't be deleted yet: its ``delete()`` fails with a
    ``ValidationException``, and the passes retry it.  A root volume whose instance is still
    ``shutting-down`` (one this run didn't terminate, or one its wait gave up on) fails, without waiting, and is
    retried by the passes, within *max_wait*.

    :param session: Session for the lookups the deleter makes itself: auto scaling groups, CloudFront
        distributions, instance states, and what holds a security group (instances, RDS DB instances).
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
        # Every instance noted as terminating in the run, also after the wait: FailureTriage looks them up.
        self._terminated: Set[str] = set()
        # Instances of the auto scaling groups described before their delete(), by group ARN.
        self._group_instances: Dict[str, Set[str]] = {}
        self._deleting_nat_gateways: Set[str] = set()

    def delete(self, targets: List[DeletionTarget]) -> None:
        """
        Delete *targets*, setting each one's ``state`` and ``last_error``.

        :param targets: The resources to delete, in deletion order (:attr:`DeletionPlan.to_delete`).
        """
        deadline = self._clock() + self._max_wait
        triage = FailureTriage(targets, self._terminated, self._client)
        todo = list(targets)
        pass_number = 1
        while todo:
            if pass_number > 1:
                self._echo(f"Pass {pass_number}: retrying {len(todo)} resource(s).\n")
            self._run_pass(todo, deadline, triage)
            todo = [t for t in todo if t.state is DeletionState.FAILED and t.permanent_reason is None]
            if not todo:
                permanent = [t for t in targets if t.state is DeletionState.FAILED]
                if permanent:
                    self._echo(f"{len(permanent)} resource(s) failed for good; nothing is left to retry.\n")
                return
            delay = PASS_DELAYS[min(pass_number, len(PASS_DELAYS)) - 1]
            if self._clock() + delay > deadline:
                self._echo(f"{len(todo)} resource(s) failed; the --max-wait of {self._max_wait} s is used up.\n")
                return
            self._echo(f"{len(todo)} resource(s) failed; retrying in {delay} s.\n")
            self._sleep(delay)
            pass_number += 1

    def _attempt(self, target: DeletionTarget, triage: FailureTriage) -> None:
        """Delete one resource, unless it is gone or already being deleted; *triage* tells a failure for good."""
        if not self._exists(target):
            parsed = parse_arn(target.arn) or {}
            if (parsed.get("service"), parsed.get("resource_type")) == ("ec2", "natgateway") and self._in_progress(
                target
            ):
                self._echo("  Deletion already in progress.\n")
                target.state = DeletionState.IN_PROGRESS
                target.last_error = None
                self._note_nat_gateways(target)
                return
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
            self._note_nat_gateways(target)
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
            target.permanent_reason = triage.permanent_reason(target, exc)
            if target.permanent_reason:
                self._echo(f"  FAILED: {target.last_error}")
                self._echo(f"  Not retried: {target.permanent_reason}.\n")
            else:
                self._echo(f"  FAILED: {target.last_error}\n")
            return
        self._echo(f"  OK: {type(target.resource).__name__} deleted.\n")
        target.state = DeletionState.DELETED
        target.last_error = None
        self._note_instances(target)
        self._note_nat_gateways(target)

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
            if key == ("ec2", "natgateway"):
                return self._nat_gateway_deletion_in_progress(parsed["resource_id"])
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
        self._terminated.update(self._terminating)

    def _nat_gateway_deletion_in_progress(self, nat_gateway_id: str) -> bool:
        """Whether an EC2 NAT gateway is in the ``deleting`` state."""
        response = self._client("ec2").describe_nat_gateways(
            Filter=[{"Name": "nat-gateway-id", "Values": [nat_gateway_id]}]
        )
        return any(gw.get("State") == DELETING_STATUS for gw in response.get("NatGateways", []))

    def _note_nat_gateways(self, target: DeletionTarget) -> None:
        """Note a NAT gateway that was deleted or found ``deleting``, for the wait before its dependents."""
        parsed = parse_arn(target.arn) or {}
        if (parsed.get("service"), parsed.get("resource_type")) == ("ec2", "natgateway"):
            self._deleting_nat_gateways.add(parsed["resource_id"])

    def _run_pass(self, todo: List[DeletionTarget], deadline: float, triage: FailureTriage) -> None:
        """Try each resource of *todo* once, in order."""
        waited_instances = False
        waited_nat_gateways = False
        for idx, target in enumerate(todo, 1):
            if not waited_instances and target.rank > EC2_INSTANCE_RANK and self._terminating:
                self._wait_for_instances(deadline)
                waited_instances = True
            if not waited_nat_gateways and target.rank > NAT_GATEWAY_RANK and self._deleting_nat_gateways:
                self._wait_for_nat_gateways(deadline)
                waited_nat_gateways = True
            self._echo(f"[{idx}/{len(todo)}] {target.arn}")
            self._attempt(target, triage)

    def _wait_for_nat_gateways(self, deadline: float) -> None:
        """
        Wait for the noted NAT gateways to be deleted, then forget them.  If their state can't be read, keep them
        for the next pass.
        """
        self._echo(f"Waiting for {len(self._deleting_nat_gateways)} NAT gateway(s) to be deleted ...")
        try:
            left = NATGatewayDeletion(self._client("ec2"), self._sleep, self._clock).wait(
                self._deleting_nat_gateways, deadline
            )
        except (ClientError, BotoCoreError) as exc:
            # The resources that depend on the NAT gateways fail and are retried in the next pass.
            self._echo(f"  Can't check the NAT gateways' state, going on: {exc}\n")
            return
        if left:
            self._echo(f"  Not deleted within --max-wait: {', '.join(left)}\n")
        else:
            self._echo("  Deleted.\n")
        # Ones still not deleted aren't waited for again: the budget is used up.
        self._deleting_nat_gateways = set()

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
