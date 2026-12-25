"""
A stand-in for S3: one bucket, in memory, behind an HTTP server on localhost.

It is a server, not a patched client, so that several processes can share the bucket, as the hosts of a pool do, and so
that botocore and s3transfer run as they are: their retries, their threads and their parallel parts.

It has what the command relies on: the conditions of ``PutObject``, ``DeleteObject`` and ``CompleteMultipartUpload``,
ranges, multipart uploads, and the policy of the pool's bucket (terraform-aws-actions-runner's ``runnerd_bucket.tf``),
which denies an image without ``If-None-Match`` and a lock without a condition. Its clock is its own: a test moves it
(:meth:`FakeS3.pass_time`) instead of waiting for a lease.
"""

import hashlib
import itertools
import re
import threading
import time
from dataclasses import dataclass, field
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import TracebackType
from typing import Callable, Dict, List, Optional, Tuple, Type
from urllib.parse import parse_qs, unquote, urlsplit
from xml.etree import ElementTree

#: Text that no message and no log record of the command may have. The answers' error messages hold it.
SENTINEL = "text-of-an-answer-from-s3-9b1f"


@dataclass
class StoredObject:
    """An object in the bucket."""

    body: bytes
    metadata: Dict[str, str] = field(default_factory=dict)
    modified: float = 0.0
    #: An object's ETag, or an upload's: with a dash and the number of its parts.
    etag: str = ""


@dataclass
class Upload:
    """A multipart upload that isn't finished."""

    key: str
    metadata: Dict[str, str]
    parts: Dict[int, bytes] = field(default_factory=dict)


@dataclass
class Fault:  # pylint: disable=too-many-instance-attributes
    """
    What goes wrong with requests of one operation.

    :param operation: The operation, such as ``HeadObject``.
    :param status: The answer's HTTP status. None: the fault doesn't answer the request.
    :param code: The answer's error code.
    :param drop: Close the connection without an answer.
    :param cut: Send only half of an object's bytes, and close the connection.
    :param stall: How long to leave a request's body unread, in seconds.
    :param prefix: Only requests for keys that begin with it.
    :param after: How many requests to let through first.
    :param times: How many requests to spoil.
    :param lands: Do what the request asks before answering it so.
    :param then: Called before the request is handled, for a test to do something at that moment.
    """

    operation: str
    status: Optional[int] = None
    code: str = "InternalError"
    drop: bool = False
    cut: bool = False
    stall: float = 0
    prefix: str = ""
    after: int = 0
    times: float = float("inf")
    lands: bool = False
    then: Optional[Callable[[], None]] = None


@dataclass
class Request:
    """A request that the server got."""

    operation: str
    key: str
    headers: Dict[str, str]
    at: float


class FakeS3:  # pylint: disable=too-many-instance-attributes
    """
    The bucket and its server, which runs while the ``with`` block does.

    :param bucket: The bucket's name. A request for any other gets ``NoSuchBucket``.
    """

    def __init__(self, bucket: str = "example-pool-runnerd") -> None:
        self.bucket = bucket
        self.objects: Dict[str, StoredObject] = {}
        self.uploads: Dict[str, Upload] = {}
        self.faults: List[Fault] = []
        self.requests: List[Request] = []
        #: What was denied by the bucket's policy.
        self.denied: List[str] = []
        self.state = threading.RLock()
        self._ahead = 0.0
        self._ids = itertools.count(1)
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), type("Handler", (Handler,), {"fake": self}))
        self._server.daemon_threads = True

    def __enter__(self) -> "FakeS3":
        threading.Thread(target=self._server.serve_forever, args=(0.01,), daemon=True).start()
        return self

    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc_value: Optional[BaseException],
        exc_traceback: Optional[TracebackType],
    ) -> None:
        self._server.shutdown()
        self._server.server_close()

    @property
    def environment(self) -> Dict[str, str]:
        """The environment that has botocore call this server, with fake credentials and no configuration."""
        return {
            "AWS_ACCESS_KEY_ID": "fake-access-key-id",
            "AWS_SECRET_ACCESS_KEY": "fake-secret-access-key",
            "AWS_CONFIG_FILE": "/dev/null",
            "AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
            "AWS_EC2_METADATA_DISABLED": "true",
            "AWS_ENDPOINT_URL_S3": f"http://127.0.0.1:{self._server.server_port}",
        }

    def keys(self, prefix: str) -> List[str]:
        """The keys that begin with ``prefix``."""
        with self.state:
            return sorted(key for key in self.objects if key.startswith(prefix))

    def new_id(self) -> str:
        """An ID that no upload had."""
        return f"upload-{next(self._ids)}"

    def now(self) -> float:
        """The time by this server's clock."""
        return time.time() + self._ahead

    def operations(self, prefix: str = "") -> List[str]:
        """The operations of the requests so far for keys that begin with ``prefix``, in order."""
        with self.state:
            return [request.operation for request in self.requests if request.key.startswith(prefix)]

    def pass_time(self, seconds: float) -> None:
        """Move this server's clock forward. The hosts' clocks aren't moved."""
        self._ahead += seconds

    def put(self, key: str, body: bytes, **metadata: str) -> None:
        """Put an object in the bucket, as nobody's request."""
        with self.state:
            self.objects[key] = StoredObject(body, metadata, self.now(), f'"{hashlib.md5(body).hexdigest()}"')

    def put_image(self, image_id: str, body: bytes) -> None:
        """Put an image in the bucket, as another host's upload leaves it."""
        self.put(f"images/{image_id}.qcow2", body, sha256=hashlib.sha256(body).hexdigest())


