"""
Tests for how a runnerd host's files are read and written (SEC-94).
"""

import os
import signal
import stat
from pathlib import Path
from typing import Callable, List

import pytest

from infrahouse_toolkit.github_runner.exceptions import (
    IHRunnerdHostCommandTimeout,
    IHRunnerdHostFileError,
)
from infrahouse_toolkit.github_runner.runnerd_host.deadline import Deadline
from infrahouse_toolkit.github_runner.runnerd_host.files import HostFiles
from infrahouse_toolkit.github_runner.slot_image.stop import StopSignals

#: How long a test's step has, in seconds: longer than any test takes.
PATIENCE = 30


@pytest.fixture(name="files")
def _files() -> HostFiles:
    """
    :return: What reads and writes the files.
    """
    return HostFiles(StopSignals())


@pytest.mark.parametrize("umask", [0o000, 0o077])
def test_a_file(umask: int, files: HostFiles, tmp_path: Path) -> None:
    """It has its content and its mode, whatever the umask is. A file that is there already isn't touched."""
    path = str(tmp_path / "file")
    before = os.umask(umask)
    try:
        files.write(path, b"content", 0o644, Deadline(PATIENCE))
    finally:
        os.umask(before)
    assert (Path(path).read_bytes(), stat.S_IMODE(os.stat(path).st_mode)) == (b"content", 0o644)
    os.utime(path, (1, 1))
    files.write(path, b"content", 0o644, Deadline(PATIENCE))
    assert os.stat(path).st_mtime == 1
    files.write(path, b"content", 0o755, Deadline(PATIENCE))
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o755
    files.write(path, b"changed", 0o755, Deadline(PATIENCE))
    assert Path(path).read_bytes() == b"changed"
    assert os.listdir(tmp_path) == ["file"]


def test_a_file_is_on_the_disk(files: HostFiles, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its content is before it gets its name, and its name before the method returns: a crash can come at once."""
    done: List[str] = []
    fsync, replace = os.fsync, os.replace

    def _fsync(descriptor: int) -> None:
        """Note what it was."""
        done.append("directory" if stat.S_ISDIR(os.fstat(descriptor).st_mode) else "file")
        fsync(descriptor)

    def _replace(source: str, target: str) -> None:
        """Note it."""
        done.append("name")
        replace(source, target)

    monkeypatch.setattr(os, "fsync", _fsync)
    monkeypatch.setattr(os, "replace", _replace)
    files.write(str(tmp_path / "file"), b"content", 0o644, Deadline(PATIENCE))
    assert done == ["file", "name", "directory"]


@pytest.mark.parametrize("make", [os.mkfifo, lambda path: os.symlink("/no/such/file", path), Path.touch])
@pytest.mark.parametrize("name", ["file", "file.unfinished"])
def test_what_is_in_a_files_place(name: str, make: Callable[[Path], None], files: HostFiles, tmp_path: Path) -> None:
    """A named pipe isn't waited for, a link isn't followed, and what a killed run has left is replaced."""
    make(tmp_path / name)
    files.write(str(tmp_path / "file"), b"content", 0o644, Deadline(PATIENCE))
    assert (tmp_path / "file").read_bytes() == b"content"
    assert not (tmp_path / "file").is_symlink()
    assert os.listdir(tmp_path) == ["file"]


@pytest.mark.parametrize("name", ["file", "file.unfinished"])
def test_a_directory_in_a_files_place(name: str, files: HostFiles, tmp_path: Path) -> None:
    """It is an error, and the directory stays."""
    (tmp_path / name / "something").mkdir(parents=True)
    with pytest.raises(OSError):
        files.write(str(tmp_path / "file"), b"content", 0o644, Deadline(PATIENCE))
    assert (tmp_path / name / "something").is_dir()


def test_reading(tmp_path: Path) -> None:
    """A file is read up to its limit. Anything else at its path is an error, and nothing is waited for."""
    path = tmp_path / "file"
    path.write_bytes(b"12345")
    assert HostFiles.read(str(path), 5) == b"12345"
    with pytest.raises(IHRunnerdHostFileError, match="file is larger than 4 bytes"):
        HostFiles.read(str(path), 4)
    os.mkfifo(tmp_path / "pipe")
    with pytest.raises(IHRunnerdHostFileError, match="pipe isn't a file"):
        HostFiles.read(str(tmp_path / "pipe"), 5)
    with pytest.raises((IHRunnerdHostFileError, IsADirectoryError)):
        HostFiles.read(str(tmp_path), 5)
    with pytest.raises(FileNotFoundError):
        HostFiles.read(str(tmp_path / "nothing"), 5)


def test_what_exists(tmp_path: Path) -> None:
    """A link that leads nowhere does. What the system can't tell isn't "no"."""
    (tmp_path / "file").touch()
    (tmp_path / "link").symlink_to("nowhere")
    assert HostFiles.exists(str(tmp_path / "file")) and HostFiles.exists(str(tmp_path / "link"))
    assert not HostFiles.exists(str(tmp_path / "nothing"))
    with pytest.raises(NotADirectoryError):
        HostFiles.exists(str(tmp_path / "file" / "below"))


@pytest.mark.parametrize("is_file", [True, False])
def test_out_of_time(is_file: bool, files: HostFiles, tmp_path: Path) -> None:
    """Nothing is written once the step's time is over."""
    with pytest.raises(IHRunnerdHostCommandTimeout, match="its time is over"):
        if is_file:
            files.write(str(tmp_path / "file"), b"content", 0o644, Deadline(0))
        else:
            files.make_directory(str(tmp_path / "directory"), 0o755, Deadline(0))
    assert not os.listdir(tmp_path)


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
@pytest.mark.parametrize("is_file", [True, False])
def test_a_signal(is_file: bool, signum: signal.Signals, tmp_path: Path) -> None:
    """Nothing is written after it."""
    with StopSignals() as stop:
        files = HostFiles(stop)
        os.kill(os.getpid(), signum)
        with pytest.raises(SystemExit) as stopped:
            if is_file:
                files.write(str(tmp_path / "file"), b"content", 0o644, Deadline(PATIENCE))
            else:
                files.make_directory(str(tmp_path / "directory"), 0o755, Deadline(PATIENCE))
    assert stopped.value.code == 128 + signum
    assert not os.listdir(tmp_path)
