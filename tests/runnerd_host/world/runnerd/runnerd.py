"""
Stand-in for runnerd: ``slot-image-id`` and ``slot-image`` make the slot image, ``build`` makes the config's slots, and
``run`` runs until it is stopped.

``build`` treats a slot that exists as the real one does: without ``--force`` it counts as built, whether or not it has
its snapshot. ``run`` drains on a SIGTERM: it ends once the host has no file ``/world/draining``.
"""

import hashlib
import json
import re
import shutil
import signal
import sys
import time
import uuid
from pathlib import Path
from typing import List, NoReturn


class StandIn:
    """
    One call of runnerd.

    :param arguments: The arguments of the call: the command, then the options.
    """

    WORLD = Path("/world")
    #: What of the config the image's ID covers, besides the cloud-init file's content.
    IN_THE_ID = ["image", "disk", "apt_repositories", "packages", "prepull_images"]

    def __init__(self, arguments: List[str]) -> None:
        self._arguments = arguments
        self._call = "runnerd.py " + " ".join(arguments)
        self._config = json.loads(Path(self._option("--config")).read_text(encoding="utf-8"))

    def build(self) -> int:
        """
        Makes the slots. Made to fail, it fails as a real build may: the first slot is built, and the second one is
        left half-made.

        :return: The exit code.
        """
        for number in range(1, self._config["slots"] + 1):
            slot = self.WORLD / "vms" / f"{self._config['host']}-{number}"
            if slot.exists():
                if "--force" not in self._arguments:
                    print(f"[{slot.name}] exists; --force rebuilds it")
                    continue
                shutil.rmtree(slot)
            slot.mkdir()
            if number == 2 and not self._goes_on():
                print(f"stand-in: {self._call}: made to fail at {slot.name}")
                return 1
            (slot / "clean").touch()
        return 0

    def main(self) -> int:
        """
        Writes the call down, and does what it asks for.

        :return: The exit code.
        """
        command = self._arguments[0]
        with (self.WORLD / ("questions" if command == "slot-image-id" else "actions")).open("a") as calls:
            calls.write(self._call + "\n")
        return {"build": self.build, "run": self.run, "slot-image": self.slot_image, "slot-image-id": self.print_id}[
            command
        ]()

    def print_id(self) -> int:
        """
        Prints the ID of the image that the config asks for.

        :return: The exit code.
        """
        print(self._image_id)
        return 0

    def run(self) -> NoReturn:
        """Runs until it is stopped."""
        signal.signal(signal.SIGTERM, self._drain)
        (self.WORLD / "serving").touch()
        while True:
            time.sleep(3600)

    def slot_image(self) -> int:
        """
        Makes the image, under another name first, which it removes when it is ended.

        :return: The exit code.
        """
        output = Path(self._option("--output"))
        partial = output.with_name(f"{output.name}.{uuid.uuid4().hex[:8]}.partial")
        try:
            partial.write_text(f"image {self._image_id}\n" * 1000)
            if not self._goes_on():
                print(f"stand-in: {self._call}: made to fail")
                return 1
            partial.rename(output)
        finally:
            partial.unlink(missing_ok=True)
        return 0

    @property
    def _image_id(self) -> str:
        """
        :return: The image's ID.
        """
        cloud_init = Path(self._config["cloud_init"]).read_text(encoding="utf-8")
        inputs = [cloud_init, *(self._config.get(key) for key in self.IN_THE_ID)]
        return hashlib.sha256(json.dumps(inputs).encode()).hexdigest()

    def _drain(self, *_: object) -> NoReturn:
        """
        Ends as a SIGTERM's handler, once the test lets it.

        :raises SystemExit: always, with 0.
        """
        while (self.WORLD / "draining").exists():
            time.sleep(0.2)
        sys.exit(0)

    def _goes_on(self) -> bool:
        """
        Hangs, if a test has made this call hang.

        :return: Whether it goes on: False if a test has made it fail.
        """
        if self._is_in("hang"):
            print(f"stand-in: {self._call}: made to hang", flush=True)
            (self.WORLD / "hanging").touch()
            time.sleep(100_000)
        return not self._is_in("fail")

    def _is_in(self, name: str) -> bool:
        """
        :param name: ``fail`` or ``hang``.
        :return: Whether that file has an expression that matches this call.
        """
        rules = (self.WORLD / name).read_text(encoding="utf-8").split("\n")
        return any(re.search(rule, self._call) for rule in rules if rule)

    def _option(self, name: str) -> str:
        """
        :param name: An option.
        :return: Its value.
        """
        return self._arguments[self._arguments.index(name) + 1]


if __name__ == "__main__":
    sys.exit(StandIn(sys.argv[1:]).main())
