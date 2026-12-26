"""
A runnerd host for the tests, and the runs of ``ih-github runnerd-host`` on it.
"""

import json
import re
import subprocess
import time
from typing import Dict, List, Mapping, NamedTuple

from tests.runnerd_host.docker import Docker

COMMIT = "57a05bfbfdfde142319d59779e9e8a861e66c764"
OLDER_COMMIT = "0123456789abcdef0123456789abcdef01234567"
LATER_COMMIT = "f" * 40
MULTIPASSD = "snap.multipass.multipassd.service"
UNITS = ["runnerd.service", "runnerd-slot-rules.service", MULTIPASSD]
# What says that the host's Auto Scaling group is ending it.
TERMINATING = "/var/lib/runnerd-drain/terminating"
SITE_PACKAGES = "/opt/infrahouse-toolkit/embedded/lib/python3*/site-packages"
PACKAGE = f"{SITE_PACKAGES}/infrahouse_toolkit/github_runner/runnerd_host"

# What every host needs, and what one needs besides that makes its slots.
OLDER_SETTINGS = {
    "github_org_name": "example",
    "github_app_id": 123456,
    "github_app_kms_key_arn": "arn:aws:kms:us-west-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab",
    "labels": ["self-hosted", "Linux", "X64"],
    "slots": 3,
    "slot_vcpus": 2,
    "slot_memory_gb": 4,
    "aws_region": "us-west-1",
    "slot_host": "runnerd",
    "runner_prefix": "i-0123456789abcdef0",
    "runnerd_commit": COMMIT,
    "terminating_marker": TERMINATING,
}
SLOT_IMAGE_SETTINGS = {
    "slot_disk_gb": 30,
    "slot_image_bucket": "example-pool-runnerd",
    "packages": ["zsh", "golang"],
    "apt_repositories": [],
    "prepull_images": ["postgres:18"],
}
SETTINGS = {**OLDER_SETTINGS, **SLOT_IMAGE_SETTINGS}


class Run(NamedTuple):
    """
    One run of the command.

    :param code: Its exit code.
    :param stdout: What it printed to stdout.
    :param stderr: And to stderr.
    :param actions: What was done to the host in this run, by the stand-ins.
    :param runnerd: runnerd's unit after the run: ``ActiveState``, and ``UnitFileState`` if the unit is there.
    :param seconds: How long it took.
    """

    code: int
    stdout: str
    stderr: str
    actions: List[str]
    runnerd: List[str]
    seconds: float

    @property
    def errors(self) -> List[str]:
        """
        :return: The messages on stderr.
        """
        return self._messages(self.stderr)

    @property
    def messages(self) -> List[str]:
        """
        :return: The messages on stdout.
        """
        return self._messages(self.stdout)

    @property
    def output(self) -> str:
        """
        :return: All that it printed, for a failed assertion.
        """
        return f"{self.stdout}{self.stderr}"

    @property
    def steps(self) -> List[str]:
        """
        :return: The names of the steps that began, in order.
        """
        return [message.removesuffix(": begins") for message in self.messages if message.endswith(": begins")]

    @staticmethod
    def _messages(output: str) -> List[str]:
        """
        :param output: What the command printed to one of its streams.
        :return: Its messages. A line that isn't a log record is kept whole.
        """
        return [re.sub(r"^\S+ \S+: [A-Z]+: \S+\(\):\d+: ", "", line) for line in output.splitlines()]


