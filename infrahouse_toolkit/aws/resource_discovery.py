"""
AWS resource discovery via the Resource Groups Tagging API.

The Tagging API misses some resources: IAM roles at times, and auto scaling
groups always.  Those are searched for directly, with the IAM and the Auto
Scaling APIs.

Uses `infrahouse-core <https://pypi.org/project/infrahouse-core/>`_ resource
classes for existence checks (``resource.exists``) and deletion
(``resource.delete()``).  This module is thin orchestration — service-specific
logic lives in infrahouse-core.
"""

import json
import re
from logging import getLogger
from typing import Any, Callable, Dict, List, Optional

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from infrahouse_core.aws import (
    ASG,
    VPC,
    ACMCertificate,
    CloudFrontCachePolicy,
    CloudFrontDistribution,
    CloudFrontFunction,
    CloudFrontResponseHeadersPolicy,
    CloudWatchAlarm,
    CloudWatchLogGroup,
    DynamoDBTable,
    EC2Instance,
    EFSFileSystem,
    ElasticIP,
    ELBListener,
    ELBListenerRule,
    ELBLoadBalancer,
    ELBTargetGroup,
    EMRServerlessApplication,
    EventBridgeRule,
    IAMInstanceProfile,
    IAMPolicy,
    IAMRole,
    InternetGateway,
    KMSKey,
    LambdaFunction,
    NATGateway,
    RDSDBSubnetGroup,
    RouteTable,
    S3Bucket,
    SecurityGroup,
    SNSTopic,
    SQSQueue,
    Subnet,
    VPCEndpoint,
    VPCFlowLog,
    Zone,
)
from tabulate import tabulate

from infrahouse_toolkit.aws.client_config import AWSClientConfig
from infrahouse_toolkit.aws.ebs_volume import EBSVolume
from infrahouse_toolkit.aws.owned_secret import OWNER_TAG, OwnedSecret
from infrahouse_toolkit.aws.rds_deletion import (
    RDSClusterWithProtectionCheck,
    RDSInstanceWithProtectionCheck,
)

LOG = getLogger(__name__)

# ---------------------------------------------------------------------------
# ARN parsing
# ---------------------------------------------------------------------------


def parse_arn(arn: str) -> Optional[Dict[str, Optional[str]]]:
    """
    Parse an ARN into its components.

    ARN format: ``arn:partition:service:region:account-id:resource-type/resource-id``
    or: ``arn:partition:service:region:account-id:resource-type:resource-id``
    or, as EMR Serverless writes it, with a leading slash:
    ``arn:partition:service:region:account-id:/resource-type/resource-id``.

    The type is what comes before the first colon or slash, whichever is
    first, and the ID is the rest.  A resource part that starts with a slash
    is read after that slash: ``/applications/00g8l7unu75opr09`` is type
    ``applications``, ID ``00g8l7unu75opr09``.

    :param arn: Amazon Resource Name string.
    :return: Dictionary with keys ``partition``, ``service``, ``region``,
        ``account``, ``resource``, ``resource_type``, and ``resource_id``.
        Returns ``None`` when the ARN cannot be parsed.
    """
    pattern = r"^arn:(?P<partition>[^:]+):(?P<service>[^:]+):(?P<region>[^:]*):(?P<account>[^:]*):(?P<resource>.+)$"
    match = re.match(pattern, arn)
    if not match:
        return None

    result = match.groupdict()

    resource = result["resource"]
    if resource.startswith("/"):
        result["resource_type"], _, result["resource_id"] = resource[1:].partition("/")
        return result

    colon_pos = resource.find(":")
    slash_pos = resource.find("/")

    if colon_pos != -1 and (slash_pos == -1 or colon_pos < slash_pos):
        parts = resource.split(":", 1)
        result["resource_type"] = parts[0]
        result["resource_id"] = parts[1]
    elif slash_pos != -1:
        parts = resource.split("/", 1)
        result["resource_type"] = parts[0]
        result["resource_id"] = parts[1]
    else:
        result["resource_type"] = None
        result["resource_id"] = resource

    return result


# ---------------------------------------------------------------------------
# Lightweight resource wrappers (too simple for infrahouse-core)
# ---------------------------------------------------------------------------


class LaunchTemplate:
    """Minimal wrapper for EC2 launch templates."""

    def __init__(self, template_id: str, region: str = None, session: boto3.Session = None):
        self._template_id = template_id
        self._region = region
        self._session = session
        self._client_instance = None

    @property
    def _client(self):
        """Lazy-initialise the EC2 client."""
        if self._client_instance is None:
            self._client_instance = AWSClientConfig.client("ec2", self._session, self._region)
        return self._client_instance

    @property
    def exists(self) -> bool:
        """Return ``True`` if the launch template still exists."""
        try:
            resp = self._client.describe_launch_templates(LaunchTemplateIds=[self._template_id])
            return bool(resp.get("LaunchTemplates"))
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "InvalidLaunchTemplateId.NotFound":
                return False
            raise

    def delete(self) -> None:
        """Delete the launch template."""
        self._client.delete_launch_template(LaunchTemplateId=self._template_id)