class Handler(BaseHTTPRequestHandler):
    """Answers the requests of botocore's S3 client, with the bucket in the path."""

    protocol_version = "HTTP/1.1"
    fake: FakeS3

    # The names are BaseHTTPRequestHandler's.
    def do_DELETE(self) -> None:  # pylint: disable=invalid-name,missing-function-docstring
        self._handle()

    def do_GET(self) -> None:  # pylint: disable=invalid-name,missing-function-docstring
        self._handle()

    def do_HEAD(self) -> None:  # pylint: disable=invalid-name,missing-function-docstring
        self._handle()

    def do_POST(self) -> None:  # pylint: disable=invalid-name,missing-function-docstring
        self._handle()

    def do_PUT(self) -> None:  # pylint: disable=invalid-name,missing-function-docstring
        self._handle()

    def date_time_string(self, timestamp: Optional[float] = None) -> str:
        """The ``Date`` header: the fake's clock, in whole seconds."""
        return formatdate(int(self.fake.now() if timestamp is None else timestamp), usegmt=True)

    def log_message(self, format: str, *args: object) -> None:  # pylint: disable=redefined-builtin
        """No access log."""

    # --- Private methods ---

    def _abort_multipart_upload(self, _key: str, query: Dict[str, List[str]], _body: bytes) -> None:
        if self.fake.uploads.pop(query["uploadId"][0], None) is None:
            self._error(404, "NoSuchUpload")
        else:
            self._answer(204)

    def _answer(self, status: int, body: bytes = b"", cut: bool = False, **headers: str) -> None:
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        if "Content_Length" not in headers:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body[: len(body) // 2] if cut else body)
        if cut:
            self.close_connection = True

    def _complete_multipart_upload(self, key: str, query: Dict[str, List[str]], body: bytes) -> None:
        upload_id = query["uploadId"][0]
        upload = self.fake.uploads.get(upload_id)
        if upload is None:
            self._error(404, "NoSuchUpload")
            return
        if self.headers.get("If-None-Match") == "*" and key in self.fake.objects:
            self._error(412, "PreconditionFailed")
            return
        numbers = [int(found.text) for found in ElementTree.fromstring(body).iter() if found.tag.endswith("PartNumber")]
        assert numbers == sorted(upload.parts), "the end of the upload names other parts than were sent"
        content = b"".join(upload.parts[number] for number in numbers)
        del self.fake.uploads[upload_id]
        self.fake.objects[key] = StoredObject(
            content, upload.metadata, self.fake.now(), f'"{hashlib.md5(content).hexdigest()}-{len(numbers)}"'
        )
        self._answer(200, b"<CompleteMultipartUploadResult/>")

    def _create_multipart_upload(self, key: str, _query: Dict[str, List[str]], _body: bytes) -> None:
        upload_id = self.fake.new_id()
        self.fake.uploads[upload_id] = Upload(key, self._metadata())
        self._answer(
            200,
            f"<InitiateMultipartUploadResult><UploadId>{upload_id}</UploadId></InitiateMultipartUploadResult>".encode(),
        )

    def _delete_object(self, key: str, _query: Dict[str, List[str]], _body: bytes) -> None:
        stored = self.fake.objects.get(key)
        condition = self.headers.get("If-Match")
        if stored is None:
            self._error(404, "NoSuchKey") if condition else self._answer(204)
        elif condition not in (None, stored.etag):
            self._error(412, "PreconditionFailed")
        else:
            del self.fake.objects[key]
            self._answer(204)

    def _error(self, status: int, code: str) -> None:
        # The code and the names in S3's own answer are as anybody could have made them.
        body = (
            f"<Error><Code>{code}</Code><Message>{SENTINEL}\n{SENTINEL}</Message>"
            f"<BucketName>{SENTINEL}</BucketName><Key>{SENTINEL}</Key></Error>"
        ).encode()
        self._answer(status, body)

    def _fault(self, operation: str, key: str) -> Optional[Fault]:
        """The fault that spoils this request, if one does."""
        with self.fake.state:
            for fault in self.fake.faults:
                if fault.operation == operation and key.startswith(fault.prefix) and fault.times > 0:
                    if fault.after > 0:
                        fault.after -= 1
                        continue
                    fault.times -= 1
                    return fault
        return None

    def _get_object(self, key: str, _query: Dict[str, List[str]], _body: bytes, cut: bool = False) -> None:
        stored = self.fake.objects.get(key)
        if stored is None:
            self._error(404, "NoSuchKey")
            return
        if self.headers.get("If-Match") not in (None, stored.etag):
            self._error(412, "PreconditionFailed")
            return
        headers = {
            "ETag": stored.etag,
            "Last_Modified": self.date_time_string(stored.modified),
            **{f"x-amz-meta-{name}": value for name, value in stored.metadata.items()},
        }
        found = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        if self.command == "HEAD":
            self._answer(200, Content_Length=str(len(stored.body)), **headers)
        elif found:
            first, last = int(found[1]), min(int(found[2] or len(stored.body)), len(stored.body) - 1)
            headers["Content_Range"] = f"bytes {first}-{last}/{len(stored.body)}"
            self._answer(206, stored.body[first : last + 1], cut, **headers)
        else:
            self._answer(200, stored.body, cut, **headers)

    def _handle(self) -> None:
        operation, key, query = self._parse()
        fake = self.fake
        with fake.state:
            fake.requests.append(Request(operation, key, dict(self.headers), time.monotonic()))
        fault = self._fault(operation, key)
        if fault is not None:
            time.sleep(fault.stall)
        size = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(size)
        if len(body) < size:
            # The client gave up in the middle of the body.
            self.close_connection = True
            return
        if fault is not None and fault.then is not None:
            fault.then()
        with fake.state:
            if fault is not None and (fault.drop or fault.status):
                if fault.lands:
                    self._run_quietly(operation, key, query, body)
                if fault.drop:
                    self.close_connection = True
                else:
                    self._error(fault.status, fault.code)
            elif urlsplit(self.path).path.split("/")[1] != fake.bucket:
                self._error(404, "NoSuchBucket")
            elif self._is_denied(operation, key):
                fake.denied.append(f"{operation} {key}")
                self._error(403, "AccessDenied")
            elif fault is not None and fault.cut:
                self._get_object(key, query, body, cut=True)
            else:
                self._run(operation, key, query, body)

    _head_object = _get_object

    def _is_denied(self, operation: str, key: str) -> bool:
        """Whether the bucket's policy denies the request, to whomever."""
        unconditional = "If-None-Match" not in self.headers
        if key.startswith("images/"):
            return operation in ("PutObject", "CompleteMultipartUpload") and unconditional
        if key.startswith("locks/"):
            return operation in ("PutObject", "DeleteObject") and unconditional and "If-Match" not in self.headers
        return True

    def _metadata(self) -> Dict[str, str]:
        prefix = "x-amz-meta-"
        return {
            name.lower()[len(prefix) :]: value
            for name, value in self.headers.items()
            if name.lower().startswith(prefix)
        }

    def _parse(self) -> Tuple[str, str, Dict[str, List[str]]]:
        """The request's operation, key and query."""
        url = urlsplit(self.path)
        query = parse_qs(url.query, keep_blank_values=True)
        operation = {
            ("DELETE", False): "DeleteObject",
            ("DELETE", True): "AbortMultipartUpload",
            ("GET", False): "GetObject",
            ("HEAD", False): "HeadObject",
            ("POST", False): "CreateMultipartUpload",
            ("POST", True): "CompleteMultipartUpload",
            ("PUT", False): "PutObject",
            ("PUT", True): "UploadPart",
        }[(self.command, "uploadId" in query)]
        return operation, unquote(url.path.split("/", 2)[2]), query

    def _put_object(self, key: str, _query: Dict[str, List[str]], body: bytes) -> None:
        stored = self.fake.objects.get(key)
        if self.headers.get("If-None-Match") == "*" and stored is not None:
            self._error(412, "PreconditionFailed")
        elif "If-Match" in self.headers and stored is None:
            self._error(404, "NoSuchKey")
        elif "If-Match" in self.headers and self.headers["If-Match"] != stored.etag:
            self._error(412, "PreconditionFailed")
        else:
            self.fake.put(key, body, **self._metadata())
            self._answer(200, ETag=self.fake.objects[key].etag)

    def _run(self, operation: str, key: str, query: Dict[str, List[str]], body: bytes) -> None:
        name = re.sub(r"(?<!^)(?=[A-Z])", "_", operation).lower()
        getattr(self, f"_{name}")(key, query, body)

    def _run_quietly(self, operation: str, key: str, query: Dict[str, List[str]], body: bytes) -> None:
        """Do what the request asks, and answer nothing."""
        answer, self._answer = self._answer, lambda *_arguments, **_headers: None
        try:
            self._run(operation, key, query, body)
        finally:
            self._answer = answer

    def _upload_part(self, _key: str, query: Dict[str, List[str]], body: bytes) -> None:
        upload = self.fake.uploads.get(query["uploadId"][0])
        if upload is None:
            self._error(404, "NoSuchUpload")
            return
        upload.parts[int(query["partNumber"][0])] = body
        self._answer(200, ETag=f'"{hashlib.md5(body).hexdigest()}"')
