"""
Tests for ``ih-github runner-slot-image`` (SEC-94): what is said of a call to S3 that failed.
"""

import ast
import inspect

import pytest
from botocore import credentials
from botocore.parsers import ResponseParserError

from infrahouse_toolkit.github_runner.exceptions import IHSlotImageAnswerError
from infrahouse_toolkit.github_runner.slot_image.failure import S3Failure
from infrahouse_toolkit.github_runner.slot_image.tests.fake_s3 import SENTINEL


def test_expired_credentials() -> None:
    """botocore's text about them is told: it is what helps."""
    assert str(S3Failure(RuntimeError(S3Failure.EXPIRED))) == S3Failure.EXPIRED.rstrip(".")


def test_the_text_about_credentials_is_botocores() -> None:
    """If botocore changes it, the failure is only a ``RuntimeError``."""
    tree = ast.parse(inspect.getsource(credentials))
    assert S3Failure.EXPIRED in [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant)]


@pytest.mark.parametrize("error", [KeyError, ResponseParserError, RuntimeError, TypeError, ValueError])
def test_a_text_that_can_be_s3s(error: type) -> None:
    """Of these errors only the class is told, also by the ``repr()``."""
    failure = S3Failure(error(SENTINEL))
    assert error.__name__ in str(failure)
    assert SENTINEL not in str(failure)
    assert SENTINEL not in repr(failure)


def test_an_answer_that_is_not_whole() -> None:
    """The toolkit's own error is told as it is."""
    assert str(S3Failure(IHSlotImageAnswerError("S3's answer has no ETag."))) == "S3's answer has no ETag"
