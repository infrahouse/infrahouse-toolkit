"""
What a call to S3 failed with, in words that are safe to show.
"""

import re
from typing import Optional, Union

from botocore.exceptions import BotoCoreError, ClientError
from botocore.exceptions import ConnectionError as BotoConnectionError
from botocore.exceptions import HTTPClientError
from botocore.parsers import ResponseParserError

from infrahouse_toolkit.github_runner.exceptions import IHSlotImageAnswerError

#: What a call to S3 fails with. botocore raises a plain ``RuntimeError`` when the credentials that it was given in
#: place of expired ones have expired too.
S3Error = Union[BotoCoreError, ClientError, RuntimeError]
S3_ERRORS = (BotoCoreError, ClientError, RuntimeError)
#: What a call to S3 fails with, and core's lock, when an answer lacks what such an answer has, or has it in another
#: form. The text of these errors can be S3's.
ANSWER_ERRORS = (KeyError, ResponseParserError, TypeError, ValueError)


class S3Failure:
    """
    What a call to S3 failed with, told without any text of S3's answer: ``str()`` has the answer's HTTP status and its
    error code, if that is one word.

    :param err: The error.
    :type err: BaseException
    """

    #: An error code that can be shown: one word. Any other is text of S3's answer.
    ERROR_CODE = re.compile(r"[A-Za-z]{1,64}")
    #: What botocore says in a ``RuntimeError`` about credentials. Another ``RuntimeError`` of its own quotes a time in
    #: S3's answer.
    EXPIRED = "Credentials were refreshed, but the refreshed credentials are still expired."

    def __init__(self, err: BaseException) -> None:
        self._err = err

    def __repr__(self) -> str:
        """
        :return: The same as ``str()``, for a log message that asks for the ``repr()`` of an error, as core's do.
        :rtype: str
        """
        return str(self)

    def __str__(self) -> str:
        """
        :return: What happened, for a message of one line, without a period at its end.
        :rtype: str
        """
        err = self._err
        if isinstance(err, ClientError):
            code = err.response.get("Error", {}).get("Code")
            known = isinstance(code, str) and self.ERROR_CODE.fullmatch(code)
            return f"AWS answered {err.operation_name} with HTTP {self.status}{f' {code}' if known else ''}"
        if isinstance(err, OSError):
            return err.strerror or type(err).__name__
        if isinstance(err, IHSlotImageAnswerError) or str(err) == self.EXPIRED:
            # The toolkit's own words, or botocore's.
            return str(err).rstrip(".")
        if isinstance(err, ANSWER_ERRORS):
            return f"an answer of S3's can't be read ({type(err).__name__})"
        return type(err).__name__

    # --- Public properties ---

    @property
    def status(self) -> Optional[int]:
        """
        :return: The HTTP status of S3's answer. None if the error isn't one of S3's answers.
        :rtype: int
        """
        if isinstance(self._err, ClientError):
            return self._err.response["ResponseMetadata"]["HTTPStatusCode"]
        return None

    @property
    def unanswered(self) -> bool:
        """
        :return: Whether S3 failed itself, gave no answer, or gave one that isn't whole. Another try may get one.
        :rtype: bool
        """
        if self.status is not None:
            return self.status >= 500
        return isinstance(self._err, (BotoConnectionError, HTTPClientError, IHSlotImageAnswerError, *ANSWER_ERRORS))
