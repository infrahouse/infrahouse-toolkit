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
import sys
import threading
import time
from dataclasses import dataclass, field
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import TracebackType
from typing import Any, Callable, Dict, List, Optional, Tuple, Type
from urllib.parse import parse_qs, unquote, urlsplit
from xml.etree import ElementTree

#: Text that no message and no log record of the command may have. The answers' error messages hold it.
SENTINEL = "text-of-an-answer-from-s3-9b1f"


@dataclass
class StoredObject:
    """An object in the bucket."""

    #: Its bytes.
    body: bytes
    #: Its metadata, by the names without their prefix.
    metadata: Dict[str, str] = field(default_factory=dict)
    #: When it was written, by the server's clock.
    modified: float = 0.0
    #: An object's ETag, or an upload's: with a dash and the number of its parts.
    etag: str = ""


@dataclass
class Upload:
    """A multipart upload that isn't finished."""

    #: The key of the object that it is to be.
    key: str
    #: The object's metadata.
    metadata: Dict[str, str]
    #: The parts so far, by their numbers.
    parts: Dict[int, bytes] = field(default_factory=dict)


@dataclass
class Fault:  # pylint: disable=too-many-instance-attributes
    """
    What goes wrong with requests of one operation.

    :param operation: The operation, such as ``HeadObject``.
    :type operation: str
    :param status: The answer's HTTP status. None: the fault doesn't answer the request.
    :type status: int
    :param code: The answer's error code.
    :type code: str
    :param drop: Close the connection without an answer.
    :type drop: bool
    :param lost: Do what the request asks for, and close the connection without an answer.
    :type lost: bool
    :param cut: Send only half of an object's bytes, and close the connection.
    :type cut: bool
    :param stall: How long to leave a request's body unread, in seconds.
    :type stall: float
    :param without: A header or an element that the answer to a request that succeeds doesn't have.
    :type without: str
    :param malformed: A header that has text of another form in that answer.
    :type malformed: str
    :param value: That text.
    :type value: str
    :param extra: A line that the answer has after its headers, whatever the answer is.
    :type extra: str
    :param garbled: Answer with a body that is no XML, whatever the answer is.
    :type garbled: bool
    :param prefix: Only requests for keys that begin with it.
    :type prefix: str
    :param after: How many requests to let through first.
    :type after: int
    :param times: How many requests to spoil.
    :type times: float
    :param then: Called before the request is handled, for a test to do something at that moment.
    :type then: Callable
    """

    operation: str
    status: Optional[int] = None
    code: str = "InternalError"
    drop: bool = False
    lost: bool = False
    cut: bool = False
    stall: float = 0
    without: str = ""
    malformed: str = ""
    value: str = SENTINEL
    extra: str = ""
    garbled: bool = False
    prefix: str = ""
    after: int = 0
    times: float = float("inf")
    then: Optional[Callable[[], object]] = None


@dataclass
class Request:
    """A request that the server got."""

    #: Its operation.
    operation: str
    #: Its key.
    key: str
    #: Its headers.
    headers: Dict[str, str]
    #: When it arrived, by ``time.monotonic()``.
    at: float
    #: When the server was done with it. None while it isn't.
    done: Optional[float] = None


class Server(ThreadingHTTPServer):
    """
    The server. A client that closes its connection before it has the whole answer is nothing to tell of.
    """

    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        """
        Print the traceback of a mistake in the fake, on stderr.

        :param request: The connection.
        :type request: Any
        :param client_address: Its other end.
        :type client_address: Any
        """
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


