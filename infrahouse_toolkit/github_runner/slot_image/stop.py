"""
SIGTERM and Ctrl-C, for work that must not be cut off in the middle of a step.
"""

import signal
import time
from concurrent.futures import wait
from concurrent.futures.thread import ThreadPoolExecutor
from types import FrameType, TracebackType
from typing import Callable, Dict, Optional, Type, TypeVar

Result = TypeVar("Result")


class StopSignals:
    """
    A request to stop, made with SIGTERM or SIGINT (Ctrl-C) while the ``with`` block runs.

    A signal only records the request. The work asks for it between its steps, with :meth:`check`, which raises
    :class:`SystemExit` with the shell's exit code for the signal. So no step ends half-way: an upload that was begun is
    known by its ID and can be aborted, and a lock that was taken is released. An exception that a signal handler
    raises can come between S3's answer and the line that keeps it.

    :meth:`check` raises :class:`SystemExit` because botocore takes any :class:`Exception` that comes up while it sends
    a request for a connection that broke, and sends the request again.

    The first signal counts. Later ones change nothing: the clean-up that the first one started is under way.

    Python runs a handler in the main thread only, between two instructions. A signal that another thread received, or
    that came just before the main thread began to wait, doesn't end that wait. So the main thread waits for nothing
    that has no end of its own, but in steps of :attr:`TICK`: with :meth:`sleep`, or with :meth:`run` for work that
    waits somewhere inside.
    """

    #: The signals that ask the command to stop.
    SIGNALS = (signal.SIGTERM, signal.SIGINT)
    #: How long a wait goes on without asking for a stop, in seconds.
    TICK = 0.2

    def __init__(self) -> None:
        self._signum: Optional[int] = None
        self._previous: Dict[int, object] = {}

    def __enter__(self) -> "StopSignals":
        """
        Install the handlers. Only the main thread can.

        :return: The object itself.
        :rtype: StopSignals
        """
        for signum in self.SIGNALS:
            self._previous[signum] = signal.signal(signum, self._record)
        return self

    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc_value: Optional[BaseException],
        exc_traceback: Optional[TracebackType],
    ) -> None:
        """
        Restore the handlers that were there before.

        :param exc_type: The class of the exception that ended the block, if one did.
        :type exc_type: type
        :param exc_value: The exception.
        :type exc_value: BaseException
        :param exc_traceback: Its traceback.
        :type exc_traceback: TracebackType
        """
        for signum, previous in self._previous.items():
            # None: the previous handler wasn't installed from Python. The default is the closest to it.
            signal.signal(signum, signal.SIG_DFL if previous is None else previous)

    # --- Public properties ---

    @property
    def name(self) -> Optional[str]:
        """
        :return: The name of the signal that asked for the stop, such as ``SIGTERM``. None if none did.
        :rtype: str
        """
        return None if self._signum is None else signal.Signals(self._signum).name

    @property
    def requested(self) -> bool:
        """
        :return: Whether a signal asked for a stop.
        :rtype: bool
        """
        return self._signum is not None

    # --- Public methods ---

    def check(self) -> None:
        """
        Go on, unless a signal asked for a stop. Any thread may call it.

        :raises SystemExit: If a signal did, with the exit code 128 plus the signal's number.
        """
        if self._signum is not None:
            raise SystemExit(128 + self._signum)

    def run(self, work: Callable[..., Result], /, *args: object, **kwargs: object) -> Result:
        """
        Do work in another thread, while the main thread, which calls this, waits for its end. A signal is noticed
        within :attr:`TICK`, wherever the work waits. It doesn't end the work: that has to ask for a stop itself.

        :param work: The work.
        :type work: Callable
        :param args: Its arguments.
        :type args: object
        :param kwargs: Its keyword arguments.
        :type kwargs: object
        :return: What it returned. What it raised is raised here.
        :rtype: Result
        """
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(work, *args, **kwargs)
            while not wait([future], timeout=self.TICK).done:
                pass
            return future.result()

    def sleep(self, seconds: float) -> None:
        """
        Sleep, and wake up soon after a signal that asks for a stop.

        :param seconds: For how long.
        :type seconds: float
        :raises SystemExit: If a signal asked for a stop.
        """
        until = time.monotonic() + seconds
        self.check()
        while (left := until - time.monotonic()) > 0:
            time.sleep(min(left, self.TICK))
            self.check()

    # --- Private methods ---

    def _record(self, signum: int, _frame: Optional[FrameType]) -> None:
        """
        The signals' handler. It sets an attribute and nothing else: a handler runs between any two instructions of the
        main thread, which may hold the lock of a logger or of an event.

        :param signum: The signal.
        :type signum: int
        :param _frame: The interrupted frame.
        :type _frame: FrameType
        """
        if self._signum is None:
            self._signum = signum