class KeyPair:
    """Minimal wrapper for EC2 key pairs."""

    def __init__(self, key_pair_id: str, region: str = None, session: boto3.Session = None):
        self._key_pair_id = key_pair_id
        self._region = region
        self._session = session
        self._client_instance = None

    @property
    def _client(self):
        """Lazy-initialise the EC2 client."""
        if self._client_instance is None:
            self._client_instance = AWSClientConfig.client("ec2", self._session, self._region)
        return self._client_instance

    @property
    def exists(self) -> bool:
        """Return ``True`` if the key pair still exists."""
        try:
            resp = self._client.describe_key_pairs(KeyPairIds=[self._key_pair_id])
            return bool(resp.get("KeyPairs"))
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "InvalidKeyPair.NotFound":
                return False
            raise

    def delete(self) -> None:
        """Delete the key pair."""
        self._client.delete_key_pair(KeyPairId=self._key_pair_id)


class NetworkInterface:
    """Minimal wrapper for EC2 network interfaces.

    Supports existence checks and deletion with automatic force-detach
    when the ENI is still attached.
    """

    def __init__(self, eni_id: str, region: str = None, session: boto3.Session = None):
        self._eni_id = eni_id
        self._region = region
        self._session = session
        self._client_instance = None

    @property
    def _client(self):
        """Lazy-initialise the EC2 client."""
        if self._client_instance is None:
            self._client_instance = AWSClientConfig.client("ec2", self._session, self._region)
        return self._client_instance

    def _describe(self) -> Optional[Dict]:
        """Return the ENI description dict or ``None`` if not found."""
        try:
            resp = self._client.describe_network_interfaces(NetworkInterfaceIds=[self._eni_id])
            interfaces = resp.get("NetworkInterfaces", [])
            return interfaces[0] if interfaces else None
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "InvalidNetworkInterfaceID.NotFound":
                return None
            raise

    @property
    def exists(self) -> bool:
        """Return ``True`` if the network interface still exists."""
        return self._describe() is not None

    def delete(self) -> None:
        """Detach (if attached) and delete the network interface."""
        info = self._describe()
        if info is None:
            return
        attachment = info.get("Attachment")
        if attachment and info.get("Status") == "in-use":
            self._client.detach_network_interface(
                AttachmentId=attachment["AttachmentId"],
                Force=True,
            )
            LOG.info("Detached %s (attachment %s)", self._eni_id, attachment["AttachmentId"])
            waiter = self._client.get_waiter("network_interface_available")
            waiter.wait(NetworkInterfaceIds=[self._eni_id])
        self._client.delete_network_interface(NetworkInterfaceId=self._eni_id)


class SecurityGroupRule:
    """Minimal wrapper for EC2 security group rules."""

    def __init__(self, rule_id: str, region: str = None, session: boto3.Session = None):
        self._rule_id = rule_id
        self._region = region
        self._session = session
        self._client_instance = None

    @property
    def _client(self):
        """Lazy-initialise the EC2 client."""
        if self._client_instance is None:
            self._client_instance = AWSClientConfig.client("ec2", self._session, self._region)
        return self._client_instance

    def _describe(self) -> Optional[Dict]:
        """Return the rule description dict or ``None`` if not found."""
        try:
            resp = self._client.describe_security_group_rules(SecurityGroupRuleIds=[self._rule_id])
            rules = resp.get("SecurityGroupRules", [])
            return rules[0] if rules else None
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "InvalidSecurityGroupRuleId.NotFound":
                return None
            raise

    @property
    def exists(self) -> bool:
        """Return ``True`` if the security group rule still exists."""
        return self._describe() is not None

    def delete(self) -> None:
        """Delete the security group rule."""
        info = self._describe()
        if info is None:
            return
        group_id = info["GroupId"]
        if info.get("IsEgress"):
            self._client.revoke_security_group_egress(
                GroupId=group_id,
                SecurityGroupRuleIds=[self._rule_id],
            )
        else:
            self._client.revoke_security_group_ingress(
                GroupId=group_id,
                SecurityGroupRuleIds=[self._rule_id],
            )


class ECSCapacityProvider:
    """Minimal wrapper for ECS capacity providers."""

    def __init__(self, name: str, region: str = None, session: boto3.Session = None):
        self._name = name
        self._region = region
        self._session = session
        self._client_instance = None

    @property
    def _client(self):
        """Lazy-initialise the ECS client."""
        if self._client_instance is None:
            self._client_instance = AWSClientConfig.client("ecs", self._session, self._region)
        return self._client_instance

    @property
    def exists(self) -> bool:
        """Return ``True`` if the capacity provider is ACTIVE."""
        try:
            resp = self._client.describe_capacity_providers(capacityProviders=[self._name])
            for cp in resp.get("capacityProviders", []):
                if cp["status"] == "ACTIVE":
                    return True
            return False
        except ClientError:
            return False

    def delete(self) -> None:
        """Delete the capacity provider."""
        self._client.delete_capacity_provider(capacityProvider=self._name)