class FakeS3:  # pylint: disable=too-many-instance-attributes
    """
    The bucket and its server, which runs while the ``with`` block does.

    :param bucket: The bucket's name. A request for any other gets ``NoSuchBucket``.
    :type bucket: str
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
        self._server = Server(("127.0.0.1", 0), type("Handler", (Handler,), {"fake": self}))

    def __enter__(self) -> "FakeS3":
        """
        Start the server.

        :return: The object itself.
        :rtype: FakeS3
        """
        threading.Thread(target=self._server.serve_forever, args=(0.01,), daemon=True).start()
        return self

    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc_value: Optional[BaseException],
        exc_traceback: Optional[TracebackType],
    ) -> None:
        """
        Stop the server.

        :param exc_type: The class of the exception that ended the block, if one did.
        :type exc_type: type
        :param exc_value: The exception.
        :type exc_value: BaseException
        :param exc_traceback: Its traceback.
        :type exc_traceback: TracebackType
        """
        self._server.shutdown()
        self._server.server_close()

    # --- Public properties ---

    @property
    def environment(self) -> Dict[str, str]:
        """
        :return: The environment that has botocore call this server, with fake credentials and no configuration.
        :rtype: dict
        """
        return {
            "AWS_ACCESS_KEY_ID": "fake-access-key-id",
            "AWS_SECRET_ACCESS_KEY": "fake-secret-access-key",
            "AWS_CONFIG_FILE": "/dev/null",
            "AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
            "AWS_EC2_METADATA_DISABLED": "true",
            "AWS_ENDPOINT_URL_S3": f"http://127.0.0.1:{self._server.server_port}",
        }

    # --- Public methods ---

    def keys(self, prefix: str) -> List[str]:
        """
        :param prefix: How the keys begin.
        :type prefix: str
        :return: The keys that do, sorted.
        :rtype: list
        """
        with self.state:
            return sorted(key for key in self.objects if key.startswith(prefix))

    def new_id(self) -> str:
        """
        :return: An ID that no upload had.
        :rtype: str
        """
        return f"upload-{next(self._ids)}"

    def now(self) -> float:
        """
        :return: The time by this server's clock.
        :rtype: float
        """
        return time.time() + self._ahead

    def operations(self, prefix: str = "") -> List[str]:
        """
        :param prefix: How the keys begin.
        :type prefix: str
        :return: The operations of the requests so far for such keys, in order.
        :rtype: list
        """
        return [request.operation for request in self.requests_for(prefix)]

    def pass_time(self, seconds: float) -> None:
        """
        Move this server's clock forward. The hosts' clocks aren't moved.

        :param seconds: By how much.
        :type seconds: float
        """
        self._ahead += seconds

    def put(self, key: str, body: bytes, **metadata: str) -> None:
        """
        Put an object in the bucket, as nobody's request.

        :param key: Its key.
        :type key: str
        :param body: Its bytes.
        :type body: bytes
        :param metadata: Its metadata.
        :type metadata: str
        """
        with self.state:
            self.objects[key] = StoredObject(body, metadata, self.now(), f'"{hashlib.md5(body).hexdigest()}"')

    def put_image(self, image_id: str, body: bytes) -> None:
        """
        Put an image in the bucket, as another host's upload leaves it.

        :param image_id: The image's ID.
        :type image_id: str
        :param body: Its bytes.
        :type body: bytes
        """
        self.put(f"images/{image_id}.qcow2", body, sha256=hashlib.sha256(body).hexdigest())

    def requests_for(self, prefix: str = "", operation: str = "") -> List[Request]:
        """
        :param prefix: How the keys begin.
        :type prefix: str
        :param operation: The operation. Any if empty.
        :type operation: str
        :return: The requests so far for such keys, in the order in which they arrived.
        :rtype: list
        """
        with self.state:
            return [
                request
                for request in self.requests
                if request.key.startswith(prefix) and operation in ("", request.operation)
            ]


class Handler(BaseHTTPRequestHandler):
    """Answers the requests of botocore's S3 client, with the bucket in the path."""

    protocol_version = "HTTP/1.1"
    fake: FakeS3
    #: What goes wrong with the request that is being handled, if anything.
    fault: Optional[Fault] = None

    # --- Public methods ---

    # The names are BaseHTTPRequestHandler's.
    def do_DELETE(self) -> None:  # pylint: disable=invalid-name
        """Handle a DELETE."""
        self._handle()

    def do_GET(self) -> None:  # pylint: disable=invalid-name
        """Handle a GET."""
        self._handle()

    def do_HEAD(self) -> None:  # pylint: disable=invalid-name
        """Handle a HEAD."""
        self._handle()

    def do_POST(self) -> None:  # pylint: disable=invalid-name
        """Handle a POST."""
        self._handle()

    def do_PUT(self) -> None:  # pylint: disable=invalid-name
        """Handle a PUT."""
        self._handle()

    def date_time_string(self, timestamp: Optional[float] = None) -> str:
        """
        :param timestamp: A time by the fake's clock. None is now.
        :type timestamp: float
        :return: It as the ``Date`` header has it, in whole seconds.
        :rtype: str
        """
        return formatdate(int(self.fake.now() if timestamp is None else timestamp), usegmt=True)

    def log_message(self, format: str, *args: object) -> None:  # pylint: disable=redefined-builtin
        """
        Keep no access log.

        :param format: The message.
        :type format: str
        :param args: Its arguments.
        :type args: object
        """

    def send_header(self, keyword: str, value: str) -> None:
        """
        Send a header, unless the fault leaves it out.

        :param keyword: Its name.
        :type keyword: str
        :param value: Its value.
        :type value: str
        """
        if self.fault is not None and keyword == self.fault.malformed:
            value = self.fault.value
        if self.fault is None or keyword != self.fault.without:
            super().send_header(keyword, value)

    # --- Private methods ---

    def _abort_multipart_upload(self, _key: str, query: Dict[str, List[str]], _body: bytes) -> None:
        """
        Handle the operation, as all methods below that are named after one do.

        :param _key: The request's key.
        :type _key: str
        :param query: Its query.
        :type query: dict
        :param _body: Its body.
        :type _body: bytes
        """
        if self.fake.uploads.pop(query["uploadId"][0], None) is None:
            self._error(404, "NoSuchUpload")
        else:
            self._answer(204)

    def _answer(self, status: int, body: bytes = b"", cut: bool = False, **headers: str) -> None:
        """
        Answer the request.

        :param status: The HTTP status.
        :type status: int
        :param body: The body.
        :type body: bytes
        :param cut: Send half of the body, and close the connection.
        :type cut: bool
        :param headers: The headers, with underscores for dashes.
        :type headers: str
        """
        if self.fault is not None and self.fault.lost:
            self.close_connection = True
            return
        if self.fault is not None and self.fault.garbled:
            body = f"<{SENTINEL}\n{SENTINEL}".encode()
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        if "Content_Length" not in headers:
            self.send_header("Content-Length", str(len(body)))
        if self.fault is not None and self.fault.extra:
            # The last one: what comes after a line that is no header isn't read as headers.
            self._headers_buffer.append(f"{self.fault.extra}\r\n".encode())
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body[: len(body) // 2] if cut else body)
        if cut:
            self.close_connection = True

    def _complete_multipart_upload(self, key: str, query: Dict[str, List[str]], body: bytes) -> None:
        """
        Handle the operation. As S3 does, it refuses to end an upload without a part.

        :param key: The request's key.
        :type key: str
        :param query: Its query.
        :type query: dict
        :param body: Its body.
        :type body: bytes
        """
        upload_id = query["uploadId"][0]
        upload = self.fake.uploads.get(upload_id)
        if upload is None:
            self._error(404, "NoSuchUpload")
            return
        if self.headers.get("If-None-Match") == "*" and key in self.fake.objects:
            self._error(412, "PreconditionFailed")
            return
        numbers = (
            [int(found.text) for found in ElementTree.fromstring(body).findall(".//{*}PartNumber")] if body else []
        )
        if not numbers:
            self._error(400, "MalformedXML")
            return
        assert numbers == sorted(upload.parts), "the end of the upload names other parts than were sent"
        content = b"".join(upload.parts[number] for number in numbers)
        del self.fake.uploads[upload_id]
        self.fake.objects[key] = StoredObject(
            content, upload.metadata, self.fake.now(), f'"{hashlib.md5(content).hexdigest()}-{len(numbers)}"'
        )
        self._answer(200, b"<CompleteMultipartUploadResult/>")

    def _create_multipart_upload(self, key: str, _query: Dict[str, List[str]], _body: bytes) -> None:
        """
        Handle the operation.

        :param key: The request's key.
        :type key: str
        :param _query: Its query.
        :type _query: dict
        :param _body: Its body.
        :type _body: bytes
        """
        upload_id = self.fake.new_id()
        self.fake.uploads[upload_id] = Upload(key, self._metadata())
        told = (
            "" if self.fault is not None and self.fault.without == "UploadId" else f"<UploadId>{upload_id}</UploadId>"
        )
        self._answer(200, f"<InitiateMultipartUploadResult>{told}</InitiateMultipartUploadResult>".encode())

    def _delete_object(self, key: str, _query: Dict[str, List[str]], _body: bytes) -> None:
        """
        Handle the operation.

        :param key: The request's key.
        :type key: str
        :param _query: Its query.
        :type _query: dict
        :param _body: Its body.
        :type _body: bytes
        """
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
        """
        Answer the request with an error. The names in S3's own answer are as anybody could have made them.

        :param status: The HTTP status.
        :type status: int
        :param code: The error code.
        :type code: str
        """
        body = (
            f"<Error><Code>{code}</Code><Message>{SENTINEL}\n{SENTINEL}</Message>"
            f"<BucketName>{SENTINEL}</BucketName><Key>{SENTINEL}</Key></Error>"
        ).encode()
        self._answer(status, body)

    def _get_object(self, key: str, _query: Dict[str, List[str]], _body: bytes) -> None:
        """
        Handle ``GetObject`` and ``HeadObject``.

        :param key: The request's key.
        :type key: str
        :param _query: Its query.
        :type _query: dict
        :param _body: Its body.
        :type _body: bytes
        """
        stored = self.fake.objects.get(key)
        cut = self.fault is not None and self.fault.cut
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

    _head_object = _get_object

    def _handle(self) -> None:
        """Note the request, and answer it, or do to it what a fault says."""
        operation, key, query = self._parse()
        fake = self.fake
        request = Request(operation, key, dict(self.headers), time.monotonic())
        with fake.state:
            fake.requests.append(request)
        self.fault = fault = self._next_fault(operation, key)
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
            # Before the answer: the client goes on as soon as it has it.
            request.done = time.monotonic()
            if fault is not None and (fault.drop or fault.status):
                if fault.drop:
                    self.close_connection = True
                else:
                    self._error(fault.status, fault.code)
            elif urlsplit(self.path).path.split("/")[1] != fake.bucket:
                self._error(404, "NoSuchBucket")
            elif self._is_denied(operation, key):
                fake.denied.append(f"{operation} {key}")
                self._error(403, "AccessDenied")
            else:
                self._run(operation, key, query, body)

    def _is_denied(self, operation: str, key: str) -> bool:
        """
        :param operation: The request's operation.
        :type operation: str
        :param key: Its key.
        :type key: str
        :return: Whether the bucket's policy denies it, to whomever.
        :rtype: bool
        """
        unconditional = "If-None-Match" not in self.headers
        if key.startswith("images/"):
            return operation in ("PutObject", "CompleteMultipartUpload") and unconditional
        if key.startswith("locks/"):
            return operation in ("PutObject", "DeleteObject") and unconditional and "If-Match" not in self.headers
        return True

    def _metadata(self) -> Dict[str, str]:
        """
        :return: The metadata in the request's headers, by the names without their prefix.
        :rtype: dict
        """
        prefix = "x-amz-meta-"
        return {
            name.lower()[len(prefix) :]: value
            for name, value in self.headers.items()
            if name.lower().startswith(prefix)
        }

    def _next_fault(self, operation: str, key: str) -> Optional[Fault]:
        """
        :param operation: The request's operation.
        :type operation: str
        :param key: Its key.
        :type key: str
        :return: The fault that spoils it. None if none does.
        :rtype: Fault
        """
        with self.fake.state:
            for fault in self.fake.faults:
                if fault.operation == operation and key.startswith(fault.prefix) and fault.times > 0:
                    if fault.after > 0:
                        fault.after -= 1
                        continue
                    fault.times -= 1
                    return fault
        return None

    def _parse(self) -> Tuple[str, str, Dict[str, List[str]]]:
        """
        :return: The request's operation, key and query.
        :rtype: tuple
        """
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
        """
        Handle the operation.

        :param key: The request's key.
        :type key: str
        :param _query: Its query.
        :type _query: dict
        :param body: Its body.
        :type body: bytes
        """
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
        """
        Do what the request asks, and answer it.

        :param operation: Its operation.
        :type operation: str
        :param key: Its key.
        :type key: str
        :param query: Its query.
        :type query: dict
        :param body: Its body.
        :type body: bytes
        """
        name = re.sub(r"(?<!^)(?=[A-Z])", "_", operation).lower()
        getattr(self, f"_{name}")(key, query, body)

    def _upload_part(self, _key: str, query: Dict[str, List[str]], body: bytes) -> None:
        """
        Handle the operation.

        :param _key: The request's key.
        :type _key: str
        :param query: Its query.
        :type query: dict
        :param body: Its body.
        :type body: bytes
        """
        upload = self.fake.uploads.get(query["uploadId"][0])
        if upload is None:
            self._error(404, "NoSuchUpload")
            return
        upload.parts[int(query["partNumber"][0])] = body
        self._answer(200, ETag=f'"{hashlib.md5(body).hexdigest()}"')
