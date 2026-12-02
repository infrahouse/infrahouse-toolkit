"""
Tests for ``ih-aws resources list`` and ``ih-aws resources delete``.

Discovery runs against moto. Deletion tests stand in for the resource classes, to give the errors AWS gives.
"""

import importlib
from unittest import mock

import boto3
from botocore.exceptions import ClientError
from click.testing import CliRunner
from infrahouse_core.aws.exceptions import (
    IHEFSMountTargetsTimeout,
    IHSecurityGroupInUse,
)

from infrahouse_toolkit.aws.owned_secret import OwnedSecret
from infrahouse_toolkit.cli.ih_aws import ih_aws
from infrahouse_toolkit.cli.ih_aws.tests.moto_asg import REGION, MotoASG

CREATED_BY = "infrahouse/terraform-aws-pmm-ecs"
SG_ARN = "arn:aws:ec2:us-east-1:123456789012:security-group/sg-0abcdef1234567890"
EFS_ARN = "arn:aws:elasticfilesystem:us-east-1:123456789012:file-system/fs-0123456789abcdef0"
ALARM_ARN = "arn:aws:cloudwatch:us-east-1:123456789012:alarm:my-alarm"
ELB_PREFIX = "arn:aws:elasticloadbalancing:us-east-1:123456789012"
LB_ARN = f"{ELB_PREFIX}:loadbalancer/app/pmm/50dc6c495c0c9188"
LISTENER_ARN = f"{ELB_PREFIX}:listener/app/pmm/50dc6c495c0c9188/f2f7dc8efc522ab2"
TG_ARN = f"{ELB_PREFIX}:targetgroup/pmm-write/73e2d6bc24d8a067"
ASG_ARN = (
    "arn:aws:autoscaling:us-east-1:123456789012:autoScalingGroup:11111111-2222-3333-4444-555555555555:"
    "autoScalingGroupName/pmm"
)
SECRET_ARN = "arn:aws:secretsmanager:us-east-1:123456789012:secret:pmm-test-87fd45de/mysql-credentials-CtsYTm"
OWNER_ROLE = "arn:aws:iam::123456789012:role/pmm-ecs-tester"
RESOURCE_POLICY_DENY = (
    "User: arn:aws:sts::123456789012:assumed-role/AWSReservedSSO_AWSAdministratorAccess_0123456789abcdef/admin "
    f"is not authorized to perform: secretsmanager:DeleteSecret on resource: {SECRET_ARN} "
    "with an explicit deny in a resource-based policy"
)


