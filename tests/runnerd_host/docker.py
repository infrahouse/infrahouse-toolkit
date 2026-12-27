"""
The Docker client, and the containers and the image of one session of the tests.
"""

import re
import subprocess
import time
import uuid
from pathlib import Path
from typing import List, Optional

LABEL = "infrahouse-toolkit.runnerd-host-tests"


class Docker:
    """
    The Docker client, for one session of the tests.

    Two sessions don't meet: each has an ID of its own, which its image and its containers have as a label. Whatever
    way a session ends, nothing of it stays: :meth:`clean_up` removes what has the label, and a container whose session
    has died without that ends by itself after :attr:`LIFETIME`, and Docker then removes it.
    """

    #: How long one command may take, in seconds. The image's first build takes longest.
    SECONDS = 900
    #: How long a container lives, in systemd's words. The tests take some minutes.
    LIFETIME = "1h"
    #: How long Docker has to remove the containers, in seconds.
    REMOVAL_SECONDS = 60

    def __init__(self) -> None:
        self._label = f"{LABEL}={uuid.uuid4().hex}"
        self._image = ""

    # --- Public properties ---

    @property
    def architecture(self) -> str:
        """
        :return: The architecture that Docker runs, in Debian's words.
        """
        return self.run("version", "--format", "{{.Server.Arch}}", check=True).stdout.strip()

    @property
    def containers(self) -> List[str]:
        """
        :return: The IDs of this session's containers, running or not.
        """
        return self.run("ps", "--all", "--quiet", f"--filter=label={self._label}", check=True).stdout.split()

    # --- Public methods ---

    def build(self, directory: Path) -> None:
        """
        Build the hosts' image. The label makes it this session's own.

        :param directory: Where its Dockerfile is.
        """
        built = self.run("build", "--quiet", f"--label={self._label}", str(directory))
        assert built.returncode == 0, f"docker build: {built.stdout}{built.stderr}"
        self._image = built.stdout.strip()

    def clean_up(self) -> None:
        """
        Remove every container of this session, whatever became of it, and its image.

        :raises TimeoutError: If a container is still there after :attr:`REMOVAL_SECONDS`.
        """
        deadline = time.monotonic() + self.REMOVAL_SECONDS
        # A container that is ending removes itself, and a removal of it then fails. What counts is that it is gone.
        while containers := self.containers:
            if time.monotonic() > deadline:
                raise TimeoutError(f"Docker hasn't removed {containers} in {self.REMOVAL_SECONDS} s")
            self.run("rm", "--force", "--volumes", *containers)
            time.sleep(0.2)
        if self._image:
            self.run("image", "rm", self._image, check=True)

    def run(self, *args: str, check: bool = False, text: Optional[str] = None) -> "subprocess.CompletedProcess[str]":
        """
        :param args: The arguments of ``docker``.
        :param check: Whether a failure raises.
        :param text: Its standard input.
        :return: Its exit code and its output.
        :raises subprocess.CalledProcessError: With ``check``, when it fails.
        :raises subprocess.TimeoutExpired: When it takes too long.
        """
        return subprocess.run(
            ["docker", *args], capture_output=True, text=True, check=check, input=text, timeout=self.SECONDS
        )

    def start(self, lifetime: str = LIFETIME) -> str:
        """
        Start a host. Its systemd needs a privileged container.

        :param lifetime: How long it lives, unless it is removed before.
        :return: The container's ID.
        """
        started = self.run(
            "run",
            "--detach",
            "--rm",
            "--privileged",
            "--cgroupns=private",
            "--network=none",
            "--tmpfs=/run",
            "--tmpfs=/tmp",
            f"--env=LIFETIME={lifetime}",
            f"--label={self._label}",
            self._image,
        )
        assert started.returncode == 0, f"docker run: {started.stdout}{started.stderr}"
        container = started.stdout.strip()
        assert re.fullmatch("[0-9a-f]{64}", container), container
        return container
