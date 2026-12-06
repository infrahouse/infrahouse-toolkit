"""
Tests for deleting EMR Serverless applications with :class:`~infrahouse_toolkit.aws.resource_deletion.ResourceDeleter`.

The application is infrahouse-core's ``EMRServerlessApplication``, as ``resource_for_arn()`` builds it, over a fake
EMR Serverless API that enforces the states AWS deletes an application in: ``CREATED`` or ``STOPPED``.
"""

from typing import Dict, List, Optional
from unittest import mock
from unittest.mock import MagicMock

import botocore.session
import pytest
from botocore.exceptions import ClientError
from infrahouse_core.aws import EMRServerlessApplication

from infrahouse_toolkit.aws.resource_deletion import DeletionState, ResourceDeleter
from infrahouse_toolkit.aws.resource_discovery import resource_for_arn
from infrahouse_toolkit.aws.tests.resource_deletion.conftest import (
    ACCOUNT,
    REGION,
    SG_ARN,
    FakeClock,
    resource,
    target,
)

APPLICATION_ID = "00g8l7unu75opr09"
APPLICATION_ARN = f"arn:aws:emr-serverless:{REGION}:{ACCOUNT}:/applications/{APPLICATION_ID}"

# What an application in a transitional state becomes while the deleter waits between passes.
_SETTLES_TO = {"CREATING": "CREATED", "STARTING": "STARTED", "STOPPING": "STOPPED"}


def _emr_error(shape: str, message: str, operation: str) -> ClientError:
    """A ``ClientError`` with the code botocore's EMR Serverless model gives the error *shape*."""
    model = botocore.session.get_session().get_service_model("emr-serverless").shape_for(shape)
    code = model.metadata.get("error", {}).get("code", model.name)
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


class FakeEMRServerless:
    """
    The EMR Serverless API for one application: ``DeleteApplication`` only from ``CREATED`` or ``STOPPED``,
    ``StopApplication`` only from ``STARTED`` (it goes to ``STOPPED`` at once).  :meth:`settle` finishes a
    transitional state, as time between passes does.
    """

    def __init__(self, state: Optional[str]):
        self.state = state
        self.client = MagicMock()
        self.client.get_application.side_effect = self._get_application
        self.client.stop_application.side_effect = self._stop_application
        self.client.delete_application.side_effect = self._delete_application

    def settle(self) -> None:
        """Finish a transitional state."""
        self.state = _SETTLES_TO.get(self.state, self.state)

    def _check_known(self, operation: str) -> None:
        if self.state is None:
            raise _emr_error("ResourceNotFoundException", f"Application {APPLICATION_ID} does not exist", operation)

    def _get_application(self, applicationId: str) -> Dict:  # pylint: disable=invalid-name
        assert applicationId == APPLICATION_ID
        self._check_known("GetApplication")
        return {"application": {"applicationId": applicationId, "state": self.state}}

    def _stop_application(self, applicationId: str) -> Dict:  # pylint: disable=invalid-name
        assert applicationId == APPLICATION_ID
        self._check_known("StopApplication")
        if self.state != "STARTED":
            raise _emr_error("ValidationException", f"Application is in {self.state} state", "StopApplication")
        self.state = "STOPPED"
        return {}

    def _delete_application(self, applicationId: str) -> Dict:  # pylint: disable=invalid-name
        assert applicationId == APPLICATION_ID
        self._check_known("DeleteApplication")
        if self.state not in ("CREATED", "STOPPED"):
            raise _emr_error(
                "ValidationException",
                f"Application must be in CREATED or STOPPED state to be deleted; it is in {self.state} state",
                "DeleteApplication",
            )
        self.state = "TERMINATED"
        return {}


@pytest.fixture(name="emr")
def _emr(clients) -> FakeEMRServerless:
    """A fake EMR Serverless API, the session's ``emr-serverless`` client.  The test sets the state."""
    fake = FakeEMRServerless(state=None)
    clients["emr-serverless"] = fake.client
    return fake


def _deleter(session, clock: FakeClock, emr: FakeEMRServerless, max_wait: float = 900) -> ResourceDeleter:
    """A deleter whose waits between passes let the application's transitional state finish."""

    def _sleep(seconds: float) -> None:
        clock.sleep(seconds)
        emr.settle()

    lines: List[str] = []
    return ResourceDeleter(session, max_wait, lines.append, sleeper=_sleep, clock=clock)


def _application(session) -> EMRServerlessApplication:
    application = resource_for_arn(APPLICATION_ARN, region=REGION, session=session)
    assert isinstance(application, EMRServerlessApplication)
    return application