class ECSCluster:
    """Minimal wrapper for ECS clusters."""

    def __init__(self, cluster_name: str, region: str = None, session: boto3.Session = None):
        self._cluster_name = cluster_name
        self._region = region
        self._session = session
        self._client_instance = None

    @property
    def _client(self):
        """Lazy-initialise the ECS client."""
        if self._client_instance is None:
            self._client_instance = AWSClientConfig.client("ecs", self._session, self._region)
        return self._client_instance

    @property
    def exists(self) -> bool:
        """Return ``True`` if the cluster is ACTIVE."""
        try:
            resp = self._client.describe_clusters(clusters=[self._cluster_name])
            for cluster in resp.get("clusters", []):
                if cluster["status"] == "ACTIVE":
                    return True
            return False
        except ClientError:
            return False

    def delete(self) -> None:
        """Delete the cluster."""
        self._client.delete_cluster(cluster=self._cluster_name)


class ECSService:
    """Minimal wrapper for ECS services.

    Deletion sets ``desiredCount`` to 0, then deletes the service with
    ``force=True`` to remove it even when tasks are still running.
    """

    def __init__(self, cluster: str, service_name: str, region: str = None, session: boto3.Session = None):
        self._cluster = cluster
        self._service_name = service_name
        self._region = region
        self._session = session
        self._client_instance = None

    @property
    def _client(self):
        """Lazy-initialise the ECS client."""
        if self._client_instance is None:
            self._client_instance = AWSClientConfig.client("ecs", self._session, self._region)
        return self._client_instance

    @property
    def exists(self) -> bool:
        """Return ``True`` if the service is ACTIVE or DRAINING."""
        try:
            resp = self._client.describe_services(cluster=self._cluster, services=[self._service_name])
            for svc in resp.get("services", []):
                if svc["status"] in ("ACTIVE", "DRAINING"):
                    return True
            return False
        except ClientError:
            return False

    def delete(self) -> None:
        """Scale to zero and force-delete the service."""
        try:
            self._client.update_service(
                cluster=self._cluster,
                service=self._service_name,
                desiredCount=0,
            )
        except ClientError:
            pass  # Service may already be draining or inactive.
        self._client.delete_service(
            cluster=self._cluster,
            service=self._service_name,
            force=True,
        )


class ECSTaskDefinition:
    """Minimal wrapper for ECS task definitions.

    Deletion is a two-step process: deregister (ACTIVE -> INACTIVE),
    then ``delete_task_definitions`` to permanently remove.  No
    dependency teardown needed, so a full infrahouse-core class would
    be overkill.
    """

    def __init__(self, arn: str, region: str = None, session: boto3.Session = None):
        self._arn = arn
        self._region = region
        self._session = session
        self._client_instance = None

    @property
    def _client(self):
        """Lazy-initialise the ECS client (mirrors infrahouse-core pattern)."""
        if self._client_instance is None:
            self._client_instance = AWSClientConfig.client("ecs", self._session, self._region)
        return self._client_instance

    @property
    def exists(self) -> bool:
        """Return ``True`` if the task definition is ACTIVE or INACTIVE.

        Both ACTIVE and INACTIVE revisions still exist in AWS and appear
        in the Resource Groups Tagging API.  We must report INACTIVE ones
        as existing — otherwise they become invisible to the delete command.

        Revisions in ``DELETE_IN_PROGRESS`` state are treated as gone
        because the deletion has already been requested.
        """
        try:
            resp = self._client.describe_task_definition(taskDefinition=self._arn)
            return resp["taskDefinition"]["status"] != "DELETE_IN_PROGRESS"
        except ClientError:
            return False

    def delete(self) -> None:
        """Deregister and then permanently delete the task definition.

        AWS requires deregistration (ACTIVE -> INACTIVE) before a task
        definition can be deleted.  Already-INACTIVE revisions skip
        straight to deletion.
        """
        try:
            self._client.deregister_task_definition(taskDefinition=self._arn)
        except ClientError:
            pass  # Already INACTIVE — proceed to delete.
        self._client.delete_task_definitions(taskDefinitions=[self._arn])


class SecurityGroupWithLambdaCleanup(SecurityGroup):
    """
    A :class:`~infrahouse_core.aws.SecurityGroup` whose plain ``delete()``, as
    ``ih-aws resources delete`` calls it, removes the network interfaces that
    deleted Lambda functions left behind, and tries once more.  ``in-use``
    interfaces are never touched.  A group still in use raises
    :class:`~infrahouse_core.aws.exceptions.IHSecurityGroupInUse`, a
    ``ClientError`` whose ``Error.Message`` names what holds the group.
    """

    def delete(self, *, remove_orphaned_lambda_enis: bool = True) -> None:
        """
        Delete the security group, removing orphaned Lambda network interfaces if they keep it in use.

        :param remove_orphaned_lambda_enis: Delete the Lambda leftovers that keep the group in use.
        :raises IHSecurityGroupInUse: If the group is still in use.
        :raises ClientError: For other AWS API errors.
        """
        super().delete(remove_orphaned_lambda_enis=remove_orphaned_lambda_enis)