class _Clock:
    """Monotonic time for the deleter, which moves only when it sleeps."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        """Move the clock."""
        self.now += seconds


def _tag_group(name: str, tags: dict) -> None:
    boto3.client("autoscaling", region_name=REGION).create_or_update_tags(
        Tags=[
            {
                "ResourceId": name,
                "ResourceType": "auto-scaling-group",
                "Key": key,
                "Value": value,
                "PropagateAtLaunch": True,
            }
            for key, value in tags.items()
        ]
    )


def _group_arn(name: str) -> str:
    groups = boto3.client("autoscaling", region_name=REGION).describe_auto_scaling_groups(AutoScalingGroupNames=[name])
    return groups["AutoScalingGroups"][0]["AutoScalingGroupARN"]


def test_list_shows_auto_scaling_group(image_id) -> None:
    """``resources list -t created_by=...`` shows the auto scaling group that carries the tag, and not others."""
    MotoASG(image_id, name="percona-pmm-test", size=1)
    _tag_group("percona-pmm-test", {"created_by": CREATED_BY, "cluster_id": "pmm-test"})
    MotoASG(image_id, name="other", size=1)
    _tag_group("other", {"created_by": "infrahouse/terraform-aws-other"})

    result = CliRunner().invoke(ih_aws, ["resources", "list", "-t", f"created_by={CREATED_BY}", "-o", "arns"])

    assert result.exit_code == 0, result.output
    assert _group_arn("percona-pmm-test") in result.output.splitlines()
    assert _group_arn("other") not in result.output


def test_list_key_only_and_value_filters_are_anded(image_id) -> None:
    """A group is listed only if it matches every filter, key-only filters included."""
    MotoASG(image_id, name="both", size=1)
    _tag_group("both", {"created_by": CREATED_BY, "cluster_id": "pmm-test"})
    MotoASG(image_id, name="one", size=1)
    _tag_group("one", {"created_by": CREATED_BY})

    result = CliRunner().invoke(
        ih_aws, ["resources", "list", "-t", f"created_by={CREATED_BY}", "-t", "cluster_id", "-o", "arns"]
    )

    assert result.exit_code == 0, result.output
    assert _group_arn("both") in result.output.splitlines()
    assert _group_arn("one") not in result.output


def test_delete_security_group_in_use_prints_what_holds_it() -> None:
    """The message of IHSecurityGroupInUse, which names the network interfaces, is what the output shows."""
    message = (
        "Security group sg-0abcdef1234567890 is in use by 1 network interface: "
        "eni-0bbbbbbbbbbbbbbbb (in-use, instance i-0123456789abcdef0)."
    )
    in_use = IHSecurityGroupInUse(
        message,
        ClientError({"Error": {"Code": "DependencyViolation", "Message": "has a dependent object"}}, "DeleteSG"),
        group_id="sg-0abcdef1234567890",
    )
    security_group = mock.MagicMock()
    security_group.delete.side_effect = in_use

    result = _delete([SG_ARN], {SG_ARN: security_group})

    assert result.exit_code == 1, result.output
    assert f"FAILED: {message}" in result.output
    assert "has a dependent object" not in result.output
    assert "Deleted 0, already gone 0, deletion in progress 0, failed 1, skipped 0." in result.output


def test_delete_efs_mount_targets_timeout_is_a_failure_and_the_run_goes_on() -> None:
    """An EFS file system whose mount targets don't go is reported as failed; the next resource is still deleted."""
    file_system = mock.MagicMock()
    file_system.delete.side_effect = IHEFSMountTargetsTimeout("Mount targets of fs-0123456789abcdef0 still there")
    alarm = mock.MagicMock()

    result = _delete([EFS_ARN, ALARM_ARN], {EFS_ARN: file_system, ALARM_ARN: alarm})

    assert result.exit_code == 1, result.output
    assert "FAILED: Mount targets of fs-0123456789abcdef0 still there" in result.output
    alarm.delete.assert_called_once_with()
    assert "Deleted 1, already gone 0, deletion in progress 0, failed 1, skipped 0." in result.output


def test_delete_goes_in_dependency_order() -> None:
    """A target group is deleted after its listener and load balancer, whatever order discovery returns."""
    calls = []
    resources = {}
    for arn in (TG_ARN, ALARM_ARN, LISTENER_ARN, LB_ARN):
        resources[arn] = mock.MagicMock()
        resources[arn].delete.side_effect = lambda arn=arn: calls.append(arn)

    result = _delete([TG_ARN, ALARM_ARN, LISTENER_ARN, LB_ARN], resources)

    assert result.exit_code == 0, result.output
    assert calls == [LISTENER_ARN, LB_ARN, TG_ARN, ALARM_ARN]
    assert "Deleted 4, already gone 0, deletion in progress 0, failed 0, skipped 0." in result.output


