"""Tests for :class:`infrahouse_toolkit.aws.owned_secret.OwnedSecret`."""

import logging
import pickle
from typing import Dict
from unittest import mock
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError
from infrahouse_core.aws import Secret
from infrahouse_core.aws.exceptions import IHAWSException

from infrahouse_toolkit.aws.exceptions import (
    IHSecretOwnerRoleDenied,
    IHSecretOwnerRoleError,
)
from infrahouse_toolkit.aws.owned_secret import OWNER_SESSION_NAME, OwnedSecret

ACCOUNT = "123456789012"
REGION = "us-east-1"
SECRET_ARN = f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:pmm-test-87fd45de/mysql-credentials-CtsYTm"
OWNER = f"arn:aws:iam::{ACCOUNT}:role/pmm-ecs-tester"
CALLER = f"arn:aws:sts::{ACCOUNT}:assumed-role/AWSReservedSSO_AWSAdministratorAccess_0123456789abcdef/admin"
# What Secrets Manager says when the infrahouse/secret/aws module's resource policy denies the caller.
RESOURCE_POLICY_DENY = (
    f"User: {CALLER} is not authorized to perform: secretsmanager:DeleteSecret on resource: {SECRET_ARN} "
    "with an explicit deny in a resource-based policy"
)
CREDENTIALS = {
    "AccessKeyId": "ASIAEXAMPLEEXAMPLE00",
    "SecretAccessKey": "example-secret-access-key",
    "SessionToken": "example-session-token",
}


def _error(code: str, message: str, operation: str = "DeleteSecret") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


def _session(clients: Dict[str, MagicMock]) -> MagicMock:
    session = MagicMock()
    session.client.side_effect = lambda service, **_: clients[service]
    return session


@pytest.fixture(name="secretsmanager")
def _secretsmanager() -> MagicMock:
    """The --aws-profile session's Secrets Manager client.  The secret isn't scheduled for deletion."""
    client = MagicMock()
    client.describe_secret.return_value = {"ARN": SECRET_ARN, "Name": "pmm-test-87fd45de/mysql-credentials"}
    return client


@pytest.fixture(name="sts")
def _sts() -> MagicMock:
    """The --aws-profile session's STS client: assuming a role works."""
    client = MagicMock()
    client.assume_role.return_value = {"Credentials": CREDENTIALS}
    return client


@pytest.fixture(name="session")
def _profile_session(secretsmanager, sts) -> MagicMock:
    return _session({"secretsmanager": secretsmanager, "sts": sts})


@pytest.fixture(name="owner_secretsmanager")
def _owner_secretsmanager() -> MagicMock:
    """The owner role's Secrets Manager client."""
    client = MagicMock()
    client.describe_secret.return_value = {"ARN": SECRET_ARN}
    return client


@pytest.fixture(name="owner_session_class")
def _owner_session_class(owner_secretsmanager):
    """``boto3.Session`` as OwnedSecret calls it with the owner role's credentials."""
    with mock.patch("infrahouse_toolkit.aws.owned_secret.boto3.Session") as session_class:
        session_class.return_value = _session({"secretsmanager": owner_secretsmanager})
        yield session_class


def test_is_a_secret(session) -> None:
    """``exists``, ``arn`` and the rest are core's: OwnedSecret only changes ``delete()``."""
    assert isinstance(OwnedSecret(SECRET_ARN, region=REGION, session=session), Secret)


def test_delete_forces_by_default(session, secretsmanager, sts) -> None:
    """A secret is deleted without a recovery window, as the --aws-profile session, with no role assumed."""
    OwnedSecret(SECRET_ARN, region=REGION, session=session, owner=OWNER).delete()

    secretsmanager.delete_secret.assert_called_once_with(SecretId=SECRET_ARN, ForceDeleteWithoutRecovery=True)
    sts.assume_role.assert_not_called()


def test_delete_without_force_schedules_the_deletion(session, secretsmanager) -> None:
    """With force=False the secret gets the default recovery window."""
    OwnedSecret(SECRET_ARN, region=REGION, session=session, force=False).delete()

    secretsmanager.delete_secret.assert_called_once_with(SecretId=SECRET_ARN)


def test_delete_force_finishes_a_scheduled_deletion(session, secretsmanager) -> None:
    """
    A secret an earlier run scheduled for deletion still exists (DescribeSecret returns it with DeletedDate), and
    a forced delete by its full ARN deletes it at once: a rerun finishes it.
    """
    secretsmanager.describe_secret.return_value = {"ARN": SECRET_ARN, "DeletedDate": "2026-12-01T00:00:00Z"}
    secret = OwnedSecret(SECRET_ARN, region=REGION, session=session)

    assert secret.exists
    secret.delete()

    secretsmanager.delete_secret.assert_called_once_with(SecretId=SECRET_ARN, ForceDeleteWithoutRecovery=True)


