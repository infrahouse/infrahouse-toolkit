"""
The pool's S3 bucket, as far as it holds slot images and their locks.
"""

import errno
import hashlib
import io
import os
import re
from concurrent.futures import as_completed
from concurrent.futures.thread import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cached_property
from logging import getLogger
from typing import Dict, Iterator, List, Optional

from boto3 import Session
from boto3.s3.transfer import TransferConfig
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import ClientError
from infrahouse_core.aws.exceptions import IHS3LockLost, IHS3LockTimeout
from infrahouse_core.aws.s3_bucket import S3Bucket
from s3transfer.exceptions import (
    RetriesExceededError,
    S3DownloadFailedError,
    S3ValidationError,
)

from infrahouse_toolkit.github_runner.exceptions import (
    IHSlotImageAnswerError,
    IHSlotImageBucketConflict,
    IHSlotImageBucketError,
    IHSlotImageBucketUnanswered,
    IHSlotImageDownloadError,
    IHSlotImageLockBusy,
    IHSlotImageUploadError,
)
from infrahouse_toolkit.github_runner.slot_image.failure import (
    ANSWER_ERRORS,
    S3_ERRORS,
    S3Failure,
)
from infrahouse_toolkit.github_runner.slot_image.lock_log import LockLog
from infrahouse_toolkit.github_runner.slot_image.staged_file import StagedFile
from infrahouse_toolkit.github_runner.slot_image.stop import StopSignals

LOG = getLogger(__name__)

#: What a download fails with: a call to S3, s3transfer, which runs the calls, and the disk.
DOWNLOAD_ERRORS = (
    *S3_ERRORS,
    IHSlotImageAnswerError,
    OSError,
    RetriesExceededError,
    S3DownloadFailedError,
    S3ValidationError,
)
#: What an upload fails with.
UPLOAD_ERRORS = (*S3_ERRORS, IHSlotImageAnswerError, OSError)


@dataclass(frozen=True)
class BuiltImage:
    """
    An image that was built here, open for its upload.
    """

    #: Its file.
    file: io.BufferedReader
    #: The SHA-256 of its bytes, in lowercase hex digits.
    sha256: str
    #: How many bytes the SHA-256 was taken of. The upload has as many, whatever becomes of the file.
    size: int

    def read(self, offset: int, size: int) -> bytes:
        """
        Read a range of the file, all of it: one ``pread()`` may give fewer bytes than there are.

        :param offset: Where the range begins.
        :type offset: int
        :param size: How many bytes it has.
        :type size: int
        :return: The bytes.
        :rtype: bytes
        :raises OSError: If the range can't be read, or the file ends before the range does. It isn't the image any
            more that its SHA-256 was taken of, and nobody could replace it in the bucket.
        """
        chunks: List[bytes] = []
        left = size
        while left > 0:
            chunk = os.pread(self.file.fileno(), left, offset + size - left)
            if not chunk:
                raise OSError(errno.EIO, "the file is shorter than it was when its SHA-256 was taken")
            chunks.append(chunk)
            left -= len(chunk)
        return b"".join(chunks)


@dataclass(frozen=True)
class S3Clients:
    """
    The S3 clients of a :class:`SlotImageBucket`.
    """

    #: For every request but the transfers.
    requests: BaseClient
    #: For the parts, up and down. urllib3 takes the time to wait for a connection as the limit of each write of a
    #: request's body too. With a short one, a part that stands still for a moment, as parts that share a slow uplink
    #: do, would be sent from its beginning again, and fail for good after a few times.
    transfers: BaseClient


@dataclass(frozen=True)
class StoredImage:
    """
    An image in the bucket, as S3 describes it.
    """

    #: The image's ID, which its key has.
    image_id: str
    #: Its size, in bytes.
    size: int
    #: The SHA-256 that is stored with it. Whoever wrote the object chose it, so it can be anything, or missing.
    sha256: Optional[str]


class StoppableBody(io.BytesIO):
    """
    A part of an upload, as botocore reads it. Reading it ends with :class:`SystemExit` once a signal asked for a stop,
    so a part that is under way ends without waiting for the network to take all of it.

    :param content: The part's bytes.
    :type content: bytes
    :param stop: The signals.
    :type stop: StopSignals
    """

    def __init__(self, content: bytes, stop: StopSignals) -> None:
        super().__init__(content)
        self._stop = stop

    def read(self, size: Optional[int] = -1, /) -> bytes:
        """
        :param size: How many bytes to read. All that are left if negative or None.
        :type size: int
        :return: The bytes.
        :rtype: bytes
        :raises SystemExit: If a signal asked for a stop.
        """
        self._stop.check()
        return super().read(size)