# ---------------------------------------------------------------------------
# ARN → infrahouse-core resource class mapping
# ---------------------------------------------------------------------------


def resource_for_arn(  # pylint: disable=too-many-arguments
    arn: str,
    region: str = None,
    role_arn: str = None,
    session: boto3.Session = None,
    tags: Optional[Dict[str, str]] = None,
    force_secrets: bool = True,
):  # pylint: disable=too-many-return-statements,too-many-branches,too-many-statements
    """
    Instantiate an ``infrahouse-core`` resource class for the given ARN.

    :param arn: Amazon Resource Name.
    :param region: AWS region override (uses the ARN region when ``None``).
    :param role_arn: IAM role ARN for cross-account access.
    :param session: Authenticated boto3 session.  When provided the resource
        class uses this session for all API calls (e.g. inheriting
        ``--aws-profile`` credentials).
    :param tags: The resource's tags, as discovery found them.  A secret's
        ``owner`` tag is the role :class:`OwnedSecret` retries a delete as
        when the secret's resource policy denies it.
    :param force_secrets: Whether a secret's ``delete()`` deletes it without
        a recovery window (``ForceDeleteWithoutRecovery``).
    :return: An infrahouse-core resource instance with ``exists`` / ``delete()``
        interface, or ``None`` when no matching class is available.
    """
    parsed = parse_arn(arn)
    if not parsed:
        return None

    service = parsed["service"]
    resource_type = parsed["resource_type"]
    resource_id = parsed["resource_id"]
    arn_region = region or parsed["region"] or None
    account = parsed["account"]

    # EC2 resources
    if service == "ec2":
        if resource_type == "instance":
            return EC2Instance(instance_id=resource_id, region=arn_region, role_arn=role_arn, session=session)
        if resource_type == "security-group":
            return SecurityGroupWithLambdaCleanup(resource_id, region=arn_region, role_arn=role_arn, session=session)
        if resource_type == "natgateway":
            return NATGateway(resource_id, region=arn_region, role_arn=role_arn, session=session)
        if resource_type == "network-interface":
            return NetworkInterface(resource_id, region=arn_region, session=session)
        if resource_type == "security-group-rule":
            return SecurityGroupRule(resource_id, region=arn_region, session=session)
        if resource_type == "volume":
            return EBSVolume(resource_id, region=arn_region, session=session)
        if resource_type == "key-pair":
            return KeyPair(resource_id, region=arn_region, session=session)
        if resource_type == "launch-template":
            return LaunchTemplate(resource_id, region=arn_region, session=session)
        # A VPC and what is in it.  A VPC's default security group, main route table and default network ACL go with
        # the VPC: find_resources_by_tags() leaves them out.
        if resource_type == "vpc":
            return VPC(resource_id, region=arn_region, role_arn=role_arn, session=session)
        if resource_type == "subnet":
            return Subnet(resource_id, region=arn_region, role_arn=role_arn, session=session)
        if resource_type == "route-table":
            return RouteTable(resource_id, region=arn_region, role_arn=role_arn, session=session)
        if resource_type == "internet-gateway":
            # delete() detaches the gateway from its VPC first.
            return InternetGateway(resource_id, region=arn_region, role_arn=role_arn, session=session)
        if resource_type == "elastic-ip":
            # The ID is the allocation ID, eipalloc-...
            return ElasticIP(resource_id, region=arn_region, role_arn=role_arn, session=session)
        if resource_type == "vpc-endpoint":
            return VPCEndpoint(resource_id, region=arn_region, role_arn=role_arn, session=session)
        if resource_type == "vpc-flow-log":
            return VPCFlowLog(resource_id, region=arn_region, role_arn=role_arn, session=session)
        return None

    # IAM (global — no region)
    if service == "iam":
        if resource_type == "role":
            return IAMRole(resource_id, role_arn=role_arn, session=session)
        if resource_type == "policy":
            return IAMPolicy(arn, role_arn=role_arn, session=session)
        if resource_type == "instance-profile":
            return IAMInstanceProfile(resource_id, role_arn=role_arn, session=session)
        return None

    # S3 (global — no region in ARN)
    if service == "s3":
        return S3Bucket(resource_id, role_arn=role_arn, session=session)

    # ELB (ARN-identified)
    if service == "elasticloadbalancing":
        if resource_type == "loadbalancer":
            return ELBLoadBalancer(arn, region=arn_region, role_arn=role_arn, session=session)
        if resource_type == "targetgroup":
            return ELBTargetGroup(arn, region=arn_region, role_arn=role_arn, session=session)
        if resource_type == "listener":
            return ELBListener(arn, region=arn_region, role_arn=role_arn, session=session)
        if resource_type == "listener-rule":
            return ELBListenerRule(arn, region=arn_region, role_arn=role_arn, session=session)
        return None

    # RDS.  The ARN is ``...:db:<id>``, ``...:cluster:<id>`` or ``...:subgrp:<name>``.  An instance and a cluster
    # are deleted without a final snapshot, and not while their deletion protection is on.
    if service == "rds":
        if resource_type == "db":
            return RDSInstanceWithProtectionCheck(resource_id, region=arn_region, role_arn=role_arn, session=session)
        if resource_type == "cluster":
            return RDSClusterWithProtectionCheck(resource_id, region=arn_region, role_arn=role_arn, session=session)
        if resource_type == "subgrp":
            return RDSDBSubnetGroup(resource_id, region=arn_region, role_arn=role_arn, session=session)
        return None

    # EFS
    if service == "elasticfilesystem" and resource_type == "file-system":
        return EFSFileSystem(resource_id, region=arn_region, role_arn=role_arn, session=session)

    # KMS (keys only; an alias is not a key)
    if service == "kms" and resource_type == "key":
        return KMSKey(resource_id, region=arn_region, role_arn=role_arn, session=session)

    # CloudWatch alarms.  The ARN is ``...:alarm:<name>``, and the name may itself contain
    # colons and slashes: parse_arn splits at the first colon only, so resource_id is the whole name.
    if service == "cloudwatch" and resource_type == "alarm":
        return CloudWatchAlarm(resource_id, region=arn_region, role_arn=role_arn, session=session)

    # Lambda
    if service == "lambda" and resource_type == "function":
        return LambdaFunction(resource_id, region=arn_region, role_arn=role_arn, session=session)

    # EMR Serverless.  The ARN is ``.../applications/<id>``; a job run's (``.../applications/<id>/jobruns/<id>``)
    # goes with its application.
    if service == "emr-serverless" and resource_type == "applications":
        if "/" in resource_id:
            return None
        return EMRServerlessApplication(resource_id, region=arn_region, role_arn=role_arn, session=session)

    # DynamoDB
    if service == "dynamodb" and resource_type == "table":
        return DynamoDBTable(resource_id, region=arn_region, role_arn=role_arn, session=session)

    # Secrets Manager
    if service == "secretsmanager" and resource_type == "secret":
        return OwnedSecret(
            arn,
            region=arn_region,
            role_arn=role_arn,
            session=session,
            owner=(tags or {}).get(OWNER_TAG),
            force=force_secrets,
        )

    # CloudWatch Logs
    if service == "logs" and resource_type == "log-group":
        return CloudWatchLogGroup(resource_id, region=arn_region, role_arn=role_arn, session=session)

    # EventBridge
    if service == "events" and resource_type == "rule":
        return EventBridgeRule(resource_id, region=arn_region, role_arn=role_arn, session=session)

    # SNS (ARN-identified)
    if service == "sns":
        return SNSTopic(arn, region=arn_region, role_arn=role_arn, session=session)

    # SQS (URL-identified — derive from ARN)
    if service == "sqs":
        queue_url = f"https://sqs.{arn_region}.amazonaws.com/{account}/{resource_id}"
        return SQSQueue(queue_url, region=arn_region, role_arn=role_arn, session=session)

    # Auto Scaling.  The resource ID is ``<uuid>:autoScalingGroupName/<name>``; ASG takes the name.
    if service == "autoscaling" and resource_type == "autoScalingGroup":
        asg_name = resource_id.split("autoScalingGroupName/", 1)[-1]
        return ASG(asg_name, region=arn_region, role_arn=role_arn, session=session)

    # CloudFront (global — no region in ARN)
    if service == "cloudfront":
        if resource_type == "distribution":
            return CloudFrontDistribution(resource_id, role_arn=role_arn, session=session)
        if resource_type == "cache-policy":
            return CloudFrontCachePolicy(resource_id, role_arn=role_arn, session=session)
        if resource_type == "function":
            return CloudFrontFunction(resource_id, role_arn=role_arn, session=session)
        if resource_type == "response-headers-policy":
            return CloudFrontResponseHeadersPolicy(resource_id, role_arn=role_arn, session=session)
        return None

    # ACM
    if service == "acm" and resource_type == "certificate":
        return ACMCertificate(arn, region=arn_region, role_arn=role_arn, session=session)

    # Route 53 (global)
    if service == "route53" and resource_type == "hostedzone":
        return Zone(zone_id=resource_id, role_arn=role_arn, session=session)

    # ECS
    if service == "ecs":
        if resource_type == "task-definition":
            return ECSTaskDefinition(arn, region=arn_region, session=session)
        if resource_type == "service":
            # resource_id is "cluster-name/service-name"
            parts = resource_id.split("/", 1)
            if len(parts) == 2:
                return ECSService(cluster=parts[0], service_name=parts[1], region=arn_region, session=session)
        if resource_type == "cluster":
            return ECSCluster(cluster_name=resource_id, region=arn_region, session=session)
        if resource_type == "capacity-provider":
            return ECSCapacityProvider(name=resource_id, region=arn_region, session=session)
        return None

    return None


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def find_iam_roles_by_tag(session: boto3.Session, tag_key: str, tag_value: Optional[str] = None) -> List[Dict]:
    """
    Find IAM roles matching a tag using the direct IAM API.

    The Resource Groups Tagging API sometimes misses IAM roles, so this
    function provides a fallback by enumerating all roles and checking
    their tags.

    :param session: Authenticated boto3 session.
    :param tag_key: Tag key to search for.
    :param tag_value: Tag value to match.  When ``None``, matches any
        role that has *tag_key* regardless of value.
    :return: List of dicts with ``arn``, ``tags``, and ``exists`` keys.
    """
    client = session.client("iam")
    roles: List[Dict] = []

    for page in client.get_paginator("list_roles").paginate():
        for role in page.get("Roles", []):
            try:
                tag_response = client.list_role_tags(RoleName=role["RoleName"])
                role_tags = {t["Key"]: t["Value"] for t in tag_response.get("Tags", [])}
                if tag_value is None:
                    match = tag_key in role_tags
                else:
                    match = role_tags.get(tag_key) == tag_value
                if match:
                    roles.append({"arn": role["Arn"], "tags": role_tags, "exists": True})
            except ClientError:
                continue
    return roles


