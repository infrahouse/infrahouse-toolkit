"""
Fixtures for the tests of a runnerd host's setup.
"""

import logging
from pathlib import Path

import pytest

from infrahouse_toolkit.github_runner.runnerd_host.tests.fake_host import FakeHost


@pytest.fixture(name="host")
def _host(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> FakeHost:
    """
    :param tmp_path: The host's root directory.
    :param caplog: The log, which has INFO in these tests.
    :return: A host that has just booted an ordinary Ubuntu image.
    """
    caplog.set_level(logging.INFO)
    return FakeHost(tmp_path)