def test_delete_retries_what_failed_and_ends_with_what_is_left() -> None:
    """A failure is retried after a wait; what still fails is listed at the end with its last error."""
    security_group = mock.MagicMock()
    security_group.delete.side_effect = [
        ClientError({"Error": {"Code": "DependencyViolation", "Message": "has a dependent object"}}, "DeleteSG"),
        None,
    ]
    file_system = mock.MagicMock()
    file_system.delete.side_effect = IHEFSMountTargetsTimeout("Mount targets of fs-0123456789abcdef0 still there")

    sleep = mock.MagicMock()
    result = _delete(
        [SG_ARN, EFS_ARN, ALARM_ARN],
        {SG_ARN: security_group, EFS_ARN: file_system, ALARM_ARN: mock.MagicMock()},
        sleep=sleep,
    )

    assert result.exit_code == 1, result.output
    assert security_group.delete.call_count == 2
    # Retried until the default --max-wait of 900 s: passes at 0, 15, 45, then every 60 s up to 885 s.
    assert file_system.delete.call_count == 17
    assert [c.args for c in sleep.call_args_list[:3]] == [(15,), (30,), (60,)]
    assert "Deleted 2, already gone 0, deletion in progress 0, failed 1, skipped 0." in result.output
    assert result.output.endswith(f"Left (1):\n  {EFS_ARN}\n    Mount targets of fs-0123456789abcdef0 still there\n")


def test_delete_max_wait_zero_makes_one_pass() -> None:
    """With --max-wait 0, nothing is retried and nothing waits."""
    security_group = mock.MagicMock()
    security_group.delete.side_effect = ClientError(
        {"Error": {"Code": "DependencyViolation", "Message": "has a dependent object"}}, "DeleteSG"
    )

    sleep = mock.MagicMock()
    result = _delete(
        [ALARM_ARN, SG_ARN], {SG_ARN: security_group, ALARM_ARN: mock.MagicMock()}, "--max-wait", "0", sleep=sleep
    )

    assert result.exit_code == 1, result.output
    security_group.delete.assert_called_once_with()
    sleep.assert_not_called()
    assert "the --max-wait of 0 s is used up" in result.output


def test_delete_dry_run_prints_the_order() -> None:
    """--dry-run lists the resources in deletion order and deletes nothing."""
    resources = {arn: mock.MagicMock() for arn in (TG_ARN, LISTENER_ARN, LB_ARN)}

    result = _delete([TG_ARN, LISTENER_ARN, LB_ARN], resources, "--dry-run", yes=False)

    assert result.exit_code == 0, result.output
    assert result.output.index(f"1. {LISTENER_ARN}") < result.output.index(f"2. {LB_ARN}")
    assert result.output.index(f"2. {LB_ARN}") < result.output.index(f"3. {TG_ARN}")
    for resource in resources.values():
        resource.delete.assert_not_called()


def test_delete_interactive_asks_about_all_before_deleting() -> None:
    """Every question comes before the first deletion; only the confirmed resources are deleted, in order."""
    resources = {arn: mock.MagicMock() for arn in (TG_ARN, LISTENER_ARN, LB_ARN)}

    result = _delete([TG_ARN, LISTENER_ARN, LB_ARN], resources, yes=False, answers="y\nn\ny\n")

    assert result.exit_code == 0, result.output
    assert result.output.rindex("Delete this resource?") < result.output.index("Deleting 2 resource(s)")
    resources[LISTENER_ARN].delete.assert_called_once_with()
    resources[LB_ARN].delete.assert_not_called()
    resources[TG_ARN].delete.assert_called_once_with()
    assert "Deleted 2, already gone 0, deletion in progress 0, failed 0, skipped 1." in result.output


def test_delete_interactive_quit_deletes_nothing() -> None:
    """``q`` quits before anything is deleted, even after a yes."""
    resources = {arn: mock.MagicMock() for arn in (TG_ARN, LISTENER_ARN, LB_ARN)}

    result = _delete([TG_ARN, LISTENER_ARN, LB_ARN], resources, yes=False, answers="y\nq\n")

    assert result.exit_code == 0, result.output
    assert "nothing was deleted" in result.output
    for resource in resources.values():
        resource.delete.assert_not_called()


def test_delete_exit_status_is_0_when_deletion_is_in_progress() -> None:
    """A group already being deleted is no failure: the run exits 0."""
    session = mock.MagicMock()
    session.client.return_value.describe_auto_scaling_groups.return_value = {
        "AutoScalingGroups": [{"Status": "Delete in progress", "Instances": []}]
    }
    group = mock.MagicMock()

    result = _delete([ASG_ARN], {ASG_ARN: group}, session=session)

    assert result.exit_code == 0, result.output
    group.delete.assert_not_called()
    assert "deletion in progress 1, failed 0" in result.output