class AutoScalingGroupFinder:  # pylint: disable=too-few-public-methods
    """
    Find auto scaling groups by tags with the Auto Scaling API, which the
    Resource Groups Tagging API doesn't return.

    :param session: Authenticated boto3 session.  Its region is searched.
    """

    def __init__(self, session: boto3.Session):
        self._session = session

    def find(self, tag_filters: List[Dict]) -> List[Dict]:
        """
        Return the auto scaling groups that match all *tag_filters*.

        The filters go to ``describe_auto_scaling_groups`` as server-side
        ``Filters``, and are checked again on each group: the values of one
        server-side filter are ORed, see :meth:`_api_filters`.

        :param tag_filters: List of ``{"key": "<key>"}`` or
            ``{"key": "<key>", "value": "<value>"}`` dicts, ANDed.
        :return: List of dicts with ``arn``, ``tags``, and ``exists`` keys.
        :raises ClientError: If the groups can't be described.
        """
        api_filters = self._api_filters(tag_filters)
        paginator = self._session.client("autoscaling").get_paginator("describe_auto_scaling_groups")
        groups: List[Dict] = []
        for page in paginator.paginate(**({"Filters": api_filters} if api_filters else {})):
            for group in page.get("AutoScalingGroups", []):
                tags = {tag["Key"]: tag["Value"] for tag in group.get("Tags", [])}
                if all(_tag_filter_matches(tags, tag_filter) for tag_filter in tag_filters):
                    groups.append({"arn": group["AutoScalingGroupARN"], "tags": tags, "exists": True})
        return groups

    @staticmethod
    def _api_filters(tag_filters: List[Dict]) -> List[Dict]:
        """
        Build the ``Filters`` of ``describe_auto_scaling_groups``.

        ``key=value`` becomes ``tag:<key>``, and a key-only filter
        ``tag-key``.  AWS ANDs different filters and ORs the values of one, so
        each filter name is sent once, with all its values: a key-only filter
        for several keys, or one key with two values, then returns a superset
        of the groups that match, which :meth:`find` narrows down.

        :param tag_filters: The tag filters, as for :meth:`find`.
        :return: The ``Filters`` list, empty if there are no tag filters.
        """
        values_by_name: Dict[str, List[str]] = {}
        for tag_filter in tag_filters:
            if "value" in tag_filter:
                name, value = f"tag:{tag_filter['key']}", tag_filter["value"]
            else:
                name, value = "tag-key", tag_filter["key"]
            values = values_by_name.setdefault(name, [])
            if value not in values:
                values.append(value)
        return [{"Name": name, "Values": values} for name, values in values_by_name.items()]