def test_delete_without_force_leaves_a_scheduled_deletion(session, secretsmanager) -> None:
    """
    Without force, a secret already scheduled for deletion is left as it is: Secrets Manager refuses to delete it
    again (InvalidRequestException), and its deletion is already on the way.
    """
    secretsmanager.describe_secret.return_value = {"ARN": SECRET_ARN, "DeletedDate": "2026-12-01T00:00:00Z"}

    OwnedSecret(SECRET_ARN, region=REGION, session=session, force=False).delete()

    secretsmanager.delete_secret.assert_not_called()


def test_denied_by_resource_policy_retries_as_owner(
    session, secretsmanager, sts, owner_secretsmanager, owner_session_class, caplog
) -> None:
    """
    The issue's case: the module's resource policy denies the admin.  The delete is retried once as the owner
    role, assumed with the --aws-profile session's STS client, and that is logged.
    """
    secretsmanager.delete_secret.side_effect = _error("AccessDeniedException", RESOURCE_POLICY_DENY)

    with caplog.at_level(logging.INFO, logger="infrahouse_toolkit.aws.owned_secret"):
        OwnedSecret(SECRET_ARN, region=REGION, session=session, owner=OWNER).delete()

    secretsmanager.delete_secret.assert_called_once_with(SecretId=SECRET_ARN, ForceDeleteWithoutRecovery=True)
    sts.assume_role.assert_called_once_with(RoleArn=OWNER, RoleSessionName=OWNER_SESSION_NAME)
    owner_session_class.assert_called_once_with(
        aws_access_key_id=CREDENTIALS["AccessKeyId"],
        aws_secret_access_key=CREDENTIALS["SecretAccessKey"],
        aws_session_token=CREDENTIALS["SessionToken"],
        region_name=REGION,
    )
    owner_secretsmanager.delete_secret.assert_called_once_with(SecretId=SECRET_ARN, ForceDeleteWithoutRecovery=True)
    assert f"Deleting secret {SECRET_ARN} as its owner role {OWNER}" in caplog.text


@pytest.mark.parametrize(
    "owner",
    [
        f"arn:aws:iam::{ACCOUNT}:role/a/b/c",
        f"arn:aws:iam::{ACCOUNT}:role/aws-reserved/sso.amazonaws.com/AWSReservedSSO_AWSAdministratorAccess_0123456789abcdef",
        f"arn:aws:iam::{ACCOUNT}:role/aws-reserved/sso.amazonaws.com/us-west-2/AWSReservedSSO_ReadOnly_0123456789abcdef",
    ],
    ids=["path", "sso", "sso-regional"],
)
def test_owner_role_with_a_path_is_assumed(
    session, secretsmanager, sts, owner_secretsmanager, owner_session_class, owner: str
) -> None:
    """
    The module's owner tag is the creating role's ARN, path included: a secret created from an SSO session is
    owned by a role under aws-reserved/sso.amazonaws.com/.  That exact ARN is assumed.
    """
    secretsmanager.delete_secret.side_effect = _error("AccessDeniedException", RESOURCE_POLICY_DENY)

    OwnedSecret(SECRET_ARN, region=REGION, session=session, owner=owner).delete()

    sts.assume_role.assert_called_once_with(RoleArn=owner, RoleSessionName=OWNER_SESSION_NAME)
    owner_secretsmanager.delete_secret.assert_called_once_with(SecretId=SECRET_ARN, ForceDeleteWithoutRecovery=True)
    owner_session_class.assert_called_once()


def test_denied_by_resource_policy_without_force_retries_as_owner(
    session, secretsmanager, owner_secretsmanager, owner_session_class
) -> None:
    """
    Without force, the resource policy denies DescribeSecret too: the owner role checks for a scheduled deletion
    and schedules it.
    """
    secretsmanager.describe_secret.side_effect = _error(
        "AccessDeniedException", RESOURCE_POLICY_DENY.replace("DeleteSecret", "DescribeSecret"), "DescribeSecret"
    )

    OwnedSecret(SECRET_ARN, region=REGION, session=session, owner=OWNER, force=False).delete()

    secretsmanager.delete_secret.assert_not_called()
    owner_secretsmanager.delete_secret.assert_called_once_with(SecretId=SECRET_ARN)
    owner_session_class.assert_called_once()


