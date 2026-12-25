"""
Get a runnerd host its slot image: from the pool's bucket, or from a build that is then shared through the bucket.
"""

import os
import time
from contextlib import contextmanager
from logging import getLogger
from typing import Dict, Iterator, Optional

from infrahouse_toolkit.github_runner.exceptions import (
    IHSlotImageBucketConflict,
    IHSlotImageBucketUnanswered,
    IHSlotImageError,
    IHSlotImageLockBusy,
    IHSlotImageUploadError,
    IHSlotImageWaitTimeout,
)
from infrahouse_toolkit.github_runner.slot_image.bucket import (
    SlotImageBucket,
    StoredImage,
)
from infrahouse_toolkit.github_runner.slot_image.library_log import LibraryLog
from infrahouse_toolkit.github_runner.slot_image.runnerd import Runnerd
from infrahouse_toolkit.github_runner.slot_image.stop import StopSignals

LOG = getLogger(__name__)


class RunnerSlotImage:  # pylint: disable=too-few-public-methods,too-many-instance-attributes
    """
    The slot image of one host.

    :meth:`get` ends with the image at the output, or raises:

    1. runnerd says the ID of the image that the config asks for.
    2. If the image is in the bucket, the host downloads it. No lock is involved, so no host waits for another's
       download.
    3. If it isn't, the host tries for the image's lock. If it gets the lock, it looks again, because another host may
       have published the image meanwhile. If the image still isn't there, runnerd builds it, and the host uploads it.
    4. A host that doesn't get the lock tries 2 and 3 again every :attr:`POLL_SECONDS`. So it starts its download within
       seconds of the upload's end, and one of the hosts that wait builds if the builder died. Once its time is over, it
       begins no look, no request for the lock and no build, whatever its last request ended with. An image that its
       last look found is still downloaded.

    What counts is this host's image. A host that built it has it, whatever becomes of the upload or the lock: another
    host's image that was there first, a failed upload and a lost lock are in the log, and no error.

    An error of S3's never makes a host build: a permission that is missing would then cost every host a build, and
    nobody would notice. S3's own failures, and requests that got no answer, are tried again before they are an error,
    :attr:`TRIES` times in a row at most: a host that waits asks hundreds of times, and a moment without the network
    isn't to end it. S3's 409, another request that was in flight, is no error: the host tries again, until its time is
    over.

    :param bucket: The pool's bucket.
    :type bucket: SlotImageBucket
    :param runnerd: runnerd, with the config that the image is made from.
    :type runnerd: Runnerd
    :param output: The image's file on this host. One that is there is replaced only by a whole image.
    :type output: str
    :param timeout: How long to wait for another host's image, in seconds.
    :type timeout: float
    :param stop: The signals that stop it.
    :type stop: StopSignals
    """

    #: The pause between two tries, in seconds.
    POLL_SECONDS = 2.0
    #: How many tries in a row may end without an answer of S3's.
    TRIES = 3

    def __init__(  # pylint: disable=too-many-arguments
        self, bucket: SlotImageBucket, runnerd: Runnerd, output: str, timeout: float, stop: StopSignals
    ) -> None:
        self._bucket = bucket
        self._runnerd = runnerd
        self._output = output
        self._timeout = timeout
        self._stop = stop
        self._deadline = float("inf")
        self._seconds: Dict[str, float] = {}
        self._unanswered = 0
        self._waiting_since: Optional[float] = None

    # --- Public methods ---

    def get(self) -> None:
        """
        Get the image to the output.

        :raises IHSlotImageError: If the host has no image. An output that was there before is untouched.
        :raises SystemExit: If SIGTERM or Ctrl-C asked for a stop. By then runnerd has ended, an upload is aborted,
            this run's own file is removed, and the lock is released.
        """
        with self._stop, LibraryLog():
            try:
                try:
                    self._get()
                except IHSlotImageError:
                    # If a signal came too, that is what ended the run.
                    self._stop.check()
                    raise
                self._stop.check()
            except SystemExit:
                LOG.error("Stopped by %s before it was done with the slot image %s.", self._stop.name, self._output)
                raise

    # --- Private methods ---

    def _build(self, image_id: str) -> str:
        """
        Build the image, and upload it for the other hosts. The caller has the lock.

        :param image_id: The image's ID.
        :type image_id: str
        :return: How the host got the image.
        :rtype: str
        :raises IHSlotImageRunnerdError: If the build failed.
        :raises SystemExit: If a signal asked for a stop.
        """
        self._end_wait()
        LOG.info("This host has the lock: building the slot image %s with runnerd.", image_id)
        with self._step("built"):
            self._runnerd.build(self._output)
        LOG.info("Uploading %s to %s.", self._output, self._bucket.image_url(image_id))
        try:
            with self._step("uploaded"):
                uploaded = self._bucket.upload(image_id, self._output)
        except IHSlotImageUploadError as err:
            LOG.error("%s This host has the image, but the next one builds it again.", err)
            return "built here, and not uploaded, because the upload failed"
        if not uploaded:
            return "built here, and not uploaded, because another host published it first"
        return "built here and uploaded"

    def _check_time(self, image_id: str, last: Optional[IHSlotImageError] = None) -> None:
        """
        Go on, unless the time to wait is over.

        :param image_id: The image's ID.
        :type image_id: str
        :param last: What the last try ended with, if it did.
        :type last: IHSlotImageError
        :raises IHSlotImageWaitTimeout: If it is over.
        """
        if time.monotonic() >= self._deadline:
            raise IHSlotImageWaitTimeout(
                f"No other host published {self._bucket.image_url(image_id)} in the {self._timeout:g} seconds that this"
                f" one waits.{'' if last is None else f' The last try: {last}'}"
            ) from last

    def _download(self, image: StoredImage) -> str:
        """
        Download the image.

        :param image: The image in the bucket.
        :type image: StoredImage
        :return: How the host got the image.
        :rtype: str
        :raises IHSlotImageDownloadError: If the download failed.
        :raises SystemExit: If a signal asked for a stop.
        """
        self._stop.check()
        self._end_wait()
        LOG.info("Downloading %s, %d bytes, to %s.", self._bucket.image_url(image.image_id), image.size, self._output)
        with self._step("downloaded"):
            self._bucket.download(image, self._output)
        return "downloaded"

    def _end_wait(self) -> None:
        """Note how long the host waited for another one, if it did."""
        if self._waiting_since is not None:
            self._seconds["waited"] = time.monotonic() - self._waiting_since

    def _get(self) -> None:
        """
        Get the image to the output, as :meth:`get` says.

        :raises IHSlotImageError: If the host has no image.
        :raises SystemExit: If a signal asked for a stop.
        """
        self._runnerd.check_apart(self._output)
        with self._step("asked for the ID"):
            image_id = self._runnerd.image_id()
        LOG.info("Looking for the slot image %s.", self._bucket.image_url(image_id))
        how = None
        while how is None:
            how = self._try(image_id)
        self._report(image_id, how)

    def _look(self, image_id: str) -> Optional[StoredImage]:
        """
        :param image_id: The image's ID.
        :type image_id: str
        :return: The image in the bucket, or None if there is none.
        :rtype: StoredImage
        :raises IHSlotImageBucketError: If S3 doesn't say.
        :raises SystemExit: If a signal asked for a stop.
        """
        self._stop.check()
        image = self._bucket.find(image_id)
        self._stop.check()
        return image

    def _report(self, image_id: str, how: str) -> None:
        """
        Log the one line that sums the run up.

        :param image_id: The image's ID.
        :type image_id: str
        :param how: How the host got the image.
        :type how: str
        """
        steps = ", ".join(f"{step} in {seconds:.1f} s" for step, seconds in self._seconds.items())
        LOG.info(
            "The slot image %s is at %s: %s, %d bytes. Steps: %s.",
            image_id,
            self._output,
            how,
            os.stat(self._output).st_size,
            steps,
        )

    @contextmanager
    def _step(self, name: str) -> Iterator[None]:
        """
        Note how long the ``with`` block takes.

        :param name: The step's name, in the past tense.
        :type name: str
        :return: Nothing: the ``with`` statement has no value.
        :rtype: Iterator
        """
        began = time.monotonic()
        try:
            yield
        finally:
            self._seconds[name] = time.monotonic() - began

    def _try(self, image_id: str) -> Optional[str]:
        """
        Get the image if it can be had now: from the bucket, or, with the lock, from a build. Otherwise pause.

        :param image_id: The image's ID.
        :type image_id: str
        :return: How the host got the image. None if it is to try again.
        :rtype: str
        :raises IHSlotImageError: If S3 refused, runnerd or the download failed, or the time to wait is over.
        :raises SystemExit: If a signal asked for a stop.
        """
        last: IHSlotImageError
        try:
            image = self._look(image_id)
            if image is None:
                self._check_time(image_id)
                with self._bucket.lock(image_id):
                    # S3 may have taken its time with the lock, and with the look.
                    self._check_time(image_id)
                    image = self._look(image_id)
                    if image is None:
                        self._check_time(image_id)
                        return self._build(image_id)
            # Without the lock, also if another host published the image just before this one got the lock.
            return self._download(image)
        except (IHSlotImageLockBusy, IHSlotImageBucketConflict) as err:
            self._unanswered = 0
            self._wait_after(err)
            last = err
        except IHSlotImageBucketUnanswered as err:
            self._unanswered += 1
            if self._unanswered == self.TRIES:
                raise
            LOG.warning("%s Trying again.", err)
            last = err
        self._stop.sleep(max(0.0, min(self.POLL_SECONDS, self._deadline - time.monotonic())))
        self._check_time(image_id, last)
        return None

    def _wait_after(self, err: IHSlotImageError) -> None:
        """
        Say why the host waits. The time that it may wait begins with the first such try.

        :param err: What the try ended with: the lock is another host's, or S3 answered 409.
        :type err: IHSlotImageError
        """
        now = time.monotonic()
        self._deadline = min(self._deadline, now + self._timeout)
        if isinstance(err, IHSlotImageBucketConflict):
            LOG.info("%s Trying again.", err)
        elif self._waiting_since is None:
            self._waiting_since = now
            LOG.info(
                "There is no image yet, and this host doesn't have the lock: waiting for another host's image, %g"
                " seconds at most.",
                self._timeout,
            )
