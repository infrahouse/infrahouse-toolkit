"""
A stand-in for runnerd: its commands ``slot-image-id`` and ``slot-image``, for the host's Python, which can be old.

Its config is JSON and says what it does:

- ``id``: what ``slot-image-id`` prints, as it is. ``id_exit``: its exit code.
- ``image``: the text that is repeated 1000 times as the image. ``exit``: ``slot-image``'s exit code; it writes an image
  only if that is 0.
- ``gate``: a file. ``slot-image``, or with ``gate_id`` ``slot-image-id``, goes on only once it is there.
- ``stubborn``: whether it, and what it starts, ignore SIGINT.
- ``record``: a file that gets one line of JSON for each run: the arguments, the environment, the interpreter, the PIDs.

As runnerd does, ``slot-image`` writes to ``<output>.<8 hex digits>.partial``, gives it the output's name at the end,
and removes it when Ctrl-C ends it.
"""

import json
import os
import signal
import subprocess
import sys
import time
import uuid


def main() -> None:
    """Run the command that the arguments name."""
    command = sys.argv[1]
    arguments = dict(zip(sys.argv[2::2], sys.argv[3::2]))
    with open(arguments["--config"], encoding="utf-8") as config_file:
        config = json.load(config_file)
    if config.get("stubborn"):
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    # What runnerd starts: a program of its own, which outlives runnerd unless it is ended.
    child = subprocess.Popen(["/bin/sleep", "300"])
    mask = os.umask(0)
    os.umask(mask)
    record = {
        "argv": sys.argv,
        "environment": dict(os.environ),
        "executable": sys.executable,
        "prefix": sys.prefix,
        "path": sys.path,
        "pids": [os.getpid(), child.pid],
        "stdin": sys.stdin.read(),
        "umask": mask,
    }
    with open(config["record"], "a", encoding="utf-8") as record_file:
        record_file.write(json.dumps(record) + "\n")
    try:
        if command == "slot-image-id":
            if config.get("gate_id"):
                wait_for(config["gate"])
            sys.stdout.write(config["id"])
            sys.exit(config.get("id_exit", 0))
        build(config, arguments["--output"])
    finally:
        child.kill()
        child.wait()


def build(config: dict, output: str) -> None:
    """
    Do what ``slot-image`` does.

    :param config: The config.
    :type config: dict
    :param output: The image's file.
    :type output: str
    """
    partial = "%s.%s.partial" % (output, uuid.uuid4().hex[:8])
    try:
        with open(partial, "w", encoding="utf-8") as image:
            image.write(config.get("image", "") * 1000)
        print("runnerd: building", flush=True)
        print("runnerd: a line of its log", file=sys.stderr, flush=True)
        if config.get("gate"):
            wait_for(config["gate"])
        if config.get("exit", 0) == 0 and not config.get("no_output"):
            os.replace(partial, output)
        sys.exit(config.get("exit", 0))
    finally:
        if os.path.exists(partial):
            os.remove(partial)


def wait_for(path: str) -> None:
    """
    Wait until a file is there.

    :param path: The file.
    :type path: str
    """
    while not os.path.exists(path):
        time.sleep(0.01)


if __name__ == "__main__":
    main()
