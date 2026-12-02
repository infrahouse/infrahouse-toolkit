"""Tests for the ``ih-aws`` group: the session it gives its commands."""

from unittest import mock

import boto3
from click.testing import CliRunner

from infrahouse_toolkit.cli.ih_aws import ih_aws
from infrahouse_toolkit.cli.ih_aws.tests.moto_asg import REGION

ADAPTIVE = {"mode": "adaptive", "total_max_attempts": 10}


def _session_given_to_resources_list() -> boto3.Session:
    """Run ``ih-aws resources list`` and return the session it got from the group."""
    with mock.patch(
        "infrahouse_toolkit.cli.ih_aws.cmd_resources.cmd_list.find_resources_by_tags", return_value=[]
    ) as find_resources:
        result = CliRunner().invoke(ih_aws, ["resources", "list", "-t", "created_by=infrahouse/test"])

    assert result.exit_code == 0, result.output
    return find_resources.call_args.args[0]


def test_session_creates_adaptive_clients(aws) -> None:  # pylint: disable=unused-argument
    """Clients the commands create from the group's session retry adaptively, in any region."""
    session = _session_given_to_resources_list()

    assert session.client("ecs").meta.config.retries == ADAPTIVE
    assert session.client("ec2", region_name="us-west-2").meta.config.retries == ADAPTIVE


def test_session_after_sso_login_creates_adaptive_clients(monkeypatch) -> None:
    """The session get_aws_session() returns, whichever way it was made (e.g. after an SSO login), is configured."""
    monkeypatch.delenv("AWS_RETRY_MODE", raising=False)
    monkeypatch.delenv("AWS_MAX_ATTEMPTS", raising=False)
    sso_session = boto3.Session(aws_access_key_id="testing", aws_secret_access_key="testing", region_name=REGION)

    with mock.patch("infrahouse_toolkit.cli.ih_aws.get_aws_session", return_value=sso_session), mock.patch(
        "infrahouse_toolkit.cli.ih_aws.setup_logging"
    ):
        session = _session_given_to_resources_list()

    assert session is sso_session
    assert session.client("ecs").meta.config.retries == ADAPTIVE