def test_denied_message_matches_across_line_breaks_and_case(
    session, secretsmanager, owner_secretsmanager, owner_session_class
) -> None:
    """The match doesn't depend on how the message is wrapped or capitalized."""
    secretsmanager.delete_secret.side_effect = _error(
        "AccessDeniedException", "User: x is not authorized ... with an Explicit Deny in a\n  resource-based policy"
    )

    OwnedSecret(SECRET_ARN, region=REGION, session=session, owner=OWNER).delete()

    owner_secretsmanager.delete_secret.assert_called_once()
    owner_session_class.assert_called_once()


@pytest.mark.parametrize(
    "error",
    [
        _error(
            "AccessDeniedException",
            f"User: {CALLER} is not authorized to perform: secretsmanager:DeleteSecret on resource: {SECRET_ARN} "
            "with an explicit deny in an identity-based policy",
        ),
        _error(
            "AccessDeniedException",
            f"User: {CALLER} is not authorized to perform: secretsmanager:DeleteSecret on resource: {SECRET_ARN} "
            "because no identity-based policy allows the secretsmanager:DeleteSecret action",
        ),
        _error("InvalidRequestException", "You can't perform this operation on the secret because it was deleted."),
    ],
    ids=["identity-policy-deny", "no-allow", "other-error"],
)
def test_other_errors_are_not_retried_as_owner(session, secretsmanager, sts, error: ClientError) -> None:
    """Only a deny from the resource policy makes the owner role worth trying; any other error is raised."""
    secretsmanager.delete_secret.side_effect = error

    with pytest.raises(ClientError) as exc_info:
        OwnedSecret(SECRET_ARN, region=REGION, session=session, owner=OWNER).delete()

    assert exc_info.value is error
    sts.assume_role.assert_not_called()


def test_denied_without_owner_tag_fails_with_a_clear_message(session, secretsmanager, sts) -> None:
    """A secret its resource policy protects, with no owner tag, fails: only a principal of its policy can go on."""
    secretsmanager.delete_secret.side_effect = _error("AccessDeniedException", RESOURCE_POLICY_DENY)

    with pytest.raises(IHSecretOwnerRoleError) as exc_info:
        OwnedSecret(SECRET_ARN, region=REGION, session=session).delete()

    assert isinstance(exc_info.value, IHAWSException)
    message = str(exc_info.value)
    assert SECRET_ARN in message
    assert "no owner tag" in message
    assert "admins list" in message
    sts.assume_role.assert_not_called()


@pytest.mark.parametrize(
    "owner",
    [
        "arn:aws:iam::210987654321:role/pmm-ecs-tester",
        f"arn:aws:iam::{ACCOUNT}:user/pmm-ecs-tester",
        f"arn:aws-us-gov:iam::{ACCOUNT}:role/pmm-ecs-tester",
        f"arn:aws:sts::{ACCOUNT}:assumed-role/pmm-ecs-tester/session",
        "pmm-ecs-tester",
        f"arn:aws:iam::{ACCOUNT}:role/pmm-ecs-tester extra",
    ],
    ids=["other-account", "user", "other-partition", "assumed-role", "name-only", "trailing-text"],
)
def test_owner_tag_that_is_not_a_role_in_the_secrets_account_is_not_assumed(
    session, secretsmanager, sts, owner: str
) -> None:
    """
    The owner tag is data on the resource: only an IAM role ARN in the secret's own account is assumed.  Anything
    else fails the secret, naming the tag's value.
    """
    secretsmanager.delete_secret.side_effect = _error("AccessDeniedException", RESOURCE_POLICY_DENY)

    with pytest.raises(IHSecretOwnerRoleError) as exc_info:
        OwnedSecret(SECRET_ARN, region=REGION, session=session, owner=owner).delete()

    message = str(exc_info.value)
    assert repr(owner) in message
    assert f"IAM role in the secret's account {ACCOUNT}" in message
    assert "admins list" in message
    sts.assume_role.assert_not_called()


def test_owner_role_that_cant_be_assumed_fails_naming_the_role(session, secretsmanager, sts) -> None:
    """Done when: a secret whose owner role can't be assumed fails with a message naming that role."""
    secretsmanager.delete_secret.side_effect = _error("AccessDeniedException", RESOURCE_POLICY_DENY)
    assume_error = _error(
        "AccessDenied",
        f"User: {CALLER} is not authorized to perform: sts:AssumeRole on resource: {OWNER}",
        "AssumeRole",
    )
    sts.assume_role.side_effect = assume_error

    with pytest.raises(IHSecretOwnerRoleError) as exc_info:
        OwnedSecret(SECRET_ARN, region=REGION, session=session, owner=OWNER).delete()

    message = str(exc_info.value)
    assert f"Can't assume the owner role {OWNER} of secret {SECRET_ARN}" in message
    assert "not authorized to perform: sts:AssumeRole" in message
    assert "needs that role or a principal in the secret's admins list" in message
    assert exc_info.value.owner == OWNER
    assert exc_info.value.__cause__ is assume_error