def _check_exists(arn: str, region: str = None, session: boto3.Session = None) -> bool:
    """
    Check whether a resource still exists using its infrahouse-core class.

    Falls back to ``True`` (assume exists) when no class is available
    for the given ARN.

    :param arn: Amazon Resource Name.
    :param region: AWS region override.
    :param session: Authenticated boto3 session (forwarded to
        :func:`resource_for_arn`).
    :return: ``True`` if the resource exists or cannot be verified.
    """
    resource = resource_for_arn(arn, region=region, session=session)
    if resource is None:
        LOG.debug("No resource class for %s — assuming it exists", arn)
        return True
    try:
        return resource.exists
    except ClientError as exc:
        LOG.debug("Error checking existence of %s: %s", arn, exc)
        return True
    except IndexError:
        LOG.debug("Resource %s not found (empty API response) — treating as deleted", arn)
        return False


def _is_default_listener_rule(arn: str, region: str = None, session: boto3.Session = None) -> bool:
    """
    Check whether an ARN is a load balancer listener's default rule.

    AWS doesn't delete a default rule on its own; it goes with its listener.
    ``ELBListenerRule.delete()`` on one does nothing, and it ``exists`` until
    the listener is deleted.

    :param arn: Amazon Resource Name.
    :param region: AWS region override.
    :param session: Authenticated boto3 session.
    :return: ``True`` for a default rule.  ``False`` for anything else, and
        for a rule that can't be described: like :func:`_check_exists`, a
        rule that can't be checked is kept.
    """
    resource = resource_for_arn(arn, region=region, session=session)
    if not isinstance(resource, ELBListenerRule):
        return False
    try:
        return resource.is_default
    except ClientError as exc:
        LOG.debug("Error checking whether %s is a default rule: %s", arn, exc)
        return False