def test_delete_exit_status_is_0_for_a_resource_without_class() -> None:
    """A resource no class can delete is listed as left, but the run exits 0."""
    result = _delete([ALARM_ARN, SG_ARN], {ALARM_ARN: mock.MagicMock(), SG_ARN: None})

    assert result.exit_code == 0, result.output
    assert f"Left (1):\n  {SG_ARN}\n    no resource class available\n" in result.output


def test_delete_passes_secret_owner_tags_and_forces_secrets() -> None:
    """Each resource's class gets its discovered tags; secrets are force-deleted by default."""
    calls = []
    owner_tags = {"created_by": CREATED_BY, "owner": OWNER_ROLE}

    result = _delete([SECRET_ARN], {SECRET_ARN: mock.MagicMock()}, tags={SECRET_ARN: owner_tags}, factory_calls=calls)

    assert result.exit_code == 0, result.output
    assert [(arn, kwargs["tags"], kwargs["force_secrets"]) for arn, kwargs in calls] == [(SECRET_ARN, owner_tags, True)]


def test_delete_no_force_secrets() -> None:
    """--no-force-secrets reaches the secrets' class."""
    calls = []

    result = _delete([SECRET_ARN], {SECRET_ARN: mock.MagicMock()}, "--no-force-secrets", factory_calls=calls)

    assert result.exit_code == 0, result.output
    assert calls[0][1]["force_secrets"] is False


def test_delete_secret_denied_by_its_resource_policy_is_deleted_as_its_owner() -> None:
    """The issue's case: the admin is denied by the secret's resource policy; the owner role deletes the secret."""
    secretsmanager = mock.MagicMock()
    secretsmanager.delete_secret.side_effect = ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": RESOURCE_POLICY_DENY}}, "DeleteSecret"
    )
    sts = mock.MagicMock()
    sts.assume_role.return_value = {
        "Credentials": {"AccessKeyId": "ASIAEXAMPLE", "SecretAccessKey": "example", "SessionToken": "example"}
    }
    owner_secretsmanager = mock.MagicMock()
    profile = mock.MagicMock()
    profile.client.side_effect = lambda service, **_: {"secretsmanager": secretsmanager, "sts": sts}[service]
    secret = OwnedSecret(SECRET_ARN, region="us-east-1", session=profile, owner=OWNER_ROLE)

    with mock.patch("infrahouse_toolkit.aws.owned_secret.boto3.Session") as owner_session:
        owner_session.return_value.client.return_value = owner_secretsmanager
        result = _delete([SECRET_ARN], {SECRET_ARN: secret})

    assert result.exit_code == 0, result.output
    sts.assume_role.assert_called_once_with(RoleArn=OWNER_ROLE, RoleSessionName="ih-aws-resources-delete")
    owner_secretsmanager.delete_secret.assert_called_once_with(SecretId=SECRET_ARN, ForceDeleteWithoutRecovery=True)
    assert "Deleted 1, already gone 0, deletion in progress 0, failed 0, skipped 0." in result.output


def test_delete_secret_whose_owner_role_cant_be_assumed_fails_naming_the_role() -> None:
    """Done when: a secret whose owner role can't be assumed fails with a message naming that role; the run goes on."""
    secretsmanager = mock.MagicMock()
    secretsmanager.delete_secret.side_effect = ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": RESOURCE_POLICY_DENY}}, "DeleteSecret"
    )
    sts = mock.MagicMock()
    sts.assume_role.side_effect = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "not authorized to perform: sts:AssumeRole"}}, "AssumeRole"
    )
    profile = mock.MagicMock()
    profile.client.side_effect = lambda service, **_: {"secretsmanager": secretsmanager, "sts": sts}[service]
    secret = OwnedSecret(SECRET_ARN, region="us-east-1", session=profile, owner=OWNER_ROLE)
    alarm = mock.MagicMock()

    result = _delete([SECRET_ARN, ALARM_ARN], {SECRET_ARN: secret, ALARM_ARN: alarm}, "--max-wait", "0")

    assert result.exit_code == 1, result.output
    assert f"FAILED: Can't assume the owner role {OWNER_ROLE} of secret {SECRET_ARN}" in result.output
    assert "a principal in the secret's admins list" in result.output
    alarm.delete.assert_called_once_with()
    assert "Deleted 1, already gone 0, deletion in progress 0, failed 1, skipped 0." in result.output


