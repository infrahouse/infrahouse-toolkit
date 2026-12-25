"""
Fixtures for the slot image's tests: a stand-in for S3 (``fake_s3.py``), one for runnerd (``fake_runnerd.py``), and the
hosts of a pool, which run the real command, ``ih-github runner-slot-image``.

A host runs the command in the test's own process, which is quick, or in a process of its own, for the tests with two
hosts at once or with a host that dies. The clocks are real, and what takes long is made short: the pauses between two
looks, the size of a part, and botocore's pauses between two tries. A lease is never waited for: the stand-in's clock is
moved.
"""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import ExitStack
from importlib import import_module
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List
from unittest import mock

import pytest
from click.testing import CliRunner, Result

from infrahouse_toolkit.cli.ih_github import ih_github
from infrahouse_toolkit.github_runner.slot_image.tests.fake_s3 import FakeS3

FAKE_RUNNERD = Path(__file__).with_name("fake_runnerd.py")
#: An image's ID, and its keys in the bucket.
IMAGE_ID = "0123456789abcdef" * 4
IMAGE_KEY = f"images/{IMAGE_ID}.qcow2"
LOCK_KEY = f"locks/{IMAGE_ID}"
#: The size of a part in these tests.
PART_SIZE = 64 * 1024
#: The text that the stand-in for runnerd repeats 1000 times: an image of 4 parts.
IMAGE_TEXT = "0123456789" * 25
IMAGE = (IMAGE_TEXT * 1000).encode()
#: What is at a host's output before the command runs, if anything.
OLD_IMAGE = b"an older image"
#: How long a test waits for something that must happen, in seconds, before it fails.
PATIENCE = 30

#: What is made short: an object of the code under test, its attribute, and the value in these tests.
SHORT = [
    ("infrahouse_toolkit.github_runner.slot_image.bucket:SlotImageBucket", "PART_SIZE", PART_SIZE),
    ("infrahouse_toolkit.github_runner.slot_image.runner_slot_image:RunnerSlotImage", "POLL_SECONDS", 0.05),
    ("infrahouse_toolkit.github_runner.slot_image.stop:StopSignals", "TICK", 0.02),
    ("botocore.retries.standard:ExponentialBackoff", "delay_amount", lambda self, context: 0),
]
#: A program that runs the command as a host of its own does.
PROGRAM = """
import sys
from infrahouse_toolkit.cli.ih_github import ih_github
from infrahouse_toolkit.github_runner.slot_image.tests.conftest import shortened

with shortened():
    ih_github(sys.argv[1:])
"""


def shortened() -> ExitStack:
    """
    :return: A context manager: what takes long is short in its ``with`` block.
    :rtype: ExitStack
    """
    stack = ExitStack()
    for target, attribute, value in SHORT:
        module, name = target.split(":")
        stack.enter_context(mock.patch.object(getattr(import_module(module), name), attribute, value))
    return stack


def wait_until(happened: Callable[[], Any], what: str = "it") -> Any:
    """
    Wait for something, and fail if it doesn't happen in :data:`PATIENCE` seconds.

    :param happened: Whether it has.
    :type happened: Callable
    :param what: Its name, for the failure.
    :type what: str
    :return: What ``happened()`` gave.
    :rtype: Any
    """
    until = time.monotonic() + PATIENCE
    while not (value := happened()):
        assert time.monotonic() < until, f"{what} didn't happen in {PATIENCE} seconds"
        time.sleep(0.01)
    return value


def finish(process: subprocess.Popen) -> str:
    """
    Wait for a host's process to end.

    :param process: The process.
    :type process: subprocess.Popen
    :return: Its output.
    :rtype: str
    """
    return process.communicate(timeout=PATIENCE)[0]


