"""Tests for :func:`infrahouse_toolkit.aws.resource_discovery.parse_arn`."""

import pytest

from infrahouse_toolkit.aws.resource_discovery import parse_arn


@pytest.mark.parametrize(
    "arn, expected",
    [
        # EC2 instance — slash separator
        (
            "arn:aws:ec2:us-east-1:123456789012:instance/i-0abcdef1234567890",
            {
                "partition": "aws",
                "service": "ec2",
                "region": "us-east-1",
                "account": "123456789012",
                "resource": "instance/i-0abcdef1234567890",
                "resource_type": "instance",
                "resource_id": "i-0abcdef1234567890",
            },
        ),
        # IAM role — slash separator
        (
            "arn:aws:iam::123456789012:role/my-role",
            {
                "partition": "aws",
                "service": "iam",
                "region": "",
                "account": "123456789012",
                "resource": "role/my-role",
                "resource_type": "role",
                "resource_id": "my-role",
            },
        ),
        # SNS topic — no separator (just resource id)
        (
            "arn:aws:sns:us-west-2:123456789012:my-topic",
            {
                "partition": "aws",
                "service": "sns",
                "region": "us-west-2",
                "account": "123456789012",
                "resource": "my-topic",
                "resource_type": None,
                "resource_id": "my-topic",
            },
        ),
        # CloudWatch Logs — colon separator
        (
            "arn:aws:logs:us-east-1:123456789012:log-group:/aws/lambda/my-func",
            {
                "partition": "aws",
                "service": "logs",
                "region": "us-east-1",
                "account": "123456789012",
                "resource": "log-group:/aws/lambda/my-func",
                "resource_type": "log-group",
                "resource_id": "/aws/lambda/my-func",
            },
        ),
        # S3 bucket — empty region
        (
            "arn:aws:s3:::my-bucket",
            {
                "partition": "aws",
                "service": "s3",
                "region": "",
                "account": "",
                "resource": "my-bucket",
                "resource_type": None,
                "resource_id": "my-bucket",
            },
        ),
        # Auto Scaling group — colon separator
        (
            "arn:aws:autoscaling:us-west-2:123456789012:autoScalingGroup:guid:autoScalingGroupName/my-asg",
            {
                "partition": "aws",
                "service": "autoscaling",
                "region": "us-west-2",
                "account": "123456789012",
                "resource": "autoScalingGroup:guid:autoScalingGroupName/my-asg",
                "resource_type": "autoScalingGroup",
                "resource_id": "guid:autoScalingGroupName/my-asg",
            },
        ),
        # ELB — complex path
        (
            "arn:aws:elasticloadbalancing:us-west-2:123456789012:loadbalancer/app/my-lb/50dc6c495c0c9188",
            {
                "partition": "aws",
                "service": "elasticloadbalancing",
                "region": "us-west-2",
                "account": "123456789012",
                "resource": "loadbalancer/app/my-lb/50dc6c495c0c9188",
                "resource_type": "loadbalancer",
                "resource_id": "app/my-lb/50dc6c495c0c9188",
            },
        ),
        # CloudWatch alarm — colon separator; the name keeps its own colons and slashes
        (
            "arn:aws:cloudwatch:us-east-1:123456789012:alarm:TargetTracking-my-asg-AlarmHigh-1a2b:cpu/high",
            {
                "partition": "aws",
                "service": "cloudwatch",
                "region": "us-east-1",
                "account": "123456789012",
                "resource": "alarm:TargetTracking-my-asg-AlarmHigh-1a2b:cpu/high",
                "resource_type": "alarm",
                "resource_id": "TargetTracking-my-asg-AlarmHigh-1a2b:cpu/high",
            },
        ),
    ],
)
def test_parse_arn(arn: str, expected: dict) -> None:
    """Verify that parse_arn correctly decomposes standard ARN formats."""
    assert parse_arn(arn) == expected


@pytest.mark.parametrize(
    "arn, resource_type, resource_id",
    [
        # An EMR Serverless application: the resource part starts with a slash.
        (
            "arn:aws:emr-serverless:us-east-1:123456789012:/applications/00g8l7unu75opr09",
            "applications",
            "00g8l7unu75opr09",
        ),
        # A job run of the application: the rest of the path stays in the ID.
        (
            "arn:aws:emr-serverless:us-east-1:123456789012:/applications/00g8l7unu75opr09/jobruns/00fabcdef1234567",
            "applications",
            "00g8l7unu75opr09/jobruns/00fabcdef1234567",
        ),
    ],
)
def test_parse_arn_leading_slash(arn: str, resource_type: str, resource_id: str) -> None:
    """For a resource part that starts with a slash, the type is the first path segment and the ID the rest."""
    parsed = parse_arn(arn)

    assert parsed["resource"] == arn.split(":", 5)[5]
    assert (parsed["resource_type"], parsed["resource_id"]) == (resource_type, resource_id)


