"""Tests for :func:`infrahouse_toolkit.aws.resource_discovery.resource_for_arn`."""

from unittest.mock import MagicMock

import botocore.session
import pytest
from botocore.exceptions import ClientError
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
    CognitoUserPool,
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
    RDSCluster,
    RDSDBSubnetGroup,
    RDSInstance,
    RouteTable,
    S3Bucket,
    Secret,
    SecurityGroup,
    SNSTopic,
    SQSQueue,
    Subnet,
    VPCEndpoint,
    VPCFlowLog,
    Zone,
)

from infrahouse_toolkit.aws.exceptions import IHSecretOwnerRoleError
from infrahouse_toolkit.aws.owned_secret import OwnedSecret
from infrahouse_toolkit.aws.resource_discovery import (
    EBSVolume,
    ECSCapacityProvider,
    ECSCluster,
    ECSService,
    ECSTaskDefinition,
    KeyPair,
    LaunchTemplate,
    NetworkInterface,
    SecurityGroupRule,
    SecurityGroupWithLambdaCleanup,
    resource_for_arn,
)

SECRET_ARN = "arn:aws:secretsmanager:us-east-1:123456789012:secret:my-secret-AbCdEf"

USER_POOL_ARN = "arn:aws:cognito-idp:us-west-2:123456789012:userpool/us-west-2_CWbduwxZL"

EMR_APPLICATION_ARN = "arn:aws:emr-serverless:us-east-1:123456789012:/applications/00g8l7unu75opr09"

LISTENER_ARN = (
    "arn:aws:elasticloadbalancing:us-west-2:123456789012:listener/app/my-lb/50dc6c495c0c9188/f2f7dc8efc522ab2"
)
LISTENER_RULE_ARN = (
    "arn:aws:elasticloadbalancing:us-west-2:123456789012:"
    "listener-rule/app/my-lb/50dc6c495c0c9188/f2f7dc8efc522ab2/9683b2d02a6cabee"
)