class Host:
    """
    One host of the pool: its directory, with runnerd's config and the output, and the command it runs.

    :param directory: The host's directory.
    :type directory: Path
    :param s3: The stand-in for S3.
    :type s3: FakeS3
    :param config: What the stand-in for runnerd does, over the defaults (see ``fake_runnerd.py``).
    :type config: Any
    """

    def __init__(self, directory: Path, s3: FakeS3, **config: Any) -> None:
        directory.mkdir()
        self.directory = directory
        self.output = directory / "slot.qcow2"
        self.config = directory / "image.json"
        self.gate = directory / "gate"
        self._s3 = s3
        self._record = directory / "record"
        self.processes: List[subprocess.Popen] = []
        defaults = {"id": f"{IMAGE_ID}\n", "image": IMAGE_TEXT, "record": str(self._record)}
        self.config.write_text(json.dumps({**defaults, **config}), encoding="utf-8")

    # --- Public properties ---

    @property
    def builds(self) -> List[Dict[str, Any]]:
        """
        :return: The runs of ``slot-image`` so far.
        :rtype: list
        """
        return [run for run in self.runs if run["argv"][1] == "slot-image"]

    @property
    def files(self) -> List[str]:
        """
        :return: The names of the files beside the output, the output among them, without the test's own.
        :rtype: list
        """
        return sorted(path.name for path in self.directory.iterdir() if path.name.startswith("slot.qcow2"))

    @property
    def runs(self) -> List[Dict[str, Any]]:
        """
        :return: The runs of runnerd so far, as its stand-in recorded them.
        :rtype: list
        """
        if not self._record.exists():
            return []
        return [json.loads(line) for line in self._record.read_text(encoding="utf-8").splitlines(keepends=False)]

    # --- Public methods ---

    def arguments(self, **options: Any) -> List[str]:
        """
        :param options: Options of the command, over the defaults. One that is None is left out.
        :type options: Any
        :return: The command's arguments.
        :rtype: list
        """
        defaults = {
            "bucket": self._s3.bucket,
            "region": "us-west-1",
            "runnerd": FAKE_RUNNERD,
            "config": self.config,
            "output": self.output,
        }
        given = {name: value for name, value in {**defaults, **options}.items() if value is not None}
        return ["runner-slot-image", *(text for name, value in given.items() for text in (f"--{name}", str(value)))]

    def run(self, debug: bool = False, **options: Any) -> Result:
        """
        Run the command to its end, in this process.

        :param debug: Give ``ih-github`` its ``--debug``.
        :type debug: bool
        :param options: Options of the command, as :meth:`arguments` takes them.
        :type options: Any
        :return: The result.
        :rtype: Result
        """
        with shortened(), mock.patch.dict(os.environ, self._s3.environment):
            result = CliRunner().invoke(ih_github, [*(["--debug"] if debug else []), *self.arguments(**options)])
        # An exception that isn't the command's exit is a bug, with its own traceback.
        if result.exception is not None and not isinstance(result.exception, SystemExit):
            raise result.exception
        return result

    def signal_on(self, happened: Callable[[], Any], signum: int = signal.SIGTERM) -> None:
        """
        Signal this process, in which the command runs.

        :param happened: The signal comes as soon as this is true.
        :type happened: Callable
        :param signum: The signal.
        :type signum: int
        """

        self.when(happened, lambda: os.kill(os.getpid(), signum))

    def start(self, **options: Any) -> subprocess.Popen:
        """
        Start the command in a process of its own. Its stdin has text, which is nobody's business.

        :param options: Options of the command, as :meth:`arguments` takes them.
        :type options: Any
        :return: The process.
        :rtype: subprocess.Popen
        """
        with open(self.config, encoding="utf-8") as text:
            process = subprocess.Popen(  # pylint: disable=consider-using-with
                [sys.executable, "-c", PROGRAM, *self.arguments(**options)],
                env={**os.environ, **self._s3.environment},
                stdin=text,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
        self.processes.append(process)
        return process

    @staticmethod
    def when(happened: Callable[[], Any], then: Callable[[], Any]) -> None:
        """
        Do something as soon as something else happened, while the command runs in this process.

        :param happened: Whether it has.
        :type happened: Callable
        :param then: What to do.
        :type then: Callable
        """

        def _watch() -> None:
            """Wait for the one, and do the other."""
            wait_until(happened)
            then()

        threading.Thread(target=_watch, daemon=True).start()


class Pool:
    """
    The hosts of a pool, which share a bucket.

    :param directory: Where the hosts' directories go.
    :type directory: Path
    :param s3: The stand-in for S3.
    :type s3: FakeS3
    """

    def __init__(self, directory: Path, s3: FakeS3) -> None:
        self._directory = directory
        self._s3 = s3
        self.hosts: List[Host] = []

    def host(self, **config: Any) -> Host:
        """
        :param config: What the stand-in for runnerd does on the host.
        :type config: Any
        :return: A new host.
        :rtype: Host
        """
        host = Host(self._directory / f"host-{len(self.hosts)}", self._s3, **config)
        self.hosts.append(host)
        return host

    def gated_host(self, **config: Any) -> Host:
        """
        :param config: What the stand-in for runnerd does on the host.
        :type config: Any
        :return: A new host whose build ends only when the test makes its ``gate``.
        :rtype: Host
        """
        return self.host(gate=str(self._directory / f"host-{len(self.hosts)}" / "gate"), **config)


def alive(pid: int) -> bool:
    """
    :param pid: A process's ID.
    :type pid: int
    :return: Whether the process runs. A zombie doesn't.
    :rtype: bool
    """
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


@pytest.fixture(name="s3")
def _s3() -> Iterator[FakeS3]:
    """
    :return: The stand-in for S3, with an empty bucket.
    :rtype: Iterator
    """
    with FakeS3() as s3:
        yield s3


@pytest.fixture(name="pool")
def _pool(tmp_path: Path, s3: FakeS3) -> Iterator[Pool]:
    """
    :param tmp_path: The test's directory.
    :type tmp_path: Path
    :param s3: The stand-in for S3.
    :type s3: FakeS3
    :return: A pool without hosts. What still runs at the end of the test is killed.
    :rtype: Iterator
    """
    pool = Pool(tmp_path, s3)
    yield pool
    for host in pool.hosts:
        for process in host.processes:
            process.kill()
            process.wait()
            process.stdout.close()
        for pid in [pid for run in host.runs for pid in run["pids"] if alive(pid)]:
            os.kill(pid, signal.SIGKILL)


@pytest.fixture(name="host")
def _host(pool: Pool) -> Host:
    """
    :param pool: The pool.
    :type pool: Pool
    :return: One host, whose runnerd works.
    :rtype: Host
    """
    return pool.host()