class VPCDefaults:  # pylint: disable=too-few-public-methods
    """
    Tell a VPC's defaults apart: its default security group, its main route table and its default network ACL.

    EC2 doesn't delete them on their own: they go with their VPC.  Deleting the default security group fails with
    ``CannotDelete``, and the main route table with ``DependencyViolation``, however long one waits.  They are told
    apart by EC2's own markers, never by their names or tags: the security group's ``GroupName`` is ``default``
    (EC2 reserves that name for a VPC's default group), the route table has the main association
    (``Associations[].Main``), the network ACL has ``IsDefault``.

    :param session: Authenticated boto3 session.
    """

    def __init__(self, session: boto3.Session):
        self._session = session
        self._clients: Dict[Optional[str], Any] = {}

    def reason(self, arn: str) -> Optional[str]:
        """
        Why a resource is left to its VPC, if it is one of a VPC's defaults.

        :param arn: Amazon Resource Name.
        :return: The reason, e.g. ``a VPC's default security group is deleted with its VPC``.  ``None`` for any
            other resource, and for one that can't be described: like :func:`_check_exists`, a resource that can't
            be checked is kept.
        """
        parsed = parse_arn(arn)
        if not parsed or parsed["service"] != "ec2":
            return None
        checks: Dict[str, Callable[[Any, str], bool]] = {
            "security-group": self._is_default_security_group,
            "route-table": self._is_main_route_table,
            "network-acl": self._is_default_network_acl,
        }
        names = {
            "security-group": "default security group",
            "route-table": "main route table",
            "network-acl": "default network ACL",
        }
        check = checks.get(parsed["resource_type"])
        if check is None:
            return None
        try:
            is_default = check(self._client(parsed["region"] or None), parsed["resource_id"])
        except (ClientError, BotoCoreError) as exc:
            LOG.debug("Error checking whether %s is one of a VPC's defaults: %s", arn, exc)
            return None
        if not is_default:
            return None
        return f"a VPC's {names[parsed['resource_type']]} is deleted with its VPC"

    def _client(self, region: Optional[str]) -> Any:
        """The EC2 client of *region*, created once."""
        if region not in self._clients:
            self._clients[region] = AWSClientConfig.client("ec2", self._session, region)
        return self._clients[region]

    @staticmethod
    def _is_default_network_acl(client: Any, network_acl_id: str) -> bool:
        """Whether the network ACL is its VPC's default one: ``IsDefault``."""
        acls = client.describe_network_acls(NetworkAclIds=[network_acl_id]).get("NetworkAcls", [])
        return any(acl.get("IsDefault") for acl in acls)

    @staticmethod
    def _is_default_security_group(client: Any, group_id: str) -> bool:
        """Whether the security group is its VPC's default one: EC2 names only that one ``default``."""
        groups = client.describe_security_groups(GroupIds=[group_id]).get("SecurityGroups", [])
        return any(group.get("GroupName") == "default" for group in groups)

    @staticmethod
    def _is_main_route_table(client: Any, route_table_id: str) -> bool:
        """Whether the route table is its VPC's main one: it has the main association."""
        tables = client.describe_route_tables(RouteTableIds=[route_table_id]).get("RouteTables", [])
        return any(association.get("Main") for table in tables for association in table.get("Associations", []))


def _tag_filter_matches(tags: Dict[str, str], tag_filter: Dict) -> bool:
    """Check whether a resource's tags satisfy a single filter.

    :param tags: Resource tag dict (``{key: value, ...}``).
    :param tag_filter: Filter dict with ``"key"`` and optional ``"value"``.
    :return: ``True`` when the filter matches.
    """
    key = tag_filter["key"]
    if "value" in tag_filter:
        return tags.get(key) == tag_filter["value"]
    return key in tags