@pytest.mark.parametrize(
    "arn, expected_class",
    [
        ("arn:aws:ec2:us-east-1:123456789012:instance/i-0abcdef1234567890", EC2Instance),
        ("arn:aws:ec2:us-east-1:123456789012:security-group/sg-0abcdef1234567890", SecurityGroup),
        ("arn:aws:ec2:us-east-1:123456789012:natgateway/nat-0abcdef1234567890", NATGateway),
        ("arn:aws:ec2:us-east-1:123456789012:network-interface/eni-0abcdef1234567890", NetworkInterface),
        ("arn:aws:ec2:us-east-1:123456789012:security-group-rule/sgr-0abcdef1234567890", SecurityGroupRule),
        ("arn:aws:ec2:us-east-1:123456789012:volume/vol-0abcdef1234567890", EBSVolume),
        ("arn:aws:ec2:us-east-1:123456789012:key-pair/key-0abcdef1234567890", KeyPair),
        ("arn:aws:ec2:us-east-1:123456789012:launch-template/lt-0abcdef1234567890", LaunchTemplate),
        ("arn:aws:ec2:us-east-1:123456789012:vpc/vpc-026855e1f21157f1b", VPC),
        ("arn:aws:ec2:us-east-1:123456789012:subnet/subnet-01948c4b743456cdb", Subnet),
        ("arn:aws:ec2:us-east-1:123456789012:route-table/rtb-0df112dead1400b10", RouteTable),
        ("arn:aws:ec2:us-east-1:123456789012:internet-gateway/igw-0c17103ba50d331ec", InternetGateway),
        ("arn:aws:ec2:us-east-1:123456789012:elastic-ip/eipalloc-08b4698003d9bf1b6", ElasticIP),
        ("arn:aws:ec2:us-east-1:123456789012:vpc-endpoint/vpce-0c2b65c4ab21fb36f", VPCEndpoint),
        ("arn:aws:ec2:us-east-1:123456789012:vpc-flow-log/fl-006edb865c97f836c", VPCFlowLog),
        ("arn:aws:rds:us-east-1:123456789012:db:pytest-postgres-942b4991", RDSInstance),
        ("arn:aws:rds:us-east-1:123456789012:cluster:my-aurora", RDSCluster),
        ("arn:aws:rds:us-east-1:123456789012:subgrp:pytest-postgres-9e2b3f3b44ea7a1c9ae0887939", RDSDBSubnetGroup),
        ("arn:aws:iam::123456789012:role/my-role", IAMRole),
        ("arn:aws:iam::123456789012:policy/my-policy", IAMPolicy),
        ("arn:aws:iam::123456789012:instance-profile/my-profile", IAMInstanceProfile),
        ("arn:aws:s3:::my-bucket", S3Bucket),
        (
            "arn:aws:elasticloadbalancing:us-west-2:123456789012:loadbalancer/app/my-lb/50dc6c495c0c9188",
            ELBLoadBalancer,
        ),
        (
            "arn:aws:elasticloadbalancing:us-west-2:123456789012:targetgroup/my-tg/50dc6c495c0c9188",
            ELBTargetGroup,
        ),
        (LISTENER_ARN, ELBListener),
        (LISTENER_RULE_ARN, ELBListenerRule),
        ("arn:aws:kms:us-east-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab", KMSKey),
        ("arn:aws:cloudwatch:us-east-1:123456789012:alarm:my-alarm", CloudWatchAlarm),
        ("arn:aws:elasticfilesystem:us-east-1:123456789012:file-system/fs-0123456789abcdef0", EFSFileSystem),
        ("arn:aws:lambda:us-east-1:123456789012:function:my-func", LambdaFunction),
        (EMR_APPLICATION_ARN, EMRServerlessApplication),
        ("arn:aws:dynamodb:us-east-1:123456789012:table/my-table", DynamoDBTable),
        ("arn:aws:secretsmanager:us-east-1:123456789012:secret:my-secret-AbCdEf", Secret),
        ("arn:aws:logs:us-east-1:123456789012:log-group:/aws/lambda/my-func", CloudWatchLogGroup),
        ("arn:aws:events:us-east-1:123456789012:rule/my-rule", EventBridgeRule),
        ("arn:aws:sns:us-west-2:123456789012:my-topic", SNSTopic),
        ("arn:aws:sqs:us-west-2:123456789012:my-queue", SQSQueue),
        (
            "arn:aws:autoscaling:us-west-2:123456789012:autoScalingGroup:guid:autoScalingGroupName/my-asg",
            ASG,
        ),
        ("arn:aws:route53:::hostedzone/Z0123456789ABCDEFGHIJ", Zone),
        (USER_POOL_ARN, CognitoUserPool),
        ("arn:aws:cloudfront::303467602807:distribution/EN7PRFXV5SHV9", CloudFrontDistribution),
        ("arn:aws:cloudfront::123456789012:cache-policy/658327ea-f89d-4fab-a63d-7e88639e58f6", CloudFrontCachePolicy),
        ("arn:aws:cloudfront::123456789012:function/my-cf-function", CloudFrontFunction),
        (
            "arn:aws:cloudfront::123456789012:response-headers-policy/658327ea-f89d-4fab-a63d-7e88639e58f6",
            CloudFrontResponseHeadersPolicy,
        ),
        (
            "arn:aws:acm:us-east-1:123456789012:certificate/12345678-1234-1234-1234-123456789012",
            ACMCertificate,
        ),
        (
            "arn:aws:ecs:us-west-2:303467602807:task-definition/test-terraform-aws-ecs-cw-agent-daemon:8",
            ECSTaskDefinition,
        ),
        (
            "arn:aws:ecs:us-east-1:303467602807:service/my-cluster/my-service",
            ECSService,
        ),
        (
            "arn:aws:ecs:us-east-1:303467602807:cluster/my-cluster",
            ECSCluster,
        ),
        (
            "arn:aws:ecs:us-east-1:303467602807:capacity-provider/my-cp",
            ECSCapacityProvider,
        ),
    ],
)
def test_resource_for_arn_returns_correct_class(arn: str, expected_class: type) -> None:
    """Verify that the correct infrahouse-core class is instantiated for each ARN."""
    resource = resource_for_arn(arn)
    assert resource is not None, f"Expected {expected_class.__name__} for {arn}, got None"
    assert isinstance(resource, expected_class), f"Expected {expected_class.__name__}, got {type(resource).__name__}"


