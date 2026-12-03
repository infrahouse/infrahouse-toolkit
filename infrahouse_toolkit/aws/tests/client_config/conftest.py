"""Fixtures for the client configuration tests: sessions that never reach AWS."""

import boto3
import pytest


@pytest.fixture(autouse=True)
def _no_retry_settings(monkeypatch) -> None:
    """No retry settings from the environment or a config file: what a test sets is what it gets."""
    for name in ("AWS_RETRY_MODE", "AWS_MAX_ATTEMPTS", "AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")


@pytest.fixture(name="plain_session")
def _plain_session() -> boto3.Session:
    """A session with static placeholder credentials and no client configuration.  Creating clients needs no AWS."""
    return boto3.Session(aws_access_key_id="testing", aws_secret_access_key="testing", region_name="us-east-1")