class Host:
    """
    A container that the command can set up.

    :param docker: The Docker client.
    :param settings: The host's settings.
    """

    BOOT_SECONDS = 60
    #: The command, with the environment that Puppet gives it.
    COMMAND = "env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin /usr/local/bin/ih-github"
    #: Waits until a stand-in hangs, for a minute at most.
    HANGING = "for n in {1..600}; do [ -e /world/hanging ] && break; sleep 0.1; done"

    def __init__(self, docker: Docker, settings: Mapping[str, object]) -> None:
        self._docker = docker
        self.container = docker.start()
        self._wait_until_booted()
        self.write("/world/commits", f"{OLDER_COMMIT}\n{COMMIT}\n{LATER_COMMIT}\n")
        self.set(settings)

    # --- Public properties ---

    @property
    def actions(self) -> List[str]:
        """
        :return: What was done to the host so far.
        """
        return self.sh("cat /world/actions").splitlines()

    @property
    def bucket(self) -> List[str]:
        """
        :return: The keys of the pool's bucket.
        """
        time.sleep(0.5)
        return self.sh("cat /world/bucket").splitlines()

    @property
    def files(self) -> str:
        """
        :return: Every file of the host that the command, or what it runs, could change, with its inode, its mode and
            when it was changed.
        """
        places = "/etc /root /usr/local /var/snap /world/vms $(compgen -G '/var/lib/runnerd*')"
        return self.sh(f"find {places} -printf '%p %i %m %u %C@\\n' | sort")

    @property
    def slots(self) -> List[str]:
        """
        :return: The VMs that have their snapshot.
        """
        return self.sh("cd /world/vms && ls -d */clean").replace("/clean", "").split()

    @property
    def starts(self) -> str:
        """
        :return: When each of the three services that must never restart became active, and as which process.
        """
        names = " ".join(UNITS)
        return self.sh(f"systemctl show --property=Id,ActiveEnterTimestampMonotonic,MainPID,InvocationID {names}")

    # --- Public methods ---

    def ask(self, script: str) -> "subprocess.CompletedProcess[str]":
        """
        :param script: A bash script to run on the host.
        :return: Its exit code and its output.
        """
        return self._docker.run("exec", self.container, "bash", "-c", script)

    def end_the_stop(self) -> List[str]:
        """
        Let a stop that BEGIN_A_STOP began come to its end.

        :return: systemd's jobs for runnerd while the stop lasted, then runnerd's state after it. Had a start been
            queued, it would be among the jobs, and runnerd would be up again.
        """
        jobs = self.sh("systemctl list-jobs --no-legend runnerd.service | awk '{print $3}'").split()
        ended = "rm /world/draining; sleep 2; systemctl show --property=ActiveState --value runnerd.service"
        return [*jobs, self.sh(ended).strip()]

    def fail(self, calls: str = "") -> None:
        """
        :param calls: What the stand-ins fail from now on: an extended regular expression, or nothing for no call.
        """
        self.write("/world/fail", calls)

    def hang(self, calls: str = "") -> None:
        """
        :param calls: Which calls of the stand-ins don't end by themselves from now on, as :meth:`fail` takes them.
        """
        self.sh("rm -f /world/hanging")
        self.write("/world/hang", calls)

    def json(self, path: str) -> Dict[str, object]:
        """
        :param path: A JSON file on the host.
        :return: Its content.
        """
        return json.loads(self.sh(f"cat {path}"))

    def patch(self, module: str, old: str, new: str) -> None:
        """
        Change a wait or a limit of the installed command, which would take minutes otherwise.

        :param module: The file, without its suffix, of the package ``runnerd_host``.
        :param old: What it has.
        :param new: What it gets.
        """
        file = f"{PACKAGE}/{module}.py"
        self.sh(f"grep -qF '{old}' {file} && sed -i 's/{old}/{new}/' {file}")

    def set(self, settings: Mapping[str, object]) -> None:
        """
        :param settings: The host's settings from now on.
        """
        self.write("/etc/runnerd/host.json", json.dumps(settings))

    def set_up(self, *options: str, signal: str = "") -> Run:
        """
        Run the command once.

        :param options: Its options.
        :param signal: A signal that it gets once a stand-in hangs.
        :return: The run.
        """
        before = len(self.actions)
        self.write("/world/looks", "0")
        command = f"{self.COMMAND} runnerd-host {' '.join(options)}"
        if signal:
            command = f"{command} & {self.HANGING}; kill -{signal} $!; wait $!"
        began = time.monotonic()
        done = self.ask(command)
        seconds = time.monotonic() - began
        # A scenario may have put another systemctl in the real one's place.
        real = "$(ls /usr/bin/systemctl.real 2> /dev/null || echo /usr/bin/systemctl)"
        unit = f"{real} show --property=ActiveState,UnitFileState --value runnerd.service"
        return Run(done.returncode, done.stdout, done.stderr, self.actions[before:], self.sh(unit).split(), seconds)

    def sh(self, script: str) -> str:
        """
        :param script: A bash script to run on the host, which must succeed.
        :return: Its standard output.
        """
        done = self.ask(script)
        assert done.returncode == 0, f"{script}: {done.stdout}{done.stderr}"
        return done.stdout

    def ship_slots(self) -> None:
        """
        Make a new host one that has booted an image with its slots: Multipass, runnerd at an older commit, the slots'
        rules and both units, runnerd's disabled, and three slots with their snapshots. qemu-utils isn't there.
        """
        self.sh(f"""
            set -e
            snap wait system seed.loaded; snap install multipass > /dev/null; snap refresh --hold multipass > /dev/null
            apt-get update > /dev/null 2>&1
            apt-get install -y -q nftables > /dev/null 2>&1
            git clone --quiet https://github.com/infrahouse/runnerd.git /root/runnerd
            rm /root/runnerd/slot.yaml
            echo {OLDER_COMMIT} | tee /root/runnerd/.git/commits > /root/runnerd/.git/HEAD
            cp /root/runnerd/linux/*.nft /etc/runnerd/
            cp /root/runnerd/linux/runnerd-slot-rules /usr/local/sbin/
            cp /root/runnerd/linux/*.service /etc/systemd/system/
            systemctl daemon-reload
            systemctl enable --now runnerd-slot-rules.service
            for n in 1 2 3; do mkdir /world/vms/runnerd-$n; touch /world/vms/runnerd-$n/clean; done
            sleep 10
            """)

    def shorten_the_wait_for_an_answer(self) -> None:
        """The command gives Multipass two minutes to list the slots. Here two seconds, for a host where it doesn't."""
        self.patch("multipass", "ANSWER_SECONDS = 120", "ANSWER_SECONDS = 2")

    def write(self, path: str, text: str) -> None:
        """
        :param path: A file on the host, whose directory is made if need be.
        :param text: Its new content.
        """
        script = f"mkdir -p $(dirname {path}) && cat > {path}"
        self._docker.run("exec", "--interactive", self.container, "bash", "-c", script, check=True, text=text)

    # --- Private methods ---

    def _wait_until_booted(self) -> None:
        """
        :raises TimeoutError: When systemd hasn't started everything in time.
        """
        deadline = time.monotonic() + self.BOOT_SECONDS
        while (state := self.ask("systemctl is-system-running 2>&1").stdout.strip()) not in ("running", "degraded"):
            if time.monotonic() > deadline:
                logs = self._docker.run("logs", self.container)
                raise TimeoutError(
                    f"the host has not booted in {self.BOOT_SECONDS} s, systemd says: {state}. {logs.stdout[-2000:]}"
                )
            time.sleep(0.2)