@pytest.mark.parametrize(
    "arn",
    [
        "not-an-arn",
        # Unsupported EC2 sub-types
        "arn:aws:ec2:us-east-1:123456789012:network-acl/acl-0abcdef1234567890",
        "arn:aws:ec2:us-east-1:123456789012:dhcp-options/dopt-0abcdef1234567890",
        # Unsupported RDS types
        "arn:aws:rds:us-east-1:123456789012:pg:my-parameter-group",
        "arn:aws:rds:us-east-1:123456789012:snapshot:my-snapshot",
        # A KMS alias is not a key
        "arn:aws:kms:us-east-1:123456789012:alias/my-key",
        # CloudWatch resources other than alarms
        "arn:aws:cloudwatch::123456789012:dashboard/my-dashboard",
        # EFS access points go with their file system
        "arn:aws:elasticfilesystem:us-east-1:123456789012:access-point/fsap-0123456789abcdef0",
        # An EMR Serverless job run goes with its application
        f"{EMR_APPLICATION_ARN}/jobruns/00fabcdef1234567",
        # Cognito resources other than user pools
        "arn:aws:cognito-identity:us-west-2:123456789012:identitypool/us-west-2:0b5a2b2c-1111-2222-3333-444455556666",
        # Unsupported service
        "arn:aws:redshift:us-east-1:123456789012:cluster:my-cluster",
    ],
)
def test_resource_for_arn_returns_none_for_unsupported(arn: str) -> None:
    """Unsupported ARNs return None."""
    assert resource_for_arn(arn) is None


@pytest.mark.parametrize(
    "arn, identifier, expected",
    [
        # KMSKey takes the key ID.
        (
            "arn:aws:kms:us-east-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab",
            "key_id",
            "1234abcd-12ab-34cd-56ef-1234567890ab",
        ),
        # CloudWatchAlarm takes the name, which can contain colons and slashes.
        (
            "arn:aws:cloudwatch:us-east-1:123456789012:alarm:TargetTracking-my-asg-AlarmHigh-1a2b:cpu/high",
            "alarm_name",
            "TargetTracking-my-asg-AlarmHigh-1a2b:cpu/high",
        ),
        # ELBListener and ELBListenerRule take the full ARN.
        (LISTENER_ARN, "listener_arn", LISTENER_ARN),
        (LISTENER_RULE_ARN, "rule_arn", LISTENER_RULE_ARN),
        # EFSFileSystem takes the file system ID.
        (
            "arn:aws:elasticfilesystem:us-east-1:123456789012:file-system/fs-0123456789abcdef0",
            "file_system_id",
            "fs-0123456789abcdef0",
        ),
        # CognitoUserPool takes the user pool ID.
        (USER_POOL_ARN, "user_pool_id", "us-west-2_CWbduwxZL"),
        # EMRServerlessApplication takes the application ID, without the ARN's "/applications/".
        (EMR_APPLICATION_ARN, "application_id", "00g8l7unu75opr09"),
        # The VPC classes take the resource's ID; ElasticIP the allocation ID.
        ("arn:aws:ec2:us-east-1:123456789012:vpc/vpc-026855e1f21157f1b", "vpc_id", "vpc-026855e1f21157f1b"),
        ("arn:aws:ec2:us-east-1:123456789012:subnet/subnet-01948c4b743456cdb", "subnet_id", "subnet-01948c4b743456cdb"),
        (
            "arn:aws:ec2:us-east-1:123456789012:route-table/rtb-0df112dead1400b10",
            "route_table_id",
            "rtb-0df112dead1400b10",
        ),
        (
            "arn:aws:ec2:us-east-1:123456789012:internet-gateway/igw-0c17103ba50d331ec",
            "igw_id",
            "igw-0c17103ba50d331ec",
        ),
        (
            "arn:aws:ec2:us-east-1:123456789012:elastic-ip/eipalloc-08b4698003d9bf1b6",
            "allocation_id",
            "eipalloc-08b4698003d9bf1b6",
        ),
        (
            "arn:aws:ec2:us-east-1:123456789012:vpc-endpoint/vpce-0c2b65c4ab21fb36f",
            "vpc_endpoint_id",
            "vpce-0c2b65c4ab21fb36f",
        ),
        ("arn:aws:ec2:us-east-1:123456789012:vpc-flow-log/fl-006edb865c97f836c", "flow_log_id", "fl-006edb865c97f836c"),
        # The RDS classes take the identifier or the name after the type.
        (
            "arn:aws:rds:us-east-1:123456789012:db:pytest-postgres-942b4991",
            "db_instance_id",
            "pytest-postgres-942b4991",
        ),
        ("arn:aws:rds:us-east-1:123456789012:cluster:my-aurora", "db_cluster_id", "my-aurora"),
        (
            "arn:aws:rds:us-east-1:123456789012:subgrp:pytest-postgres-9e2b3f3b44ea7a1c9ae0887939",
            "db_subnet_group_name",
            "pytest-postgres-9e2b3f3b44ea7a1c9ae0887939",
        ),
    ],
)
def test_resource_for_arn_passes_identifier(arn: str, identifier: str, expected: str) -> None:
    """Each class gets the identifier its constructor expects, in the ARN's region."""
    resource = resource_for_arn(arn)
    assert getattr(resource, identifier) == expected
    # pylint: disable=protected-access
    assert resource._region == arn.split(":")[3]


