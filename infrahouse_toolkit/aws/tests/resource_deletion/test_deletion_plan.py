"""Tests for :class:`infrahouse_toolkit.aws.resource_deletion.DeletionPlan`: the order, prompts, the summary."""

import random
from typing import List
from unittest.mock import MagicMock

import pytest

from infrahouse_toolkit.aws.resource_deletion import (
    DEFAULT_DELETE_RANK,
    DELETE_ORDER,
    DeletionPlan,
    DeletionState,
)
from infrahouse_toolkit.aws.resource_listing import NOT_CHECKED_NOTE
from infrahouse_toolkit.aws.tests.resource_deletion.conftest import ACCOUNT, REGION

# One resource of each ranked type, in the order they must be deleted.
ORDERED_ARNS = [
    f"arn:aws:autoscaling:{REGION}:{ACCOUNT}:autoScalingGroup:1111-2222:autoScalingGroupName/pmm",
    f"arn:aws:ecs:{REGION}:{ACCOUNT}:service/pmm-cluster/pmm",
    f"arn:aws:ecs:{REGION}:{ACCOUNT}:cluster/pmm-cluster",
    f"arn:aws:ecs:{REGION}:{ACCOUNT}:capacity-provider/pmm",
    f"arn:aws:ec2:{REGION}:{ACCOUNT}:instance/i-0123456789abcdef0",
    f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:pmm-raft",
    f"arn:aws:emr-serverless:{REGION}:{ACCOUNT}:/applications/00g8l7unu75opr09",
    f"arn:aws:rds:{REGION}:{ACCOUNT}:cluster:pmm-aurora",
    f"arn:aws:rds:{REGION}:{ACCOUNT}:db:pytest-postgres-942b4991",
    f"arn:aws:elasticloadbalancing:{REGION}:{ACCOUNT}:listener-rule/app/pmm/50dc6c495c0c9188/f2f7dc8efc522ab2/9683",
    f"arn:aws:elasticloadbalancing:{REGION}:{ACCOUNT}:listener/app/pmm/50dc6c495c0c9188/f2f7dc8efc522ab2",
    f"arn:aws:elasticloadbalancing:{REGION}:{ACCOUNT}:loadbalancer/app/pmm/50dc6c495c0c9188",
    f"arn:aws:elasticloadbalancing:{REGION}:{ACCOUNT}:targetgroup/pmm-write/73e2d6bc24d8a067",
    f"arn:aws:elasticfilesystem:{REGION}:{ACCOUNT}:file-system/fs-0123456789abcdef0",
    f"arn:aws:ec2:{REGION}:{ACCOUNT}:vpc-endpoint/vpce-0c2b65c4ab21fb36f",
    f"arn:aws:ec2:{REGION}:{ACCOUNT}:vpc-flow-log/fl-006edb865c97f836c",
    f"arn:aws:ec2:{REGION}:{ACCOUNT}:natgateway/nat-0123456789abcdef0",
    f"arn:aws:ec2:{REGION}:{ACCOUNT}:network-interface/eni-0123456789abcdef0",
    f"arn:aws:ec2:{REGION}:{ACCOUNT}:volume/vol-0123456789abcdef0",
    f"arn:aws:ec2:{REGION}:{ACCOUNT}:security-group-rule/sgr-0123456789abcdef0",
    f"arn:aws:ec2:{REGION}:{ACCOUNT}:security-group/sg-0123456789abcdef0",
    f"arn:aws:rds:{REGION}:{ACCOUNT}:subgrp:pytest-postgres-9e2b3f3b44ea7a1c9ae0887939",
    f"arn:aws:ec2:{REGION}:{ACCOUNT}:elastic-ip/eipalloc-08b4698003d9bf1b6",
    f"arn:aws:ec2:{REGION}:{ACCOUNT}:internet-gateway/igw-0c17103ba50d331ec",
    f"arn:aws:ec2:{REGION}:{ACCOUNT}:subnet/subnet-01948c4b743456cdb",
    f"arn:aws:ec2:{REGION}:{ACCOUNT}:route-table/rtb-0df112dead1400b10",
    f"arn:aws:ec2:{REGION}:{ACCOUNT}:vpc/vpc-026855e1f21157f1b",
    f"arn:aws:ec2:{REGION}:{ACCOUNT}:launch-template/lt-0123456789abcdef0",
    f"arn:aws:ec2:{REGION}:{ACCOUNT}:key-pair/key-0123456789abcdef0",
    f"arn:aws:cloudfront::{ACCOUNT}:distribution/E1A2B3C4D5E6F7",
    f"arn:aws:cognito-idp:{REGION}:{ACCOUNT}:userpool/{REGION}_CWbduwxZL",
    f"arn:aws:iam::{ACCOUNT}:instance-profile/pmm",
    f"arn:aws:iam::{ACCOUNT}:role/pmm",
    f"arn:aws:iam::{ACCOUNT}:policy/pmm",
    f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:pmm-admin-AbCdEf",
    f"arn:aws:kms:{REGION}:{ACCOUNT}:key/1234abcd-12ab-34cd-56ef-1234567890ab",
]


