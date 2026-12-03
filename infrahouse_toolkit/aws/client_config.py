"""
:class:`AWSClientConfig`, the botocore client configuration ``ih-aws`` makes its AWS clients with.

A throttled call (``ThrottlingException``, "Rate exceeded") is a short-lived condition of the API, not of the
resource: the client retries it, so it never reaches the caller as a failure.  botocore's ``adaptive`` retry mode
does that with exponential backoff and, once a client has been throttled, a client-side rate limit on its calls.

The configuration is set once on the session, as its default client config: every client created from the session
afterwards gets it, the clients of infrahouse-core's classes (``session.client(...)``,
``get_client(..., session=session)`` without ``role_arn``) included.  A session made from other credentials, such as
core's ``get_session(role_arn=..., session=session)``, is a new session and doesn't inherit it.
"""

from typing import Optional

import boto3
from botocore.client import BaseClient
from botocore.config import Config

# botocore's retry mode for the clients: standard retries plus a client-side rate limit after throttling.
RETRY_MODE = "adaptive"

# Attempts per call in all: the first one and up to nine retries.
TOTAL_MAX_ATTEMPTS = 10


class AWSClientConfig:
    """
    The retry configuration of the clients ``ih-aws`` creates.

    It overrides the retry settings of the environment and the AWS config file (``AWS_RETRY_MODE``,
    ``AWS_MAX_ATTEMPTS``, ``retry_mode``, ``max_attempts``): an explicit client config takes precedence over them in
    botocore.
    """

    @classmethod
    def apply(cls, session: boto3.Session) -> boto3.Session:
        """
        Make *session* create every client with the retry configuration.

        The configuration is merged into the session's default client config, so other settings in it are kept.
        Clients created before the call keep their configuration.

        :param session: The session to configure.
        :return: *session*, configured.
        """
        botocore_session = session._session  # pylint: disable=protected-access
        current = botocore_session.get_default_client_config()
        botocore_session.set_default_client_config(cls.config() if current is None else current.merge(cls.config()))
        return session

    @classmethod
    def client(
        cls, service_name: str, session: Optional[boto3.Session] = None, region: Optional[str] = None
    ) -> BaseClient:
        """
        A client for *service_name*, created from *session*, or with the retry configuration without one.

        A client from *session* gets the session's own configuration: :meth:`apply` sets the retry configuration
        there.  Without a session the client comes from boto3's default session, which nothing configures, so the
        retry configuration is passed to it explicitly.

        :param service_name: AWS service, e.g. ``ecs``.
        :param session: Session to create the client from.
        :param region: Region of the client.  If None, the session's, or botocore's resolution without a session.
        :return: The client.
        """
        if session is not None:
            return session.client(service_name, region_name=region)
        return boto3.client(service_name, region_name=region, config=cls.config())

    @staticmethod
    def config() -> Config:
        """
        The client configuration: ``adaptive`` retries, :data:`TOTAL_MAX_ATTEMPTS` attempts per call.

        :return: A new ``Config``.
        """
        return Config(retries={"mode": RETRY_MODE, "total_max_attempts": TOTAL_MAX_ATTEMPTS})
