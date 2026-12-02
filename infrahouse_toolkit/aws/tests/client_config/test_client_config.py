"""
Tests for :class:`infrahouse_toolkit.aws.client_config.AWSClientConfig`.

A client's retry configuration is what ``client.meta.config.retries`` says: botocore builds the client's retry
handler from it.
"""

import inspect
from typing import Callable
from unittest import mock

import boto3
import pytest
from botocore.config import Config
from infrahouse_core.aws import get_client, get_resource

from infrahouse_toolkit.aws.client_config import AWSClientConfig
from infrahouse_toolkit.aws.ebs_volume import EBSVolume
from infrahouse_toolkit.aws.resource_discovery import (
    ECSCapacityProvider,
    ECSCluster,
    ECSService,
    ECSTaskDefinition,
    KeyPair,
    LaunchTemplate,
    NetworkInterface,
    SecurityGroupRule,
    resource_for_arn,
)

ACCOUNT = "123456789012"
REGION = "us-east-1"
ADAPTIVE = {"mode": "adaptive", "total_max_attempts": 10}
OTHER_REGION = "us-west-2"


def _retries(client) -> dict:
    return client.meta.config.retries


def test_unconfigured_session_uses_botocore_default(plain_session) -> None:
    """Without the configuration a client gets botocore's default, which isn't adaptive."""
    assert _retries(plain_session.client("ecs"))["mode"] != "adaptive"


def test_session_clients_are_adaptive(plain_session) -> None:
    """Every client created from the configured session is adaptive, with the configured attempts."""
    session = AWSClientConfig.apply(plain_session)

    assert session is plain_session
    assert _retries(session.client("ecs")) == ADAPTIVE
    assert _retries(session.client("ec2", region_name=OTHER_REGION)) == ADAPTIVE


def test_session_resources_are_adaptive(plain_session) -> None:
    """A resource's client is created from the session too."""
    AWSClientConfig.apply(plain_session)

    assert _retries(plain_session.resource("dynamodb").meta.client) == ADAPTIVE


@pytest.mark.skipif(
    "session" not in inspect.signature(get_client).parameters,
    reason="get_client() and get_resource() take session= since infrahouse-core 1.7.0",
)
def test_core_get_client_and_get_resource_with_session(plain_session) -> None:
    """infrahouse-core's get_client() and get_resource() use a given session as it is, without role_arn."""
    AWSClientConfig.apply(plain_session)

    assert _retries(get_client("sns", session=plain_session)) == ADAPTIVE
    assert _retries(get_client("sns", region=OTHER_REGION, session=plain_session)) == ADAPTIVE
    assert _retries(get_resource("s3", session=plain_session).meta.client) == ADAPTIVE


def test_apply_keeps_other_settings(plain_session) -> None:
    """Settings already in the session's default client config are kept; the retry settings are replaced."""
    # pylint: disable=protected-access
    plain_session._session.set_default_client_config(
        Config(connect_timeout=7, user_agent_extra="ih-test", retries={"mode": "legacy", "max_attempts": 2})
    )

    AWSClientConfig.apply(plain_session)

    config = plain_session.client("ecs").meta.config
    assert config.connect_timeout == 7
    assert "ih-test" in config.user_agent_extra
    assert config.retries == ADAPTIVE


def test_apply_twice(plain_session) -> None:
    """Applying the configuration again changes nothing."""
    AWSClientConfig.apply(AWSClientConfig.apply(plain_session))

    assert _retries(plain_session.client("ecs")) == ADAPTIVE


def test_overrides_environment_settings(monkeypatch, plain_session) -> None:
    """AWS_RETRY_MODE and AWS_MAX_ATTEMPTS would apply to a plain session, but the configuration takes precedence."""
    monkeypatch.setenv("AWS_RETRY_MODE", "legacy")
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "2")
    assert _retries(boto3.Session(region_name=REGION).client("ecs")) == {"mode": "legacy", "total_max_attempts": 2}

    AWSClientConfig.apply(plain_session)

    assert _retries(plain_session.client("ecs")) == ADAPTIVE


