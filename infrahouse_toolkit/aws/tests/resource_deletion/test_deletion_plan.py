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
    f"arn:aws:elasticloadbalancing:{REGION}:{ACCOUNT}:listener-rule/app/pmm/50dc6c495c0c9188/f2f7dc8efc522ab2/9683",
    f"arn:aws:elasticloadbalancing:{REGION}:{ACCOUNT}:listener/app/pmm/50dc6c495c0c9188/f2f7dc8efc522ab2",
    f"arn:aws:elasticloadbalancing:{REGION}:{ACCOUNT}:loadbalancer/app/pmm/50dc6c495c0c9188",
    f"arn:aws:elasticloadbalancing:{REGION}:{ACCOUNT}:targetgroup/pmm-write/73e2d6bc24d8a067",
    f"arn:aws:elasticfilesystem:{REGION}:{ACCOUNT}:file-system/fs-0123456789abcdef0",
    f"arn:aws:ec2:{REGION}:{ACCOUNT}:natgateway/nat-0123456789abcdef0",
    f"arn:aws:ec2:{REGION}:{ACCOUNT}:network-interface/eni-0123456789abcdef0",
    f"arn:aws:ec2:{REGION}:{ACCOUNT}:volume/vol-0123456789abcdef0",
    f"arn:aws:ec2:{REGION}:{ACCOUNT}:security-group-rule/sgr-0123456789abcdef0",
    f"arn:aws:ec2:{REGION}:{ACCOUNT}:security-group/sg-0123456789abcdef0",
    f"arn:aws:ec2:{REGION}:{ACCOUNT}:launch-template/lt-0123456789abcdef0",
    f"arn:aws:ec2:{REGION}:{ACCOUNT}:key-pair/key-0123456789abcdef0",
    f"arn:aws:cloudfront::{ACCOUNT}:distribution/E1A2B3C4D5E6F7",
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


def test_resource_without_class_is_skipped() -> None:
    """A resource no class can delete is skipped, with the reason as its last error, and not to be deleted."""
    plan = _plan(ORDERED_ARNS[:2], resource_factory=lambda arn: None if "ecs" in arn else MagicMock())

    skipped = plan.targets[1]
    assert skipped.state is DeletionState.SKIPPED
    assert skipped.last_error == "no resource class available"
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


def test_confirm_doesnt_ask_about_a_resource_without_class() -> None:
    """A resource no class can delete is shown as skipped, without a question."""
    plan = _plan(ORDERED_ARNS[:2], resource_factory=lambda arn: None if "ecs" in arn else MagicMock())
    lines: List[str] = []

    assert plan.confirm(lambda text: "y", lines.append) is True
    assert "  SKIPPED: no resource class available\n" in lines


def test_describe_prints_the_order() -> None:
    """The dry run's listing numbers the resources in deletion order, with their tags."""
    lines: List[str] = []
    _plan(list(reversed(ORDERED_ARNS[:2]))).describe(lines.append)

    assert lines[0] == f"   1. {ORDERED_ARNS[0]}"
    assert lines[1] == "    created_by: infrahouse/terraform-aws-pmm-ecs"
    assert f"   2. {ORDERED_ARNS[1]}" in lines


def test_summarize_lists_what_is_left_with_the_last_error() -> None:
    """The summary counts each outcome, then lists the failed and the unclassed resources with their errors."""
    plan = _plan(ORDERED_ARNS[:5], resource_factory=lambda arn: None if "capacity-provider" in arn else MagicMock())
    states = [DeletionState.DELETED, DeletionState.GONE, DeletionState.IN_PROGRESS, None, DeletionState.FAILED]
    for target, state in zip(plan.targets, states):
        if state is not None:
            target.state = state
    plan.targets[4].last_error = "The instance is still running"
    lines: List[str] = []

    plan.summarize(lines.append)

    assert lines[0] == ("Done. Deleted 1, already gone 1, deletion in progress 1, failed 1, skipped 1.")
    assert lines[1:] == [
        "\nLeft (2):",
        f"  {ORDERED_ARNS[3]}",
        "    no resource class available",
        f"  {ORDERED_ARNS[4]}",
        "    The instance is still running",
    ]