@pytest.mark.parametrize(
    "arn, resource_type, resource_id",
    [
        # S3: a bucket has no type; an object's key keeps its slashes.
        ("arn:aws:s3:::my-bucket", None, "my-bucket"),
        ("arn:aws:s3:::my-bucket/path/to/key", "my-bucket", "path/to/key"),
        # IAM: a role path stays in the ID.
        ("arn:aws:iam::123456789012:role/my-role", "role", "my-role"),
        ("arn:aws:iam::123456789012:role/service-role/my-role", "role", "service-role/my-role"),
        (
            "arn:aws:iam::123456789012:role/aws-service-role/ecs.amazonaws.com/AWSServiceRoleForECS",
            "role",
            "aws-service-role/ecs.amazonaws.com/AWSServiceRoleForECS",
        ),
        ("arn:aws:iam::123456789012:policy/my-policy", "policy", "my-policy"),
        ("arn:aws:iam::123456789012:policy/path/my-policy", "policy", "path/my-policy"),
        ("arn:aws:iam::123456789012:instance-profile/my-profile", "instance-profile", "my-profile"),
        # ECS: a task definition's revision follows a colon after the slash.
        ("arn:aws:ecs:us-east-1:123456789012:task-definition/my-family:8", "task-definition", "my-family:8"),
        ("arn:aws:ecs:us-east-1:123456789012:service/my-cluster/my-service", "service", "my-cluster/my-service"),
        ("arn:aws:ecs:us-east-1:123456789012:cluster/my-cluster", "cluster", "my-cluster"),
        ("arn:aws:ecs:us-east-1:123456789012:capacity-provider/my-cp", "capacity-provider", "my-cp"),
        # CloudWatch alarms: the name keeps its colons and slashes.
        ("arn:aws:cloudwatch:us-east-1:123456789012:alarm:my-alarm", "alarm", "my-alarm"),
        ("arn:aws:cloudwatch:us-east-1:123456789012:alarm:a:b/c:d", "alarm", "a:b/c:d"),
        # ELBv2
        (
            "arn:aws:elasticloadbalancing:us-west-2:123456789012:targetgroup/my-tg/50dc6c495c0c9188",
            "targetgroup",
            "my-tg/50dc6c495c0c9188",
        ),
        (
            "arn:aws:elasticloadbalancing:us-west-2:123456789012:listener/app/my-lb/50dc6c495c0c9188/f2f7dc8efc522ab2",
            "listener",
            "app/my-lb/50dc6c495c0c9188/f2f7dc8efc522ab2",
        ),
        (
            "arn:aws:elasticloadbalancing:us-west-2:123456789012:"
            "listener-rule/app/my-lb/50dc6c495c0c9188/f2f7dc8efc522ab2/9683b2d02a6cabee",
            "listener-rule",
            "app/my-lb/50dc6c495c0c9188/f2f7dc8efc522ab2/9683b2d02a6cabee",
        ),
        # Auto Scaling: the colon comes first.
        (
            "arn:aws:autoscaling:us-west-2:123456789012:autoScalingGroup:1111-2222:autoScalingGroupName/my-asg",
            "autoScalingGroup",
            "1111-2222:autoScalingGroupName/my-asg",
        ),
        # Secrets Manager
        ("arn:aws:secretsmanager:us-east-1:123456789012:secret:my-secret-AbCdEf", "secret", "my-secret-AbCdEf"),
        (
            "arn:aws:secretsmanager:us-east-1:123456789012:secret:path/my-secret-AbCdEf",
            "secret",
            "path/my-secret-AbCdEf",
        ),
        # KMS
        (
            "arn:aws:kms:us-east-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab",
            "key",
            "1234abcd-12ab-34cd-56ef-1234567890ab",
        ),
        ("arn:aws:kms:us-east-1:123456789012:alias/my-key", "alias", "my-key"),
        # EFS
        (
            "arn:aws:elasticfilesystem:us-east-1:123456789012:file-system/fs-0123456789abcdef0",
            "file-system",
            "fs-0123456789abcdef0",
        ),
        # CloudWatch Logs: the name starts with a slash after the colon, and may end with ":*".
        ("arn:aws:logs:us-east-1:123456789012:log-group:/aws/lambda/my-func", "log-group", "/aws/lambda/my-func"),
        ("arn:aws:logs:us-east-1:123456789012:log-group:/aws/lambda/my-func:*", "log-group", "/aws/lambda/my-func:*"),
        ("arn:aws:logs:us-east-1:123456789012:log-group:my-group", "log-group", "my-group"),
        # EventBridge: a rule on a custom bus has the bus name in the ID.
        ("arn:aws:events:us-east-1:123456789012:rule/my-rule", "rule", "my-rule"),
        ("arn:aws:events:us-east-1:123456789012:rule/my-bus/my-rule", "rule", "my-bus/my-rule"),
        # Lambda: a version or alias follows another colon.
        ("arn:aws:lambda:us-east-1:123456789012:function:my-func", "function", "my-func"),
        ("arn:aws:lambda:us-east-1:123456789012:function:my-func:1", "function", "my-func:1"),
        # EC2 types
        ("arn:aws:ec2:us-east-1:123456789012:instance/i-0abcdef1234567890", "instance", "i-0abcdef1234567890"),
        (
            "arn:aws:ec2:us-east-1:123456789012:security-group/sg-0abcdef1234567890",
            "security-group",
            "sg-0abcdef1234567890",
        ),
        (
            "arn:aws:ec2:us-east-1:123456789012:security-group-rule/sgr-0abcdef1234567890",
            "security-group-rule",
            "sgr-0abcdef1234567890",
        ),
        ("arn:aws:ec2:us-east-1:123456789012:natgateway/nat-0abcdef1234567890", "natgateway", "nat-0abcdef1234567890"),
        (
            "arn:aws:ec2:us-east-1:123456789012:network-interface/eni-0abcdef1234567890",
            "network-interface",
            "eni-0abcdef1234567890",
        ),
        ("arn:aws:ec2:us-east-1:123456789012:volume/vol-0abcdef1234567890", "volume", "vol-0abcdef1234567890"),
        ("arn:aws:ec2:us-east-1:123456789012:key-pair/key-0abcdef1234567890", "key-pair", "key-0abcdef1234567890"),
        (
            "arn:aws:ec2:us-east-1:123456789012:launch-template/lt-0abcdef1234567890",
            "launch-template",
            "lt-0abcdef1234567890",
        ),
        # A VPC and what is in it
        ("arn:aws:ec2:us-east-1:123456789012:vpc/vpc-026855e1f21157f1b", "vpc", "vpc-026855e1f21157f1b"),
        ("arn:aws:ec2:us-east-1:123456789012:subnet/subnet-01948c4b743456cdb", "subnet", "subnet-01948c4b743456cdb"),
        (
            "arn:aws:ec2:us-east-1:123456789012:route-table/rtb-0df112dead1400b10",
            "route-table",
            "rtb-0df112dead1400b10",
        ),
        (
            "arn:aws:ec2:us-east-1:123456789012:internet-gateway/igw-0c17103ba50d331ec",
            "internet-gateway",
            "igw-0c17103ba50d331ec",
        ),
        (
            "arn:aws:ec2:us-east-1:123456789012:elastic-ip/eipalloc-08b4698003d9bf1b6",
            "elastic-ip",
            "eipalloc-08b4698003d9bf1b6",
        ),
        (
            "arn:aws:ec2:us-east-1:123456789012:vpc-endpoint/vpce-0c2b65c4ab21fb36f",
            "vpc-endpoint",
            "vpce-0c2b65c4ab21fb36f",
        ),
        (
            "arn:aws:ec2:us-east-1:123456789012:vpc-flow-log/fl-006edb865c97f836c",
            "vpc-flow-log",
            "fl-006edb865c97f836c",
        ),
        # A VPC's default network ACL is left out by its IsDefault: its type and ID are read for that.
        (
            "arn:aws:ec2:us-east-1:123456789012:network-acl/acl-0abcdef1234567890",
            "network-acl",
            "acl-0abcdef1234567890",
        ),
        # RDS: the colon comes first.
        ("arn:aws:rds:us-east-1:123456789012:db:pytest-postgres-942b4991", "db", "pytest-postgres-942b4991"),
        ("arn:aws:rds:us-east-1:123456789012:cluster:my-aurora", "cluster", "my-aurora"),
        (
            "arn:aws:rds:us-east-1:123456789012:subgrp:pytest-postgres-9e2b3f3b44ea7a1c9ae0887939",
            "subgrp",
            "pytest-postgres-9e2b3f3b44ea7a1c9ae0887939",
        ),
        # The other mapped services
        ("arn:aws:dynamodb:us-east-1:123456789012:table/my-table", "table", "my-table"),
        ("arn:aws:sns:us-west-2:123456789012:my-topic", None, "my-topic"),
        ("arn:aws:sqs:us-west-2:123456789012:my-queue", None, "my-queue"),
        ("arn:aws:route53:::hostedzone/Z0123456789ABCDEFGHIJ", "hostedzone", "Z0123456789ABCDEFGHIJ"),
        # Cognito: the user pool ID starts with the pool's region.
        (
            "arn:aws:cognito-idp:us-east-1:123456789012:userpool/us-east-1_CWbduwxZL",
            "userpool",
            "us-east-1_CWbduwxZL",
        ),
        ("arn:aws:cloudfront::123456789012:distribution/E1A2B3C4D5E6F7", "distribution", "E1A2B3C4D5E6F7"),
        (
            "arn:aws:acm:us-east-1:123456789012:certificate/12345678-1234-1234-1234-123456789012",
            "certificate",
            "12345678-1234-1234-1234-123456789012",
        ),
    ],
)
def test_parse_arn_mapped_shapes(arn: str, resource_type: str, resource_id: str) -> None:
    """The type and the ID of every ARN shape resource_for_arn() maps, as the delete order and the classes use them."""
    parsed = parse_arn(arn)

    assert parsed["resource"] == arn.split(":", 5)[5]
    assert (parsed["resource_type"], parsed["resource_id"]) == (resource_type, resource_id)


def test_parse_arn_invalid() -> None:
    """Non-ARN strings return None."""
    assert parse_arn("not-an-arn") is None
    assert parse_arn("") is None
