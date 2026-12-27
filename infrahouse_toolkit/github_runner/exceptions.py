"""
GitHub Actions runner exceptions.
"""

from infrahouse_toolkit.exceptions import IHException
from infrahouse_toolkit.github_runner.runnerd_host.text import TerminalText


class IHRunnerHealthCheckError(IHException):
    """The health check of a runner's host couldn't run a command, or couldn't do what it decided."""


class IHRunnerRegistrationError(IHException):
    """The runner couldn't be registered. The message never holds the registration token."""


class IHRunnerdHostError(IHException):
    """
    A runnerd host couldn't be set up. The message is one line of ASCII, whatever it quotes.

    :param message: What went wrong.
    :type message: str
    """

    def __init__(self, message: str) -> None:
        super().__init__(TerminalText.one_line(message))


class IHRunnerdHostBusy(IHRunnerdHostError):
    """Another run is at work on the host, or a command that a run which was killed has left."""


class IHRunnerdHostCommandError(IHRunnerdHostError):
    """A command couldn't be run, failed, or printed what nobody expects of it."""


class IHRunnerdHostCommandTimeout(IHRunnerdHostCommandError):
    """A command took longer than it may, and was ended, or its step's time was over before it began."""


class IHRunnerdHostFileError(IHRunnerdHostError):
    """Something else is where the host has to have a file: a directory, a named pipe, or a file that is too large."""


class IHRunnerdHostNotStarted(IHRunnerdHostError):
    """runnerd isn't started: it is stopping, or the host lacks a slot."""


class IHRunnerdHostRefused(IHRunnerdHostError):
    """The host's image has runnerd, and not every slot that the settings ask for."""


class IHRunnerdHostSettingsError(IHRunnerdHostError):
    """The settings file can't be read, or lacks a key, or has a wrong value."""


class IHRunnerdHostStepError(IHRunnerdHostError):
    """A step failed. The message says which one, after how long, and why."""


class IHRunnerdHostTerminating(IHRunnerdHostError):
    """The host's drain has begun: the host is left alone, which is no failure."""


class IHRunnerdHostUnknown(IHRunnerdHostError):
    """A look at the host failed, so the host's state isn't known."""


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