class SlotImageBucket:
    """
    The slot images of a pool, in its S3 bucket: ``images/<ID>.qcow2``, and the lock of each, ``locks/<ID>``.

    An image is written once: the upload ends with ``If-None-Match``, so S3 refuses it when there is one already. The
    SHA-256 of its bytes is in its metadata, as ``sha256``, and a download is compared with it.

    The host's role needs ``s3:ListBucket`` on the bucket, without which S3 answers 403, not 404, for an image or a
    lock that isn't there; ``s3:GetObject``, ``s3:PutObject`` and ``s3:AbortMultipartUpload`` on ``images/*``; and
    ``s3:GetObject``, ``s3:PutObject`` and ``s3:DeleteObject`` on ``locks/*``.

    No error and no log record of this class, or of core's lock while it is used here (:class:`LockLog`), has text of
    S3's answers, but the HTTP status and an error code (:class:`S3Failure`): a bucket's and a key's names are the ones
    this class was given or made.

    :param bucket: The bucket's name.
    :type bucket: str
    :param region: Its region.
    :type region: str
    :param stop: The signals that end a transfer.
    :type stop: StopSignals
    """

    #: A lock's lease, in seconds: how long the pool waits after a host died that had the lock.
    LEASE = 60
    #: An image goes in parts of this size, up and down. S3 takes 10,000 at most: 156 GiB.
    PART_SIZE = 16 * 1024 * 1024
    #: How many parts are under way at once.
    PARALLEL_PARTS = 16
    #: How long to wait for a connection, in seconds, with a request that isn't a transfer.
    CONNECT_SECONDS = 5
    #: How long an answer may take, and how long a transfer may stand still, in seconds. A stop waits for that too: a
    #: write that is under way isn't interrupted.
    STILL_SECONDS = 30
    #: How often a transfer is begun, if S3 answers it with 409: another request for the image was in flight.
    TRANSFER_ATTEMPTS = 3
    #: What to do about an object that isn't the image which its key names. Every host that asks for it fails.
    WAY_OUT = (
        "No host can replace or delete that object: once somebody with s3:DeleteObject on it has deleted it, the next"
        " host builds the image again."
    )
    #: How much of a file is read at once, to hash it.
    CHUNK = 4 * 1024 * 1024
    #: botocore's event before each request that it sends, also before one that it sends again.
    EVERY_REQUEST = "request-created.s3"
    #: A SHA-256, as an upload stores it.
    SHA256 = re.compile(r"[0-9a-f]{64}")

    def __init__(self, bucket: str, region: str, stop: StopSignals) -> None:
        self._bucket = bucket
        self._region = region
        self._stop = stop

    # --- Public methods ---

    def download(self, image: StoredImage, output: str) -> None:
        """
        Download an image, in parallel parts, into a new file beside the output. Once its SHA-256 is the one stored with
        the image, the file gets the output's name, readable by all. Otherwise it is removed.

        After S3's answer 409 the download is begun again, :attr:`TRANSFER_ATTEMPTS` times at most.

        :param image: The image, as :meth:`find` gave it.
        :type image: StoredImage
        :param output: The file.
        :type output: str
        :raises IHSlotImageDownloadError: If the image couldn't be downloaded, or what came isn't it.
        :raises SystemExit: If a signal asked for a stop.
        """
        url = self.image_url(image.image_id)
        if image.sha256 is None or not self.SHA256.fullmatch(image.sha256):
            raise IHSlotImageDownloadError(
                f"{url} has no SHA-256 in its metadata to compare a download with. {self.WAY_OUT}"
            )
        attempt = 1
        while True:
            try:
                self._download_once(image, output)
                return
            except DOWNLOAD_ERRORS as err:
                # A transfer that a signal ended fails too: then the signal is what ended it.
                self._stop.check()
                failure = S3Failure(err)
                if failure.status != 409 or attempt == self.TRANSFER_ATTEMPTS:
                    raise IHSlotImageDownloadError(f"Couldn't download {url} to {output}: {failure}.") from err
            attempt += 1
            LOG.info("Another request for %s was in flight (HTTP 409): downloading again.", url)

    def find(self, image_id: str) -> Optional[StoredImage]:
        """
        Look for an image.

        :param image_id: The image's ID.
        :type image_id: str
        :return: The image, or None if S3 says that there is none.
        :rtype: StoredImage
        :raises IHSlotImageBucketConflict: If S3 answered 409.
        :raises IHSlotImageBucketUnanswered: If S3 failed or gave no answer.
        :raises IHSlotImageBucketError: If S3 refused.
        """
        try:
            with self._reading("HeadObject"):
                answer = self._clients.requests.head_object(Bucket=self._bucket, Key=self._image_key(image_id))
            return StoredImage(
                image_id, self._required(answer, "ContentLength", "HeadObject"), answer["Metadata"].get("sha256")
            )
        except (*S3_ERRORS, IHSlotImageAnswerError) as err:
            if S3Failure(err).status == 404:
                return None
            raise self._bucket_error(
                f"Couldn't look for {self.image_url(image_id)}",
                err,
                "s3:ListBucket on the bucket, without which S3 answers 403 for an image that isn't there, and"
                " s3:GetObject on images/*",
            ) from err

    def image_url(self, image_id: str) -> str:
        """
        :param image_id: An image's ID.
        :type image_id: str
        :return: The image's ``s3://`` URL.
        :rtype: str
        """
        return f"s3://{self._bucket}/{self._image_key(image_id)}"

    @contextmanager
    def lock(self, image_id: str) -> Iterator[None]:  # pylint: disable=missing-raises-doc
        """
        Hold the lock of an image while the ``with`` block runs, if it is free now or its holder's lease is over.

        Once the block has ended, nothing about the lock is an error any more: one that was lost meanwhile, or that
        couldn't be released, is a warning in the log. The work that the lock was for is done.

        A stop doesn't end the request for the lock. If S3 takes the lock and its answer is lost, core looks at the lock
        to learn that it is this host's. Without that look nobody would release it before its lease is over. It is one
        try, and the caller checks for a stop in the block, whose end releases the lock.

        :param image_id: The image's ID.
        :type image_id: str
        :return: Nothing: the ``with`` statement has no value.
        :rtype: Iterator
        :raises IHSlotImageLockBusy: Before the block, if the lock is another host's.
        :raises IHSlotImageBucketConflict: Before the block, if S3 answered 409.
        :raises IHSlotImageBucketUnanswered: Before the block, if S3 failed or gave no answer.
        :raises IHSlotImageBucketError: Before the block, if S3 refused.
        """
        key = f"locks/{image_id}"
        url = f"s3://{self._bucket}/{key}"
        began = ended = False
        try:
            bucket = S3Bucket(self._bucket, region=self._region, session=self._session)
            with LockLog(), bucket.lock(key, timeout=0, lease=self.LEASE):
                began = True
                yield
                ended = True
        except (IHS3LockLost, IHS3LockTimeout, *S3_ERRORS, *ANSWER_ERRORS) as err:
            if ended:
                self._warn_of_lock(url, err)
            elif began:
                # The block's own, which has nothing to do with the lock.
                raise
            elif isinstance(err, (IHS3LockLost, IHS3LockTimeout)):
                raise IHSlotImageLockBusy(f"The lock {url} is another host's.") from err
            else:
                raise self._bucket_error(
                    f"Couldn't ask for the lock {url}",
                    err,
                    "s3:GetObject, s3:PutObject and s3:DeleteObject on locks/*, and s3:ListBucket on the bucket",
                ) from err

    def upload(self, image_id: str, path: str) -> bool:
        """
        Upload an image, in parallel parts, unless the bucket has it by the end of the upload.

        S3's answer 409 to the end says that another request for the same key was in flight. The upload is then begun
        again, as S3's documentation asks, :attr:`TRANSFER_ATTEMPTS` times at most.

        :param image_id: The image's ID.
        :type image_id: str
        :param path: The image's file.
        :type path: str
        :return: True if S3 took it. False if there was an image already, and S3 refused this one.
        :rtype: bool
        :raises IHSlotImageUploadError: If the upload failed for any other reason.
        :raises SystemExit: If a signal asked for a stop. The upload is aborted by then.
        """
        try:
            with open(path, "rb") as image:
                return self._publish(image, image_id)
        except UPLOAD_ERRORS as err:
            raise IHSlotImageUploadError(
                f"Couldn't upload {path} to {self.image_url(image_id)}: {S3Failure(err)}."
            ) from err

    # --- Private properties ---

    @cached_property
    def _clients(self) -> S3Clients:
        """
        Both clients are made at once, by the run's first request, which is a look for the image. That is before any
        other thread runs: neither a boto3 session nor a cached property is for several threads at once, and later the
        parts go in threads of their own, and the lock's thread makes a client from the same session.

        :return: The S3 clients.
        :rtype: S3Clients
        :raises BotoCoreError: If botocore can't use its configuration, such as an AWS profile that doesn't exist.
        """
        requests, transfers = (self._new_client(seconds) for seconds in (self.CONNECT_SECONDS, self.STILL_SECONDS))
        # After a signal nothing more is sent, also not a request that failed before. An abort is: it is part of the
        # stop. An upload's parts ask for a stop themselves, wherever they are.
        for operation in ("HeadObject", "CreateMultipartUpload", "CompleteMultipartUpload"):
            requests.meta.events.register(f"{self.EVERY_REQUEST}.{operation}", self._stop_request)
        for operation in ("HeadObject", "GetObject"):
            transfers.meta.events.register(f"{self.EVERY_REQUEST}.{operation}", self._stop_download)
        return S3Clients(requests=requests, transfers=transfers)

    @cached_property
    def _session(self) -> Session:
        """
        :return: The session of every client, the lock's too, so that they share the credentials: the default chain's.
        :rtype: Session
        :raises BotoCoreError: If botocore can't use its configuration.
        """
        return Session(region_name=self._region)

    # --- Private methods ---

    def _abort(self, key: str, upload_id: str) -> None:
        """
        Abort an upload that failed. If that fails too, it is a warning: what failed first is what is told. The
        bucket's lifecycle then ends the upload.

        :param key: The image's key.
        :type key: str
        :param upload_id: The upload's ID.
        :type upload_id: str
        """
        try:
            with self._reading("AbortMultipartUpload"):
                self._clients.requests.abort_multipart_upload(Bucket=self._bucket, Key=key, UploadId=upload_id)
        except (*S3_ERRORS, IHSlotImageAnswerError) as err:
            LOG.warning("Couldn't abort the unfinished upload of s3://%s/%s: %s.", self._bucket, key, S3Failure(err))

    def _bucket_error(self, what: str, err: Exception, permissions: str) -> IHSlotImageBucketError:
        """
        :param what: What couldn't be done, and with what.
        :type what: str
        :param err: What the call to S3 failed with.
        :type err: Exception
        :param permissions: The permissions that the role needs for it, for an answer 403.
        :type permissions: str
        :return: The error that says so. S3's 409, and its own failures and missing answers, have classes of their own.
        :rtype: IHSlotImageBucketError
        """
        failure = S3Failure(err)
        message = f"{what}: {failure}."
        if failure.unanswered:
            return IHSlotImageBucketUnanswered(message)
        if failure.status == 409:
            return IHSlotImageBucketConflict(message)
        if failure.status == 403:
            message += f" The role needs {permissions}."
        return IHSlotImageBucketError(message)

    def _download_once(self, image: StoredImage, output: str) -> None:
        """
        Download the image from its beginning to its end.

        :param image: The image. It has a SHA-256.
        :type image: StoredImage
        :param output: The file.
        :type output: str
        :raises IHSlotImageDownloadError: If what came isn't the image, or isn't where it was downloaded to any more.
        :raises OSError: If the disk fails. Whatever else :data:`DOWNLOAD_ERRORS` has is raised as it is too.
        :raises SystemExit: If a signal asked for a stop.
        """
        with StagedFile(output) as staged:
            with self._reading("HeadObject or GetObject"):
                # s3transfer waits for its threads without an end.
                self._stop.run(
                    self._clients.transfers.download_fileobj,
                    self._bucket,
                    self._image_key(image.image_id),
                    staged.file,
                    Callback=self._stop_download,
                    Config=TransferConfig(
                        multipart_threshold=self.PART_SIZE,
                        multipart_chunksize=self.PART_SIZE,
                        max_concurrency=self.PARALLEL_PARTS,
                    ),
                )
            staged.file.flush()
            sha256 = self._sha256(staged.file)
            if sha256 != image.sha256:
                raise IHSlotImageDownloadError(
                    f"What was downloaded from {self.image_url(image.image_id)} isn't the image: its SHA-256 is"
                    f" {sha256}, and the one stored with the image is {image.sha256}. {self.WAY_OUT}"
                )
            staged.sync()
            # The last moment at which a stop leaves an older output as it is.
            self._stop.check()
            staged.publish()

    @staticmethod
    def _image_key(image_id: str) -> str:
        """
        :param image_id: An image's ID.
        :type image_id: str
        :return: The image's key in the bucket.
        :rtype: str
        """
        return f"images/{image_id}.qcow2"

    def _new_client(self, connect_seconds: float) -> BaseClient:
        """
        :param connect_seconds: How long to wait for a connection, and for each write of a request's body.
        :type connect_seconds: float
        :return: A new S3 client.
        :rtype: BaseClient
        :raises BotoCoreError: If botocore can't use its configuration.
        """
        return self._session.client(
            "s3",
            config=Config(
                connect_timeout=connect_seconds,
                read_timeout=self.STILL_SECONDS,
                retries={"mode": "standard", "total_max_attempts": 4},
                max_pool_connections=self.PARALLEL_PARTS,
            ),
        )

    def _publish(self, file: io.BufferedReader, image_id: str) -> bool:
        """
        Upload the image, and again if S3 answers the end of the upload with 409.

        :param file: The image's file.
        :type file: BufferedReader
        :param image_id: The image's ID.
        :type image_id: str
        :return: True if S3 took it. False if there was an image already.
        :rtype: bool
        :raises ClientError: If S3 refuses for another reason, or answers 409 every time.
        """
        sha256 = self._sha256(file)
        image = BuiltImage(file, sha256, file.tell())
        attempt = 1
        while True:
            try:
                self._upload_once(image, self._image_key(image_id))
                return True
            except ClientError as err:
                status = S3Failure(err).status
                if status == 412:
                    return False
                if status != 409 or attempt == self.TRANSFER_ATTEMPTS:
                    raise
            attempt += 1
            LOG.info("Another request for %s was in flight (HTTP 409): uploading again.", self.image_url(image_id))

    @staticmethod
    @contextmanager
    def _reading(operation: str) -> Iterator[None]:
        """
        Around a call to S3: say that its answer can't be read, without what is in it. botocore and s3transfer let
        whatever they come across there out as it is, a header's or a body's text in it.

        :param operation: The operation that S3 answers.
        :type operation: str
        :return: Nothing: the ``with`` statement has no value.
        :rtype: Iterator
        :raises IHSlotImageAnswerError: If the answer lacks what such an answer has, or has it in another form.
        """
        try:
            yield
        except ANSWER_ERRORS as err:
            raise IHSlotImageAnswerError(f"S3's answer to {operation} can't be read ({type(err).__name__})") from err

    @staticmethod
    def _required(answer: Dict[str, object], name: str, operation: str) -> object:
        """
        :param answer: S3's answer, as botocore gives it.
        :type answer: dict
        :param name: The name of a field that every such answer has.
        :type name: str
        :param operation: The operation that S3 answered.
        :type operation: str
        :return: The field.
        :rtype: object
        :raises IHSlotImageAnswerError: If the answer doesn't have it, or it is empty.
        """
        value = answer.get(name)
        if value in (None, ""):
            raise IHSlotImageAnswerError(f"S3's answer to {operation} has no {name}")
        return value

    def _send_part(self, image: BuiltImage, key: str, upload_id: str, number: int) -> Dict[str, object]:
        """
        Upload one part.

        :param image: The image.
        :type image: BuiltImage
        :param key: The image's key.
        :type key: str
        :param upload_id: The upload's ID.
        :type upload_id: str
        :param number: The part's number, from 1.
        :type number: int
        :return: The part, as the end of the upload names it.
        :rtype: dict
        :raises IHSlotImageAnswerError: If S3 took the part and didn't say its ETag, or its answer can't be read.
        :raises OSError: If the part can't be read, all of it.
        :raises SystemExit: If a signal asked for a stop.
        """
        self._stop.check()
        offset = (number - 1) * self.PART_SIZE
        content = image.read(offset, min(self.PART_SIZE, image.size - offset))
        with self._reading("UploadPart"):
            answer = self._clients.transfers.upload_part(
                Bucket=self._bucket,
                Key=key,
                UploadId=upload_id,
                PartNumber=number,
                Body=StoppableBody(content, self._stop),
            )
        return {"PartNumber": number, "ETag": self._required(answer, "ETag", "UploadPart")}

    def _send_parts(self, image: BuiltImage, key: str, upload_id: str) -> List[Dict[str, object]]:
        """
        Upload the parts, :attr:`PARALLEL_PARTS` at a time. When it returns or raises, no part is under way any more: an
        abort doesn't end a part that is.

        :param image: The image.
        :type image: BuiltImage
        :param key: The image's key.
        :type key: str
        :param upload_id: The upload's ID.
        :type upload_id: str
        :return: The parts, in their order.
        :rtype: list
        :raises SystemExit: If a signal asked for a stop.
        """
        # An upload has one part at least.
        count = max(1, -(-image.size // self.PART_SIZE))
        with ThreadPoolExecutor(self.PARALLEL_PARTS) as pool:
            parts = [pool.submit(self._send_part, image, key, upload_id, number) for number in range(1, count + 1)]
            try:
                # The first part that fails ends it, whichever that is.
                for part in as_completed(parts):
                    part.result()
            finally:
                pool.shutdown(cancel_futures=True)
        return [part.result() for part in parts]

    def _sha256(self, file: io.BufferedIOBase) -> str:
        """
        :param file: A file, open for reading.
        :type file: BufferedIOBase
        :return: The SHA-256 of all of it, in lowercase hex digits.
        :rtype: str
        :raises SystemExit: If a signal asked for a stop.
        """
        digest = hashlib.sha256()
        file.seek(0)
        while chunk := file.read(self.CHUNK):
            self._stop.check()
            digest.update(chunk)
        return digest.hexdigest()

    def _stop_download(self, *_args: object, **_kwargs: object) -> None:
        """
        Fail the download once a signal asked for a stop. s3transfer calls it, in its own threads, as bytes come, and
        botocore before each request that it sends. s3transfer ends a transfer for an :class:`Exception` only, so this
        isn't :meth:`StopSignals.check`.

        :param _args: What s3transfer calls it with: how many bytes came.
        :type _args: object
        :param _kwargs: What botocore calls it with: the request.
        :type _kwargs: object
        :raises RuntimeError: If a signal asked for a stop.
        """
        if self._stop.requested:
            raise RuntimeError(f"Stopped by {self._stop.name}")

    def _stop_request(self, **_kwargs: object) -> None:
        """
        End the work once a signal asked for a stop. botocore calls it before each request that it sends.

        :param _kwargs: What botocore calls it with: the request.
        :type _kwargs: object
        :raises SystemExit: If a signal asked for a stop.
        """
        self._stop.check()

    def _upload_once(self, image: BuiltImage, key: str) -> None:
        """
        Upload the image from its beginning to its end, and abort the upload if it fails.

        :param image: The image.
        :type image: BuiltImage
        :param key: The image's key.
        :type key: str
        :raises ClientError: If S3 refuses, with the HTTP status 412 if there is an image already.
        :raises IHSlotImageAnswerError: If an answer of S3's isn't whole. An upload whose ID it didn't say can't be
            aborted: the bucket's lifecycle ends it.
        :raises SystemExit: If a signal asked for a stop.
        """
        with self._reading("CreateMultipartUpload"):
            answer = self._clients.requests.create_multipart_upload(
                Bucket=self._bucket, Key=key, Metadata={"sha256": image.sha256}
            )
        upload_id = self._required(answer, "UploadId", "CreateMultipartUpload")
        finished = False
        try:
            parts = self._stop.run(self._send_parts, image, key, upload_id)
            with self._reading("CompleteMultipartUpload"):
                self._clients.requests.complete_multipart_upload(
                    Bucket=self._bucket,
                    Key=key,
                    UploadId=upload_id,
                    MultipartUpload={"Parts": parts},
                    IfNoneMatch="*",
                )
            finished = True
        finally:
            if not finished:
                self._abort(key, upload_id)

    def _warn_of_lock(self, url: str, err: Exception) -> None:
        """
        :param url: The URL of a lock whose block has ended.
        :type url: str
        :param err: What the end of the lock failed with.
        :type err: Exception
        """
        if isinstance(err, IHS3LockLost):
            LOG.warning(
                "The lock %s was lost before its work was done: another host may have built the image too.", url
            )
        else:
            LOG.warning("Couldn't release the lock %s: %s. Its lease ends it.", url, S3Failure(err))
