"""
Fixtures of the container tests of ``ih-github runnerd-host``: the Docker client with the hosts' image, and the hosts.
"""

import shutil
from pathlib import Path
from typing import Iterator

import pytest

from tests.runnerd_host.docker import Docker
from tests.runnerd_host.scenarios import Hosts, Scenarios

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
FAKE_S3 = ROOT / "infrahouse_toolkit/github_runner/slot_image/tests/fake_s3.py"


@pytest.fixture(name="docker", scope="session")
def _docker(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Docker]:
    """
    :return: The Docker client, with the hosts' image. At the end, this session's containers and its image are removed.
    """
    docker = Docker()
    packages = sorted((ROOT / "dist").glob(f"infrahouse-toolkit_*_{docker.architecture}.deb"))
    assert len(packages) == 1, (
        f"These tests install the package of dist/, and there has to be one for {docker.architecture}, not "
        f"{len(packages)}. Remove what is old, and run `make package-standalone`."
    )
    context = tmp_path_factory.mktemp("image")
    shutil.copytree(HERE / "world", context / "world")
    shutil.copy(HERE / "Dockerfile", context)
    shutil.copy(FAKE_S3, context)
    shutil.copy(packages[0], context / "toolkit.deb")
    try:
        docker.build(context)
        yield docker
    finally:
        docker.clean_up()


@pytest.fixture(name="hosts", scope="session")
def _hosts(docker: Docker) -> Hosts:
    """
    :return: Of each scenario, by its name, the host as it is at the scenario's end.
    """
    return Scenarios(docker).run()
