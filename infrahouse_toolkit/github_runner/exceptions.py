"""
GitHub Actions runner exceptions.
"""

from infrahouse_toolkit.exceptions import IHException


class IHRunnerHealthCheckError(IHException):
    """The health check of a runner's host couldn't run a command, or couldn't do what it decided."""


class IHRunnerRegistrationError(IHException):
    """The runner couldn't be registered. The message never holds the registration token."""


class IHSlotImageError(IHException):
    """
    The host has no slot image. The message is one line that says what failed and what it was about. Of S3's answers
    it holds the HTTP status and an error code, and no other text.
    """


class IHSlotImageAnswerError(IHSlotImageError):
    """An answer of S3's says that a request succeeded, and lacks what such an answer has."""


class IHSlotImageBucketError(IHSlotImageError):
    """S3 didn't say whether the image is there, or refused the request for the image's lock."""


class IHSlotImageBucketConflict(IHSlotImageBucketError):
    """It didn't because another request for the same key was in flight: its answer was 409. Another try gets one."""


class IHSlotImageBucketUnanswered(IHSlotImageBucketError):
    """It didn't because it failed itself, gave no answer, or one that isn't whole. Another try may get one."""


class IHSlotImageDownloadError(IHSlotImageError):
    """The image is in the bucket, and it couldn't be downloaded, or what came isn't it."""


class IHSlotImageLockBusy(IHSlotImageError):
    """The lock of the image is another host's."""


class IHSlotImageOutputError(IHSlotImageError):
    """The image's file would take the place of a file that runnerd needs."""


class IHSlotImageRunnerdError(IHSlotImageError):
    """runnerd didn't name the image or didn't build it."""


class IHSlotImageUploadError(IHSlotImageError):
    """The image that this host built isn't in the bucket. The host has it all the same."""


class IHSlotImageWaitTimeout(IHSlotImageError):
    """No other host published the image in the time that this one waits."""