def _plan(arns: List[str], resource_factory=None) -> DeletionPlan:
    found = [{"arn": arn, "tags": {"created_by": "infrahouse/terraform-aws-pmm-ecs"}} for arn in arns]
    return DeletionPlan(found, resource_factory or (lambda arn: MagicMock()))


def test_every_ranked_type_is_in_the_order_test() -> None:
    """Each type DELETE_ORDER ranks has a resource in ORDERED_ARNS, so the order test covers the whole table."""
    assert len(ORDERED_ARNS) == len(DELETE_ORDER) + 1  # and one secret, of the default rank


@pytest.mark.parametrize("seed", range(5))
def test_plan_sorts_dependents_first(seed: int) -> None:
    """Whatever order discovery returns, the plan deletes dependents before what they use."""
    shuffled = list(ORDERED_ARNS)
    random.Random(seed).shuffle(shuffled)

    assert [t.arn for t in _plan(shuffled).targets] == ORDERED_ARNS


def test_types_of_one_rank_stay_in_discovery_order() -> None:
    """Sorting is stable: resources of one rank keep the order they were found in."""
    groups = [f"arn:aws:ec2:{REGION}:{ACCOUNT}:security-group/sg-0{n}" for n in (3, 1, 2)]
    instance = f"arn:aws:ec2:{REGION}:{ACCOUNT}:instance/i-0123456789abcdef0"

    assert [t.arn for t in _plan([groups[0], instance, groups[1], groups[2]]).targets] == [instance, *groups]


def test_unknown_types_get_the_default_rank() -> None:
    """An unmapped type, and an ARN that doesn't parse, are ranked after IAM and before KMS keys."""
    topic = f"arn:aws:sns:{REGION}:{ACCOUNT}:pmm"

    assert DeletionPlan.rank(topic) == DEFAULT_DELETE_RANK
    assert DeletionPlan.rank("not-an-arn") == DEFAULT_DELETE_RANK
    assert DELETE_ORDER[("iam", "policy")] < DEFAULT_DELETE_RANK < DELETE_ORDER[("kms", "key")]