def test_client_from_session_inherits(plain_session) -> None:
    """With a session, client() creates the client from it, in the given region."""
    AWSClientConfig.apply(plain_session)

    client = AWSClientConfig.client("ecs", session=plain_session, region=OTHER_REGION)

    assert _retries(client) == ADAPTIVE
    assert client.meta.region_name == OTHER_REGION


def test_client_from_unconfigured_session_keeps_its_config(plain_session) -> None:
    """client() doesn't configure a given session: the session's own configuration is the caller's."""
    assert _retries(AWSClientConfig.client("ecs", session=plain_session))["mode"] != "adaptive"


def test_client_without_session() -> None:
    """Without a session, client() passes the configuration to boto3's default session explicitly."""
    with mock.patch("infrahouse_toolkit.aws.client_config.boto3.client") as boto3_client:
        AWSClientConfig.client("ecs", region=REGION)

    boto3_client.assert_called_once()
    assert boto3_client.call_args.args == ("ecs",)
    assert boto3_client.call_args.kwargs["region_name"] == REGION
    assert boto3_client.call_args.kwargs["config"].retries == ADAPTIVE


@pytest.mark.parametrize(
    "wrapper",
    [
        lambda session: ECSTaskDefinition(
            f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/x:1", region=REGION, session=session
        ),
        lambda session: ECSService("cluster", "service", region=REGION, session=session),
        lambda session: ECSCluster("cluster", region=REGION, session=session),
        lambda session: ECSCapacityProvider("provider", region=REGION, session=session),
        lambda session: LaunchTemplate("lt-0123456789abcdef0", region=REGION, session=session),
        lambda session: KeyPair("key-0123456789abcdef0", region=REGION, session=session),
        lambda session: NetworkInterface("eni-0123456789abcdef0", region=REGION, session=session),
        lambda session: SecurityGroupRule("sgr-0123456789abcdef0", region=REGION, session=session),
        lambda session: EBSVolume("vol-0123456789abcdef0", region=REGION, session=session),
    ],
    ids=[
        "ECSTaskDefinition",
        "ECSService",
        "ECSCluster",
        "ECSCapacityProvider",
        "LaunchTemplate",
        "KeyPair",
        "NetworkInterface",
        "SecurityGroupRule",
        "EBSVolume",
    ],
)
@pytest.mark.parametrize("with_session", [True, False], ids=["session", "no-session"])
def test_toolkit_wrappers_are_adaptive(plain_session, wrapper: Callable, with_session: bool) -> None:
    """The toolkit's wrappers get the configuration from the session, or, without one, explicitly."""
    AWSClientConfig.apply(plain_session)

    resource = wrapper(plain_session if with_session else None)

    assert _retries(resource._client) == ADAPTIVE  # pylint: disable=protected-access


@pytest.mark.parametrize(
    "arn, client_of",
    [
        (f"arn:aws:ec2:{REGION}:{ACCOUNT}:security-group/sg-0123456789abcdef0", lambda r: r._client),
        (f"arn:aws:sns:{REGION}:{ACCOUNT}:topic", lambda r: r._client),
        (f"arn:aws:ec2:{REGION}:{ACCOUNT}:instance/i-0123456789abcdef0", lambda r: r.ec2_client),
        (
            f"arn:aws:autoscaling:{REGION}:{ACCOUNT}:autoScalingGroup:11111111-2222-3333-4444-555555555555:"
            "autoScalingGroupName/group",
            lambda r: r._autoscaling_client,
        ),
        (f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:name-AbCdEf", lambda r: r._client()),
        ("arn:aws:route53:::hostedzone/Z0123456789ABCDEFGHIJ", lambda r: r._client),
        (f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/x:1", lambda r: r._client),
    ],
    ids=["SecurityGroup", "SNSTopic", "EC2Instance", "ASG", "OwnedSecret", "Zone", "ECSTaskDefinition"],
)
def test_resource_for_arn_clients_are_adaptive(plain_session, arn: str, client_of: Callable) -> None:
    """
    The classes ``ih-aws resources delete`` gets from resource_for_arn() with the session, infrahouse-core's
    included, create their clients from it and are adaptive.
    """
    AWSClientConfig.apply(plain_session)

    resource = resource_for_arn(arn, region=REGION, session=plain_session)

    assert _retries(client_of(resource)) == ADAPTIVE