def test_resource_for_arn_emr_application_uses_the_session() -> None:
    """An EMR Serverless application's client comes from the given session, in the ARN's region."""
    session = MagicMock()
    session.client.return_value.get_application.return_value = {"application": {"state": "STOPPED"}}

    resource = resource_for_arn(EMR_APPLICATION_ARN, session=session)

    assert resource.exists is True
    session.client.assert_called_once_with("emr-serverless", region_name="us-east-1")
    session.client.return_value.get_application.assert_called_once_with(applicationId="00g8l7unu75opr09")


def test_resource_for_arn_user_pool_uses_the_session() -> None:
    """A user pool's client comes from the given session, in the ARN's region; a pool Cognito doesn't know is gone."""
    model = botocore.session.get_session().get_service_model("cognito-idp").shape_for("ResourceNotFoundException")
    code = model.metadata.get("error", {}).get("code", model.name)
    session = MagicMock()
    session.client.return_value.describe_user_pool.side_effect = ClientError(
        {"Error": {"Code": code, "Message": "User pool us-west-2_CWbduwxZL does not exist."}}, "DescribeUserPool"
    )

    resource = resource_for_arn(USER_POOL_ARN, session=session)

    assert resource.exists is False
    session.client.assert_called_once_with("cognito-idp", region_name="us-west-2")
    session.client.return_value.describe_user_pool.assert_called_once_with(UserPoolId="us-west-2_CWbduwxZL")


def test_resource_for_arn_security_group_cleans_up_lambda_leftovers() -> None:
    """A security group comes as the SecurityGroup whose delete() removes orphaned Lambda interfaces."""
    resource = resource_for_arn("arn:aws:ec2:us-east-1:123456789012:security-group/sg-0abcdef1234567890")
    assert isinstance(resource, SecurityGroupWithLambdaCleanup)
    assert resource.group_id == "sg-0abcdef1234567890"


def test_resource_for_arn_auto_scaling_group_gets_the_group_name() -> None:
    """ASG takes the group name: the part after ``autoScalingGroupName/``, not the ARN's whole resource ID."""
    resource = resource_for_arn(
        "arn:aws:autoscaling:us-west-2:123456789012:autoScalingGroup:11111111-2222-3333-4444-555555555555:"
        "autoScalingGroupName/my-asg"
    )
    assert isinstance(resource, ASG)
    # pylint: disable=protected-access
    assert resource._asg_name == "my-asg"
    assert resource._region == "us-west-2"


def test_resource_for_arn_secret_gets_owner_tag_and_force() -> None:
    """
    A secret's class gets its owner tag, the role it retries a denied delete as, and whether to force:
    --no-force-secrets schedules the deletion.
    """
    owner = "arn:aws:iam::123456789012:role/tester"
    secretsmanager = MagicMock()
    secretsmanager.describe_secret.return_value = {"ARN": SECRET_ARN}
    secretsmanager.delete_secret.side_effect = ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "with an explicit deny in a resource-based policy"}},
        "DeleteSecret",
    )
    sts = MagicMock()
    sts.assume_role.side_effect = ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "AssumeRole")
    session = MagicMock()
    session.client.side_effect = lambda service, **_: {"secretsmanager": secretsmanager, "sts": sts}[service]

    secret = resource_for_arn(SECRET_ARN, session=session, tags={"owner": owner}, force_secrets=False)
    with pytest.raises(IHSecretOwnerRoleError):
        secret.delete()

    assert isinstance(secret, OwnedSecret)
    secretsmanager.delete_secret.assert_called_once_with(SecretId=SECRET_ARN)
    assert sts.assume_role.call_args.kwargs["RoleArn"] == owner


def test_resource_for_arn_secret_forced_by_default() -> None:
    """Without tags or force_secrets, a secret is force-deleted and has no owner to retry as."""
    session = MagicMock()

    resource_for_arn(SECRET_ARN, session=session).delete()

    session.client.return_value.delete_secret.assert_called_once_with(
        SecretId=SECRET_ARN, ForceDeleteWithoutRecovery=True
    )