def test_emr_serverless_application_goes_before_what_it_uses() -> None:
    """
    An application goes before the network interfaces and the security groups it holds in a VPC, its IAM role,
    and its log groups (the default rank).
    """
    application = DeletionPlan.rank(f"arn:aws:emr-serverless:{REGION}:{ACCOUNT}:/applications/00g8l7unu75opr09")

    assert application < DELETE_ORDER[("ec2", "network-interface")]
    assert application < DELETE_ORDER[("ec2", "security-group")]
    assert application < DELETE_ORDER[("iam", "role")]
    assert application < DeletionPlan.rank(f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:/aws/emr-serverless/pmm")


def test_user_pool_goes_after_what_uses_it_and_before_what_it_uses() -> None:
    """
    A user pool goes after the load balancer listeners that may authenticate with it, and before the ACM
    certificate of its custom domain (the default rank), its IAM roles, its Lambda triggers' log groups and KMS keys.
    """
    pool = DeletionPlan.rank(f"arn:aws:cognito-idp:{REGION}:{ACCOUNT}:userpool/{REGION}_CWbduwxZL")

    assert DELETE_ORDER[("elasticloadbalancing", "listener")] < pool
    assert pool < DeletionPlan.rank(f"arn:aws:acm:{REGION}:{ACCOUNT}:certificate/12345678-1234-1234-1234-123456789012")
    assert pool < DELETE_ORDER[("iam", "role")]
    assert pool < DELETE_ORDER[("kms", "key")]


@pytest.mark.parametrize(
    "first, then",
    [
        # An RDS instance's network interfaces hold its security groups; its subnet group is in use until it goes.
        (("rds", "db"), ("ec2", "security-group")),
        (("rds", "db"), ("rds", "subgrp")),
        (("rds", "cluster"), ("rds", "db")),
        (("rds", "cluster"), ("rds", "subgrp")),
        # A DB subnet group holds its subnets.
        (("rds", "subgrp"), ("ec2", "subnet")),
        # An interface endpoint's network interfaces are in subnets and security groups.
        (("ec2", "vpc-endpoint"), ("ec2", "security-group")),
        (("ec2", "vpc-endpoint"), ("ec2", "subnet")),
        # A NAT gateway holds its elastic IP, which keeps the internet gateway attached.
        (("ec2", "natgateway"), ("ec2", "elastic-ip")),
        (("ec2", "elastic-ip"), ("ec2", "internet-gateway")),
        # A route table goes once no subnet is associated with it.
        (("ec2", "subnet"), ("ec2", "route-table")),
        # The VPC goes after everything in it.
        (("ec2", "security-group"), ("ec2", "vpc")),
        (("ec2", "internet-gateway"), ("ec2", "vpc")),
        (("ec2", "route-table"), ("ec2", "vpc")),
        (("ec2", "vpc-flow-log"), ("ec2", "vpc")),
        (("ec2", "network-interface"), ("ec2", "subnet")),
        (("ec2", "instance"), ("ec2", "subnet")),
        (("lambda", "function"), ("ec2", "subnet")),
    ],
)
def test_vpc_and_rds_resources_go_before_what_they_use(first, then) -> None:
    """Each resource of a VPC goes before what EC2 or RDS won't delete while it is there."""
    assert DELETE_ORDER[first] < DELETE_ORDER[then]


def test_resource_without_class_is_not_checked() -> None:
    """A resource no class can check or delete is not checked, has no error, and isn't to be deleted."""
    plan = _plan(ORDERED_ARNS[:2], resource_factory=lambda arn: None if "ecs" in arn else MagicMock())

    unchecked = plan.targets[1]
    assert unchecked.state is DeletionState.NOT_CHECKED
    assert unchecked.last_error is None
    assert plan.not_checked == [unchecked]
    assert [t.arn for t in plan.to_delete] == ORDERED_ARNS[:1]


def test_resource_found_gone_is_already_gone() -> None:
    """A resource discovery found gone is already gone, without a class made for it, and isn't to be deleted."""
    found = [
        {"arn": ORDERED_ARNS[0], "tags": {}, "exists": True},
        {"arn": ORDERED_ARNS[1], "tags": {}, "exists": False},
    ]
    made: List[str] = []

    plan = DeletionPlan(found, lambda arn: made.append(arn) or MagicMock())

    assert plan.targets[1].state is DeletionState.GONE
    assert plan.gone == [plan.targets[1]]
    assert made == ORDERED_ARNS[:1]
    assert [t.arn for t in plan.to_delete] == ORDERED_ARNS[:1]


def test_confirm_asks_about_each_in_order_and_keeps_the_yes() -> None:
    """Each resource is asked about in deletion order; only those answered y stay to be deleted."""
    plan = _plan(list(reversed(ORDERED_ARNS[:3])))
    asked: List[str] = []
    answers = iter(["y", "n", "YES "])

    def _ask(text: str) -> str:
        asked.append(text)
        return next(answers)

    assert plan.confirm(_ask, lambda line: None) is True
    assert len(asked) == 3
    assert [t.arn for t in plan.to_delete] == [ORDERED_ARNS[0], ORDERED_ARNS[2]]
    assert plan.targets[1].state is DeletionState.SKIPPED


def test_confirm_quit_returns_false() -> None:
    """``q`` stops the questions, and the caller deletes nothing."""
    plan = _plan(ORDERED_ARNS[:3])
    answers = iter(["y", "q"])

    assert plan.confirm(lambda text: next(answers), lambda line: None) is False


def test_confirm_asks_only_about_what_can_be_deleted() -> None:
    """A resource no class can delete, or already gone, isn't shown or asked about; the others are numbered alone."""
    found = [{"arn": arn, "tags": {}, "exists": arn != ORDERED_ARNS[2]} for arn in ORDERED_ARNS[:4]]
    plan = DeletionPlan(found, lambda arn: None if ":service/" in arn else MagicMock())
    lines: List[str] = []

    assert plan.confirm(lambda text: "y", lines.append) is True
    assert lines == [f"[1/2] {ORDERED_ARNS[0]}", f"[2/2] {ORDERED_ARNS[3]}"]


def test_describe_prints_the_order() -> None:
    """The dry run's listing numbers the resources in deletion order, with their tags."""
    lines: List[str] = []
    _plan(list(reversed(ORDERED_ARNS[:2]))).describe(lines.append)

    assert lines[0] == f"   1. {ORDERED_ARNS[0]}"
    assert lines[1] == "    created_by: infrahouse/terraform-aws-pmm-ecs"
    assert f"   2. {ORDERED_ARNS[1]}" in lines


def test_describe_lists_resources_without_class_at_the_end() -> None:
    """The dry run numbers what would be deleted, then lists what no class can check, saying it may be gone."""
    plan = _plan(ORDERED_ARNS[:3], resource_factory=lambda arn: None if "ecs" in arn else MagicMock())
    lines: List[str] = []

    plan.describe(lines.append)

    assert lines == [
        f"   1. {ORDERED_ARNS[0]}",
        "    created_by: infrahouse/terraform-aws-pmm-ecs",
        "",
        "Not checked (2): no resource class to check whether they exist, or to delete them.",
        NOT_CHECKED_NOTE,
        f"  {ORDERED_ARNS[1]}",
        f"  {ORDERED_ARNS[2]}",
    ]


def test_summarize_lists_what_is_left_with_the_last_error() -> None:
    """
    The summary counts each outcome, then lists the failed resources with their errors under "Left", and the
    resources no class can check under their own heading.
    """
    plan = _plan(ORDERED_ARNS[:6], resource_factory=lambda arn: None if "capacity-provider" in arn else MagicMock())
    states = [
        DeletionState.DELETED,
        DeletionState.GONE,
        DeletionState.IN_PROGRESS,
        None,
        DeletionState.FAILED,
        DeletionState.SKIPPED,
    ]
    for target, state in zip(plan.targets, states):
        if state is not None:
            target.state = state
    plan.targets[4].last_error = "The instance is still running"
    lines: List[str] = []

    plan.summarize(lines.append)

    assert lines == [
        "Done. Deleted 1, already gone 1, deletion in progress 1, failed 1, skipped 1, not checked 1.",
        "\nLeft (1):",
        f"  {ORDERED_ARNS[4]}",
        "    The instance is still running",
        "\nNot checked (1): no resource class to check whether they exist, or to delete them.",
        NOT_CHECKED_NOTE,
        f"  {ORDERED_ARNS[3]}",
    ]


def test_summarize_without_failures_or_resources_without_class() -> None:
    """A clean run ends with the counts alone."""
    plan = _plan(ORDERED_ARNS[:1])
    plan.targets[0].state = DeletionState.DELETED
    lines: List[str] = []

    plan.summarize(lines.append)

    assert lines == ["Done. Deleted 1, already gone 0, deletion in progress 0, failed 0, skipped 0, not checked 0."]