def test_owner_denied_raises_owner_role_denied(
    session, secretsmanager, owner_secretsmanager, owner_session_class
) -> None:
    """
    When the owner role is denied the delete too, IHSecretOwnerRoleDenied names the role: still the owner's
    AccessDeniedException, chained to it.  One retry only.
    """
    secretsmanager.delete_secret.side_effect = _error("AccessDeniedException", RESOURCE_POLICY_DENY)
    owner_message = RESOURCE_POLICY_DENY.replace(CALLER, OWNER)
    owner_error = _error("AccessDeniedException", owner_message)
    owner_secretsmanager.delete_secret.side_effect = owner_error

    with pytest.raises(IHSecretOwnerRoleDenied) as exc_info:
        OwnedSecret(SECRET_ARN, region=REGION, session=session, owner=OWNER).delete()

    error = exc_info.value
    assert isinstance(error, ClientError)
    assert isinstance(error, IHAWSException)
    assert error.response["Error"]["Code"] == "AccessDeniedException"
    assert error.operation_name == "DeleteSecret"
    assert error.response["Error"]["Message"] == (
        f"The owner role {OWNER} of secret {SECRET_ARN} is denied deleting it too: {owner_message}.  Deleting the "
        "secret needs a principal in the secret's admins list."
    )
    assert error.__cause__ is owner_error
    assert (error.secret_arn, error.owner) == (SECRET_ARN, OWNER)
    assert owner_secretsmanager.delete_secret.call_count == 1
    owner_session_class.assert_called_once()


def test_owner_role_denied_pickles() -> None:
    """IHSecretOwnerRoleDenied survives pickling as itself."""
    original = _error("AccessDeniedException", "denied")
    restored = pickle.loads(pickle.dumps(IHSecretOwnerRoleDenied(original, secret_arn=SECRET_ARN, owner=OWNER)))

    assert isinstance(restored, IHSecretOwnerRoleDenied)
    assert (restored.secret_arn, restored.owner) == (SECRET_ARN, OWNER)


def test_owner_delete_error_is_raised(session, secretsmanager, owner_secretsmanager, owner_session_class) -> None:
    """Another error of the owner role's delete is raised as it is: one retry only."""
    secretsmanager.delete_secret.side_effect = _error("AccessDeniedException", RESOURCE_POLICY_DENY)
    owner_error = _error("InternalServiceError", "Secrets Manager can't complete the request")
    owner_secretsmanager.delete_secret.side_effect = owner_error

    with pytest.raises(ClientError) as exc_info:
        OwnedSecret(SECRET_ARN, region=REGION, session=session, owner=OWNER).delete()

    assert exc_info.value is owner_error
    assert owner_secretsmanager.delete_secret.call_count == 1
    owner_session_class.assert_called_once()


def test_without_session_owner_role_is_assumed_from_the_default_session(owner_session_class) -> None:
    """Without a session, the role is assumed with the session core's get_session() gives for role_arn."""
    sts = MagicMock()
    sts.assume_role.return_value = {"Credentials": CREDENTIALS}
    secretsmanager = MagicMock()
    secretsmanager.delete_secret.side_effect = _error("AccessDeniedException", RESOURCE_POLICY_DENY)
    default_session = _session({"secretsmanager": secretsmanager, "sts": sts})

    with mock.patch(
        "infrahouse_toolkit.aws.owned_secret.get_session", return_value=default_session
    ) as get_session, mock.patch("infrahouse_core.aws.secretsmanager.get_client", return_value=secretsmanager):
        OwnedSecret(SECRET_ARN, region=REGION, owner=OWNER).delete()

    get_session.assert_called_once_with(role_arn=None, region=REGION)
    sts.assume_role.assert_called_once_with(RoleArn=OWNER, RoleSessionName=OWNER_SESSION_NAME)
    owner_session_class.assert_called_once()


def test_owner_session_clients_are_adaptive(session) -> None:
    """
    The owner role's session is a new session, made from the assumed credentials: it gets the client
    configuration of ``ih-aws``'s session too, so the retried delete is retried on throttling as well.
    """
    secret = OwnedSecret(SECRET_ARN, region=REGION, session=session, owner=OWNER)

    owner_session = secret._assume_owner()  # pylint: disable=protected-access

    assert owner_session.client("secretsmanager").meta.config.retries == {"mode": "adaptive", "total_max_attempts": 10}
    assert owner_session.region_name == REGION