@pytest.mark.parametrize("state", ["CREATED", "STOPPED"])
def test_deletable_application_is_deleted_in_one_pass(session, clock, emr, state: str) -> None:
    """An application in CREATED or STOPPED is deleted at once, without being stopped."""
    emr.state = state
    targets = [target(APPLICATION_ARN, _application(session))]

    _deleter(session, clock, emr).delete(targets)

    assert targets[0].state is DeletionState.DELETED
    emr.client.stop_application.assert_not_called()
    emr.client.delete_application.assert_called_once_with(applicationId=APPLICATION_ID)
    assert clock.sleeps == []


def test_started_application_is_stopped_then_deleted(session, clock, emr) -> None:
    """A STARTED application is stopped, waited for, and deleted in the same pass."""
    emr.state = "STARTED"
    targets = [target(APPLICATION_ARN, _application(session))]

    _deleter(session, clock, emr).delete(targets)

    assert targets[0].state is DeletionState.DELETED
    emr.client.stop_application.assert_called_once_with(applicationId=APPLICATION_ID)
    assert emr.state == "TERMINATED"
    assert clock.sleeps == []


def test_starting_application_is_retried_on_the_next_pass(session, clock, emr) -> None:
    """
    A STARTING application can't be deleted yet: the delete fails with a ValidationException, which fails only
    this pass.  On the next pass the application has started: it is stopped and deleted.
    """
    emr.state = "STARTING"
    after = resource()
    targets = [target(APPLICATION_ARN, _application(session)), target(SG_ARN, after)]

    _deleter(session, clock, emr).delete(targets)

    assert targets[0].state is DeletionState.DELETED
    assert targets[0].last_error is None
    assert emr.client.delete_application.call_count == 2
    emr.client.stop_application.assert_called_once_with(applicationId=APPLICATION_ID)
    # The failure didn't hold up what comes after the application.
    after.delete.assert_called_once_with()
    assert clock.sleeps == [15]


@pytest.mark.parametrize("state", ["CREATING", "STARTING", "STOPPING"])
def test_application_in_transition_fails_this_pass_and_isnt_counted_deleted(session, clock, emr, state) -> None:
    """With no time for another pass, an application in a transitional state ends failed, with AWS's message."""
    emr.state = state
    targets = [target(APPLICATION_ARN, _application(session))]

    _deleter(session, clock, emr, max_wait=0).delete(targets)

    assert targets[0].state is DeletionState.FAILED
    assert targets[0].last_error == (
        f"Application must be in CREATED or STOPPED state to be deleted; it is in {state} state"
    )


@pytest.mark.parametrize("state", ["CREATING", "STOPPING"])
def test_application_in_transition_is_deleted_once_it_settles(session, clock, emr, state: str) -> None:
    """A CREATING or STOPPING application is deleted on the next pass, once it is CREATED or STOPPED."""
    emr.state = state
    targets = [target(APPLICATION_ARN, _application(session))]

    _deleter(session, clock, emr).delete(targets)

    assert targets[0].state is DeletionState.DELETED
    emr.client.stop_application.assert_not_called()
    assert emr.client.delete_application.call_count == 2
    assert clock.sleeps == [15]


def test_application_that_doesnt_stop_in_time_is_retried(session, clock, emr) -> None:
    """
    When a STARTED application doesn't reach STOPPED within core's stop wait, the TimeoutError fails only this
    pass; on the next pass the application has stopped and is deleted.

    Core's wait is a deadline on ``time.monotonic()`` (infrahouse-core 1.11): a clock of its own drives it, so the
    application stays STOPPING through core's polls, every 5 seconds for 120, and core raises the TimeoutError.
    """
    emr.state = "STARTED"
    # StopApplication leaves it STOPPING; it stops only when the deleter sleeps between passes.
    emr.client.stop_application.side_effect = lambda applicationId: setattr(emr, "state", "STOPPING") or {}
    targets = [target(APPLICATION_ARN, _application(session))]
    core_clock = FakeClock()

    with (
        mock.patch("infrahouse_core.aws.emr_serverless_application.monotonic", side_effect=core_clock),
        mock.patch("infrahouse_core.aws.emr_serverless_application.sleep", side_effect=core_clock.sleep),
    ):
        _deleter(session, clock, emr).delete(targets)

    assert targets[0].state is DeletionState.DELETED
    assert emr.client.stop_application.call_count == 1
    assert emr.client.delete_application.call_count == 1
    assert core_clock.sleeps == [5] * 24
    assert clock.sleeps == [15]


@pytest.mark.parametrize("state", ["TERMINATED", None])
def test_terminated_or_unknown_application_is_already_gone(session, clock, emr, state: Optional[str]) -> None:
    """A TERMINATED application, or one EMR Serverless doesn't know, counts as already gone and isn't deleted."""
    emr.state = state
    targets = [target(APPLICATION_ARN, _application(session))]

    _deleter(session, clock, emr).delete(targets)

    assert targets[0].state is DeletionState.GONE
    emr.client.delete_application.assert_not_called()