def test_delete_no_force_secrets_reports_a_scheduled_secret_as_in_progress() -> None:
    """
    With --no-force-secrets, a rerun over a secret an earlier run scheduled for deletion reports it as deletion in
    progress, not as deleted, and doesn't call DeleteSecret.
    """
    secretsmanager = mock.MagicMock()
    secretsmanager.describe_secret.return_value = {"ARN": SECRET_ARN, "DeletedDate": "2026-12-01T00:00:00Z"}
    profile = mock.MagicMock()
    profile.client.return_value = secretsmanager
    secret = OwnedSecret(SECRET_ARN, region="us-east-1", session=profile, owner=OWNER_ROLE, force=False)

    result = _delete([SECRET_ARN], {SECRET_ARN: secret}, "--no-force-secrets")

    assert result.exit_code == 0, result.output
    assert "Deletion already in progress." in result.output
    assert "Deleted 0, already gone 0, deletion in progress 1, failed 0, skipped 0." in result.output
    secretsmanager.delete_secret.assert_not_called()


def _delete(
    arns: list,
    resources: dict,
    *options: str,
    yes: bool = True,
    answers: str = None,
    sleep: mock.MagicMock = None,
    session: mock.MagicMock = None,
    tags: dict = None,
    factory_calls: list = None,
):
    """
    Run ``resources delete`` over *arns*, with ``resource_for_arn`` returning *resources* by ARN.

    :param options: More options for the command.
    :param yes: Pass ``-y``.
    :param answers: What the user types at the prompts.
    :param sleep: Stands in for the deleter's sleep, so that no test waits.  It moves the deleter's clock.
    :param session: The AWS session the command gets.
    :param tags: Discovered tags by ARN; default: the ``created_by`` tag.
    :param factory_calls: If given, ``resource_for_arn``'s calls are appended to it, as ``(arn, kwargs)``.
    """
    clock = _Clock()
    sleep = sleep or mock.MagicMock()
    sleep.side_effect = clock.sleep
    tags = tags or {}
    found = [{"arn": arn, "tags": tags.get(arn, {"created_by": CREATED_BY}), "exists": True} for arn in arns]
    calls = factory_calls if factory_calls is not None else []
    # Patched on the module object: by dotted path, Python 3.10's mock resolves ih_aws.cmd_resources to the click
    # group of that name, not to the package.
    module = importlib.import_module("infrahouse_toolkit.cli.ih_aws.cmd_resources.cmd_delete")
    with mock.patch.object(module, "find_resources_by_tags", return_value=found), mock.patch.object(
        module, "resource_for_arn", side_effect=lambda arn, **kwargs: calls.append((arn, kwargs)) or resources[arn]
    ), mock.patch("infrahouse_toolkit.cli.ih_aws.setup_logging"), mock.patch(
        "infrahouse_toolkit.cli.ih_aws.get_aws_session", return_value=session or mock.MagicMock()
    ), mock.patch(
        "infrahouse_toolkit.aws.resource_deletion.sleep", sleep
    ), mock.patch(
        "infrahouse_toolkit.aws.resource_deletion.monotonic", clock
    ):
        args = ["resources", "delete", "-t", f"created_by={CREATED_BY}", *options] + (["-y"] if yes else [])
        return CliRunner().invoke(ih_aws, args, input=answers)
