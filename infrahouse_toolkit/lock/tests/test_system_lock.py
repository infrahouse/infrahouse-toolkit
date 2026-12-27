import signal
import subprocess
import sys
from pathlib import Path

import pytest

from infrahouse_toolkit.lock.exceptions import LockAcquireError
from infrahouse_toolkit.lock.system import SystemLock
from infrahouse_toolkit.timeout import timeout


def test_system_lock(tmpdir):
    lock_file = tmpdir.join("lock")
    with pytest.raises(TimeoutError):
        with timeout(1):
            with SystemLock(str(lock_file)):
                with SystemLock(str(lock_file)):
                    pass


@pytest.mark.timeout(3)
def test_system_lock_non_blocking(tmpdir):
    lock_file = tmpdir.join("lock")
    with pytest.raises(LockAcquireError):
        with SystemLock(str(lock_file)):
            with SystemLock(str(lock_file), blocking=False):
                pass


@pytest.mark.timeout(10)
def test_system_lock_lasts_until_a_child_that_has_it_ends(tmp_path: Path) -> None:
    """A holder that is killed never gets to the end of its block. Its child still holds the lock."""
    lock_file = str(tmp_path / "lock")
    holder = (
        "import os, signal, subprocess\n"
        "from infrahouse_toolkit.lock.system import SystemLock\n"
        f"lock = SystemLock({lock_file!r})\n"
        "with lock:\n"
        "    child = subprocess.Popen(['/bin/cat'], pass_fds=[lock.fileno()])\n"
        "    os.kill(os.getpid(), signal.SIGKILL)\n"
    )
    with subprocess.Popen([sys.executable, "-c", holder], stdin=subprocess.PIPE) as process:
        assert process.wait() == -signal.SIGKILL
        with pytest.raises(LockAcquireError):
            with SystemLock(lock_file, blocking=False):
                pass
        # The child reads this pipe until its end.
        process.stdin.close()
        with SystemLock(lock_file):
            pass