def find_resources_by_tags(  # pylint: disable=too-many-locals
    session: boto3.Session,
    tag_filters: List[Dict],
    verify: bool = True,
) -> List[Dict]:
    """
    Find all resources matching one or more tag key/value pairs.

    Uses the Resource Groups Tagging API, with supplemental direct IAM
    role and auto scaling group searches.  When multiple tag filters are
    provided they are combined with AND logic.  A resource found more
    than once is listed once.

    With *verify*, a load balancer listener's default rule is left out:
    it is deleted with its listener, not on its own, so it is neither
    something to delete nor something left over.  So are a VPC's default
    security group, main route table and default network ACL (see
    :class:`VPCDefaults`): they are deleted with their VPC.

    Each filter dict must contain ``"key"`` and may contain ``"value"``.
    When ``"value"`` is omitted the filter matches any resource that
    carries the tag key, regardless of value.

    :param session: Authenticated boto3 session.
    :param tag_filters: List of ``{"key": "<key>"}`` or
        ``{"key": "<key>", "value": "<value>"}`` dicts.
    :param verify: When ``True``, verify each resource still exists via
        the infrahouse-core ``resource.exists`` property.
    :return: List of dicts with ``arn``, ``tags``, and ``exists`` keys.
    """
    client = session.client("resourcegroupstaggingapi")
    resources: List[Dict] = []
    seen_arns: set = set()
    region = session.region_name
    vpc_defaults = VPCDefaults(session)

    # IAM roles are often missed by the Tagging API — search directly.
    if tag_filters:
        first = tag_filters[0]
        LOG.info("Searching IAM roles directly for %s=%s ...", first["key"], first.get("value", "*"))
        iam_roles = find_iam_roles_by_tag(session, first["key"], first.get("value"))
        for role in iam_roles:
            if all(_tag_filter_matches(role["tags"], tf) for tf in tag_filters):
                resources.append(role)
                seen_arns.add(role["arn"])

    # The Tagging API doesn't return auto scaling groups — search directly.
    LOG.info("Searching auto scaling groups directly ...")
    for group in AutoScalingGroupFinder(session).find(tag_filters):
        if group["arn"] not in seen_arns:
            resources.append(group)
            seen_arns.add(group["arn"])

    api_tag_filters = []
    for tag_filter in tag_filters:
        api_filter = {"Key": tag_filter["key"]}
        if "value" in tag_filter:
            api_filter["Values"] = [tag_filter["value"]]
        api_tag_filters.append(api_filter)

    LOG.info("Searching via Resource Groups Tagging API ...")
    for page in client.get_paginator("get_resources").paginate(TagFilters=api_tag_filters):
        for mapping in page.get("ResourceTagMappingList", []):
            arn = mapping["ResourceARN"]
            if arn in seen_arns:
                continue
            seen_arns.add(arn)
            exists = _check_exists(arn, region=region, session=session) if verify else True
            if exists and verify and _is_default_listener_rule(arn, region=region, session=session):
                LOG.info("Leaving out %s: a listener's default rule is deleted with its listener.", arn)
                continue
            left_to_vpc = vpc_defaults.reason(arn) if exists and verify else None
            if left_to_vpc:
                LOG.info("Leaving out %s: %s.", arn, left_to_vpc)
                continue
            resources.append(
                {
                    "arn": arn,
                    "tags": {tag["Key"]: tag["Value"] for tag in mapping.get("Tags", [])},
                    "exists": exists,
                }
            )

    return resources


# ---------------------------------------------------------------------------
# Output formatting
# ---------------------------------------------------------------------------


def _parse_service_and_type(arn: str) -> str:
    """
    Extract a short ``service/type`` label from an ARN.

    :param arn: Amazon Resource Name.
    :return: Human-readable service/type string (e.g. ``ec2/instance``).
    """
    parsed = parse_arn(arn)
    if not parsed:
        return "unknown"
    service = parsed["service"]
    resource_type = parsed["resource_type"]
    if resource_type:
        return f"{service}/{resource_type}"
    return service


def format_resources_table(resources: List[Dict], show_deleted: bool = False, show_tags: bool = True) -> str:
    """
    Format discovered resources as a ``tabulate`` grid table.

    When *show_tags* is ``True`` the output includes a Tags column with
    JSON-formatted tag key/value pairs, similar to ``ih-ec2 list --tags``.

    :param resources: List of resource dicts from :func:`find_resources_by_tags`.
    :param show_deleted: Include stale/deleted resources in the output.
    :param show_tags: Include a Tags column in the table.
    :return: Formatted string ready for printing.
    """
    selected = resources if show_deleted else [r for r in resources if r["exists"]]
    if not selected:
        return "No resources found."

    rows: List[list] = []
    headers = ["Service/Type", "ARN"]
    if show_tags:
        headers.append("Tags")

    for resource in sorted(selected, key=lambda r: r["arn"]):
        row = [
            _parse_service_and_type(resource["arn"]),
            resource["arn"],
        ]
        if show_tags:
            row.append(
                json.dumps(dict(sorted(resource["tags"].items())), indent=4),
            )
        rows.append(row)

    return tabulate(
        rows,
        headers=headers,
        tablefmt="grid" if show_tags else "outline",
    )


def format_resources_json(resources: List[Dict], show_deleted: bool = False) -> str:
    """
    Format discovered resources as JSON.

    :param resources: List of resource dicts from :func:`find_resources_by_tags`.
    :param show_deleted: Include stale/deleted resources in the output.
    :return: JSON string.
    """
    if show_deleted:
        return json.dumps(resources, indent=2)
    return json.dumps([r for r in resources if r["exists"]], indent=2)


def format_resources_arns(resources: List[Dict], show_deleted: bool = False) -> str:
    """
    Format discovered resources as bare ARNs, one per line.

    :param resources: List of resource dicts from :func:`find_resources_by_tags`.
    :param show_deleted: Include stale/deleted resources in the output.
    :return: Newline-separated ARN string.
    """
    selected = resources if show_deleted else [r for r in resources if r["exists"]]
    return "\n".join(r["arn"] for r in selected)
