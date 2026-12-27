"""
What happens to the hosts of the tests, and what it is expected to be.
"""

from concurrent.futures import Future, ThreadPoolExecutor
from typing import Callable, Dict, List, NamedTuple

from tests.runnerd_host.docker import Docker
from tests.runnerd_host.host import (
    COMMIT,
    LATER_COMMIT,
    OLDER_SETTINGS,
    SETTINGS,
    TERMINATING,
    Host,
    Run,
)

# A slot goes, and comes back. runnerd begins to stop, and takes until the test lets it end.
TAKE_A_SLOT = "mv /world/vms/runnerd-3 /world/away"
BRING_IT_BACK = "[ ! -e /world/away ] || mv /world/away /world/vms/runnerd-3"
BEGIN_A_STOP = "touch /world/draining; systemctl stop --no-block runnerd.service; sleep 1"

# What a new host does, in its order. The packages are apt's, and the clone can't come before git is one of them.
SLOT_IMAGE = "/var/snap/multipass/common/slot-cache/slot.qcow2"
SNAPD = "snap wait system seed.loaded"
INSTALL = "snap install multipass"
HOLD = "snap refresh --hold multipass"
CLONE = "git clone --quiet https://github.com/infrahouse/runnerd.git /root/runnerd.unfinished"
CHECKOUT = f"git -C /root/runnerd.unfinished checkout --quiet --detach {COMMIT}"
RULES = ["nft -f /etc/runnerd/slots.nft", "nft -f /etc/runnerd/slots-bridge-name.nft"]
NAMES = "runnerd-check-names"
GET_IMAGE = f"runnerd.py slot-image --config /etc/runnerd/image.json --output {SLOT_IMAGE}"
BUILD = "runnerd.py build --force --config /etc/runnerd/runnerd.json"
RUN = "runnerd.py run --config /etc/runnerd/runnerd.json"
NEW_HOST = [SNAPD, INSTALL, HOLD, CLONE, CHECKOUT, *RULES, NAMES, GET_IMAGE, BUILD, RUN]


class Systemctl:
    """
    Another systemctl in the place of the real one, which does something else for some words.
    """

    MEND = "mv /usr/bin/systemctl.real /usr/bin/systemctl"

    # --- Public methods ---

    @staticmethod
    def that(words: str, script: str) -> str:
        """
        :param words: The words that it begins with.
        :param script: What it does then, a script without single quotes. The real one is ``systemctl.real``.
        :return: The script that puts it there.
        """
        return (
            "mv /usr/bin/systemctl /usr/bin/systemctl.real; "
            "printf '%s\\n' '#!/bin/bash' "
            f'\'case "$*" in "{words}"*) {script};; esac\' '
            "'exec /usr/bin/systemctl.real \"$@\"' > /usr/bin/systemctl; chmod 755 /usr/bin/systemctl"
        )


class Failure(NamedTuple):
    """
    A step that fails once.

    :param step: The step's name in the log.
    :param how: Breaks it: a script.
    :param mend: Mends it.
    :param said: What the run's last line has to say.
    """

    step: str
    how: str
    mend: str
    said: str

    # --- Public methods ---

    @classmethod
    def of_stand_in(cls, step: str, calls: str, call: str) -> "Failure":
        """
        :param step: The step's name in the log.
        :param calls: The expression for the call that a stand-in fails.
        :param call: The call.
        :return: The failure of the step whose command is that call.
        """
        return cls(step, f"echo '{calls}' > /world/fail", "> /world/fail", f"{call}: made to fail")

    @classmethod
    def of_systemctl(cls, step: str, words: str, before: str = "true") -> "Failure":
        """
        :param step: The step's name in the log.
        :param words: The words of systemctl that fail.
        :param before: A script that has the step need them.
        :return: The failure of the step that needs them.
        """
        fails = Systemctl.that(words, f'echo "no {words}" >&2; exit 1')
        return cls(step, f"{before}; {fails}", Systemctl.MEND, f"no {words}")


# Steps to break, in the order they come in. `made to fail` is a stand-in's, printed by the call that failed.
FAILURES: Dict[str, Failure] = {
    "systemd doesn't say": Failure.of_systemctl("look at the host", "show"),
    "no records": Failure(
        "make the directory of the host's records",
        "touch /var/lib/runnerd-host",
        "rm /var/lib/runnerd-host",
        "/var/lib/runnerd-host",
    ),
    "snapd isn't ready": Failure.of_stand_in("wait for snapd", "^snap wait", SNAPD),
    "no Multipass": Failure.of_stand_in("install the Multipass snap", "^snap install", INSTALL),
    "no hold": Failure.of_stand_in("hold the Multipass snap", "^snap refresh", HOLD),
    "multipassd doesn't answer": Failure.of_stand_in("wait for multipassd", "^multipass list$", "multipass list"),
    "a package that isn't there": Failure(
        "install the packages",
        "mv /world/packages/nftables.deb /world/away",
        "mv /world/away /world/packages/nftables.deb",
        "nftables",
    ),
    "no clone": Failure.of_stand_in("clone runnerd", "^git clone", CLONE),
    "no such commit": Failure.of_stand_in("clone runnerd", "^git .* checkout", CHECKOUT),
    "another commit": Failure(
        "clone runnerd",
        "touch /world/checkout-does-nothing",
        "rm /world/checkout-does-nothing",
        f"/root/runnerd.unfinished is at {LATER_COMMIT} after its checkout",
    ),
    "a clone without a rules' file": Failure(
        "install the units and the slots' firewall rules",
        "mv /world/runnerd/linux/slots.nft /world/away",
        "mv /world/away /root/runnerd/linux/slots.nft",
        "/root/runnerd/linux/slots.nft",
    ),
    "the rules don't load": Failure(
        "load the slots' firewall rules", "echo '^nft ' > /world/fail", "> /world/fail", "runnerd-slot-rules.service"
    ),
    "other names": Failure.of_stand_in("check Multipass's names", "^runnerd-check-names", NAMES),
    # systemd has loaded the rules' unit by now, so another file for it needs a reload.
    "systemd doesn't load the units": Failure.of_systemctl(
        "load the units", "daemon-reload", "echo >> /etc/systemd/system/runnerd-slot-rules.service"
    ),
    "no image.json": Failure(
        "write image.json",
        "mkdir -p /etc/runnerd/image.json",
        "rmdir /etc/runnerd/image.json",
        "/etc/runnerd/image.json",
    ),
    "no directory for the image": Failure(
        "make the slot image's directory",
        "touch /var/snap/multipass/common/slot-cache",
        "rm /var/snap/multipass/common/slot-cache",
        "/var/snap/multipass/common/slot-cache",
    ),
    "no image": Failure(
        "get the slot image", r"echo '^runnerd\.py slot-image ' > /world/fail", "> /world/fail", "runnerd's slot-image"
    ),
    "no runnerd.json": Failure(
        "write runnerd.json",
        "mkdir /etc/runnerd/runnerd.json",
        "rmdir /etc/runnerd/runnerd.json",
        "/etc/runnerd/runnerd.json",
    ),
    "a slot that isn't built": Failure(
        "make the slots", r"echo '^runnerd\.py build' > /world/fail", "> /world/fail", f"{BUILD}: made to fail at"
    ),
    "systemd doesn't start runnerd": Failure.of_systemctl("start runnerd", "start --job-mode=fail"),
}


class SetUp(NamedTuple):
    """
    A host, with the runs that it had, by name and in order, and what else its scenario wrote down.

    :param host: The host.
    :param runs: Its runs.
    :param notes: What the scenario saw between them.
    """

    host: Host
    runs: Dict[str, Run]
    notes: Dict[str, object]


# Of each scenario, by its name, the host as it is at the scenario's end.
Hosts = Dict[str, "Future[SetUp]"]


class Scenarios:
    """
    What happens to the hosts.

    :param docker: The Docker client.
    """

    #: What systemd has of a unit that tells whether it has ever started.
    TRACES = "ActiveState,ActiveEnterTimestampMonotonic,UnitFileState"

    def __init__(self, docker: Docker) -> None:
        self._docker = docker

    # --- Public properties ---

    @property
    def all(self) -> List[Callable[[], SetUp]]:
        """
        :return: Every scenario.
        """
        return [
            self.cut_off,
            self.failing,
            self.forgotten,
            self.incomplete,
            self.interrupted,
            self.mismatched,
            self.new,
            self.other_slots,
            self.other_slots_shipped,
            self.overtaken,
            self.seen,
            self.shipped,
            self.shipped_beside_an_empty_image,
            self.signalled,
            self.silent,
            self.slow,
            self.stopped,
            self.unanswered,
        ]

    # --- Public methods ---

    def cut_off(self) -> SetUp:
        """
        A new host with a dpkg that takes a few seconds for the end of its work, when the packages count as installed.
        In that time

        - "SIGTERM": the run gets it;
        - "out of time": the packages' step has no time left;
        - "SIGTERM while it finishes dpkg": the run gets it while it does that. Somebody else's dpkg was cut off before
          the run, when it had installed the last of the packages.

        Then somebody else's dpkg is cut off once more, on a host that lacks a package, and the command runs again.

        :return: The host. What ``apt-get check`` exits with, before each run and after it, is in the notes. It is 100
            if a dpkg was cut off, as every install's is then.
        """
        host = Host(self._docker, SETTINGS)
        asks = "apt-get check > /dev/null 2>&1; echo $?"
        cuts = f"(apt-get install -y nftables > /dev/null 2>&1 &); {host.HANGING}; pkill -KILL 'dpkg|apt-get'; sleep 1"
        limit, short = 'Step("install the packages", 600', 'Step("install the packages", 2'
        runs, notes = {}, {}

        def _run(name: str, before: str, signal: str = "") -> None:
            """
            :param name: The run's name.
            :param before: What happens before it: a script.
            :param signal: What the run gets while dpkg is slow.
            """
            host.sh(f"rm -f /world/hanging; {before}")
            asked = host.sh(asks).strip()
            host.sh("rm -f /world/hanging")
            runs[name] = host.set_up(signal=signal)
            notes[name] = [asked, host.sh(asks).strip()]

        slow, fast = "echo 4 > /world/slow-dpkg", "rm -f /world/slow-dpkg"
        _run("SIGTERM", slow, "TERM")
        host.patch("steps", limit, short)
        _run("out of time", f"{fast}; apt-get remove -y qemu-utils nftables; {slow}")
        host.patch("steps", short, limit)
        remove = f"{fast}; apt-get remove -y nftables; {slow}"
        _run("SIGTERM while it finishes dpkg", f"{remove}; {cuts}", "TERM")
        _run("the last run", f"{remove}; apt-get remove -y qemu-utils; {cuts}; {fast}")
        return SetUp(host, runs, notes)

    def failing(self) -> SetUp:
        """
        A host on which every step fails once, one after the other. Each time, the command runs until the step that is
        broken; then it is mended, and the next one breaks. At the end it runs with nothing broken.

        :return: The host, with a run for each of FAILURES, and the last one.
        """
        host = Host(self._docker, SETTINGS)
        # Otherwise the step would wait five minutes for an answer, and take none from a daemon younger than 20 s.
        host.patch("steps", "wait_for_daemon(300", "wait_for_daemon(15")
        host.patch("multipass", "SETTLED_SECONDS = 20", "SETTLED_SECONDS = 3")
        runs = {}
        notes: Dict[str, object] = {}
        for name, failure in FAILURES.items():
            host.sh(failure.how)
            runs[name] = host.set_up()
            notes[name] = host.sh("ls -R /world/vms || true")
            host.sh(failure.mend)
        runs["mended"] = host.set_up()
        return SetUp(host, runs, notes)

    def forgotten(self) -> SetUp:
        """
        A new host, whose runs end right after runnerd's start. The first one gets SIGTERM before it has enabled the
        unit. runnerd is stopped, and its third slot goes: the command runs, twice. With the slot back, it runs with a
        systemctl that can't enable the unit, and then with one that can.

        :return: The host. What systemd says of the stopped unit is in the notes.
        """
        host = Host(self._docker, SETTINGS)
        start = "start --job-mode=fail"
        hangs = 'systemctl.real "$@"; echo asked for the start; touch /world/hanging; exec sleep 100000'
        host.sh(Systemctl.that(start, hangs))
        runs = {"SIGTERM": host.set_up(signal="TERM")}
        host.sh(Systemctl.MEND)

        host.sh(f"systemctl stop runnerd.service; {TAKE_A_SLOT}")
        notes: Dict[str, object] = {"systemd": host.sh(f"systemctl show --property={self.TRACES} runnerd.service")}
        for name in ("a slot short", "still a slot short"):
            runs[name] = host.set_up()

        host.sh(BRING_IT_BACK)
        broken = Failure.of_systemctl("start runnerd", "enable runnerd.service")
        host.sh(broken.how)
        runs["not enabled"] = host.set_up()
        host.sh(broken.mend)
        runs["enabled"] = host.set_up()
        return SetUp(host, runs, notes)

    def incomplete(self) -> SetUp:
        """
        A host that has to make its slots, whose settings have none of the slot image's keys. Then with every key but
        the bucket, with a bucket that is null, and with an empty one. Then with three settings that the toolkit's own
        commands would take, and runnerd wouldn't.

        :return: The host. Its files before the runs and after them are in the notes.
        """
        host = Host(self._docker, OLDER_SETTINGS)
        without = {key: value for key, value in SETTINGS.items() if key != "slot_image_bucket"}
        repository = {
            "name": "example",
            "url": "https://apt.example.com",
            "suite": "noble",
            "components": ["main"],
            "key_url": "https://apt.example.com/key.asc",
            "key_fingerprint": "0123456789ABCDEF0123456789ABCDEF01234567",
        }
        runs, notes = {}, {}
        for name, settings in {
            "no slot image": OLDER_SETTINGS,
            "no bucket": without,
            "a null bucket": {**without, "slot_image_bucket": None},
            "an empty bucket": {**without, "slot_image_bucket": ""},
            "a key too many": {**SETTINGS, "apt_repositories": [{**repository, "arch": "amd64"}]},
            "half a fingerprint": {**SETTINGS, "apt_repositories": [{**repository, "key_fingerprint": "01234567"}]},
            "a long name": {**SETTINGS, "runner_prefix": "x" * 54},
        }.items():
            host.set(settings)
            before = host.files
            runs[name] = host.set_up()
            notes[name] = [before, host.files]
        return SetUp(host, runs, notes)

    def interrupted(self) -> SetUp:
        """
        A host with the slots of its image, whose third one goes. The command runs while runnerd waits for systemd to
        start it again after a crash, while it stops, and once it has stopped. Then with the slot back. At last the slot
        goes again, and the Auto Scaling group ends the host: it runs while runnerd drains, and after that.

        :return: The host. systemd's jobs and runnerd's state after the runs are in the notes.
        """
        host = Host(self._docker, SETTINGS)
        host.ship_slots()
        runs = {"first": host.set_up()}
        notes: Dict[str, object] = {}

        host.sh(TAKE_A_SLOT)
        # systemd starts it again after 30 s.
        host.sh("systemctl kill --signal=KILL runnerd.service; sleep 1")
        runs["crashed"] = host.set_up()
        host.sh("systemctl start runnerd.service")
        host.sh(BEGIN_A_STOP)
        runs["stopping"] = host.set_up()
        notes["stopping"] = host.end_the_stop()
        runs["stopped"] = host.set_up()
        host.sh(BRING_IT_BACK)
        runs["whole again"] = host.set_up()

        host.sh(f"{TAKE_A_SLOT}; mkdir -p $(dirname {TERMINATING}); touch {TERMINATING}")
        host.sh(BEGIN_A_STOP)
        runs["draining"] = host.set_up()
        notes["draining"] = host.end_the_stop()
        runs["drained"] = host.set_up()
        return SetUp(host, runs, notes)

    def mismatched(self) -> SetUp:
        """
        A host whose image shipped three slots. The settings ask for four, twice. Then for three, first a snapshot
        short.

        :return: The host. In the notes, its files before each run and after it.
        """
        host = Host(self._docker, SETTINGS)
        host.ship_slots()
        runs, notes = {}, {}
        snapshot = "/world/vms/runnerd-2/clean"
        for name, slots, change in (
            ("four", 4, "true"),
            ("four again", 4, "true"),
            ("a snapshot short", 3, f"rm {snapshot}"),
            ("whole", 3, f"touch {snapshot}"),
        ):
            host.set({**SETTINGS, "slots": slots})
            host.sh(change)
            before = host.files
            runs[name] = host.set_up()
            notes[name] = [before, host.files]
        return SetUp(host, runs, notes)

    def new(self) -> SetUp:
        """
        A new host: the command runs twice, then with another commit of runnerd in its settings.

        :return: The host. In the notes, its files and its services' starts after each run.
        """
        host = Host(self._docker, SETTINGS)
        runs, notes = {}, {}
        for name, settings in {
            "new": SETTINGS,
            "again": SETTINGS,
            "a new commit": {**SETTINGS, "runnerd_commit": LATER_COMMIT},
        }.items():
            if name != "new":
                host.set(settings)
                notes[f"before {name}"] = [host.files, host.starts]
            runs[name] = host.set_up()
            notes[f"after {name}"] = [host.files, host.starts]
        return SetUp(host, runs, notes)

    def other_slots(self) -> SetUp:
        """
        A host that has made three slots and has run runnerd with them: see :meth:`_with_other_slots`.

        :return: The host.
        """
        return self._with_other_slots(Host(self._docker, SETTINGS))

    def other_slots_shipped(self) -> SetUp:
        """
        A host whose image shipped three slots, and that has run runnerd with them: see :meth:`_with_other_slots`.

        :return: The host.
        """
        host = Host(self._docker, OLDER_SETTINGS)
        host.ship_slots()
        return self._with_other_slots(host)

    def overtaken(self) -> SetUp:
        """
        A host with the slots of its image, on which somebody else starts runnerd and stops it while the command is at
        work, and a slot goes:

        - "before the last look": right after the first look, which has seen every slot of a runnerd that is down;
        - "after the last look": right after the one in runnerd's start;
        - "only the marker": nobody starts it. The host's drain makes its marker right after the last look, and hasn't
          stopped runnerd yet;
        - "terminating": as "after the last look", by the Auto Scaling group, which ends the host.

        :return: The host. systemd's jobs and runnerd's state after the runs are in the notes.
        """
        host = Host(self._docker, SETTINGS)
        host.ship_slots()
        runs = {"first": host.set_up()}
        notes: Dict[str, object] = {}
        host.sh("systemctl stop runnerd.service")
        start = "systemctl start runnerd.service"
        mark = f"mkdir -p $(dirname {TERMINATING}); touch {TERMINATING}"
        for name, look, script in (
            ("before the last look", 1, f"{start}; {BEGIN_A_STOP}; {TAKE_A_SLOT}"),
            ("after the last look", 2, f"{start}; {BEGIN_A_STOP}; {TAKE_A_SLOT}"),
            ("only the marker", 2, mark),
            ("terminating", 2, f"{start}; {mark}; {BEGIN_A_STOP}"),
        ):
            host.write(f"/world/after-look-{look}", script)
            runs[name] = host.set_up()
            if name == "only the marker":
                host.sh(f"rm {TERMINATING}")
                continue
            notes[name] = host.end_the_stop()
            if name == "after the last look":
                runs["the next run"] = host.set_up()
            host.sh(BRING_IT_BACK)
        return SetUp(host, runs, notes)

    def run(self) -> Hosts:
        """
        Run every scenario, all at the same time: most of what a host does is wait.

        :return: The hosts, once every scenario has ended.
        """
        with ThreadPoolExecutor(len(self.all)) as pool:
            return {scenario.__name__: pool.submit(scenario) for scenario in self.all}

    def seen(self) -> SetUp:
        """
        A new host that makes its slots, and doesn't start runnerd. Its third slot goes, and the same command runs
        again. Then somebody starts runnerd by hand, and the command runs twice while it is up. runnerd is stopped, and
        the slot goes again: the command runs, and once more with the slot back.

        :return: The host. In the notes: what the host has written down of runnerd's start by then, and what systemd
            says of the stopped unit.
        """
        host = Host(self._docker, SETTINGS)
        record = "cat /var/lib/runnerd-host.start 2> /dev/null || true"
        runs = {"no start": host.set_up("--no-start")}
        host.sh("rm -r /world/vms/runnerd-3")
        runs["a slot short, never started"] = host.set_up("--no-start")
        notes: Dict[str, object] = {"record before": host.sh(record)}

        host.sh("systemctl start runnerd.service")
        starts = host.starts
        for name in ("up", "still up"):
            runs[name] = host.set_up()
        notes["was left alone"] = host.starts == starts
        notes["record after"] = host.sh(record)

        host.sh(f"systemctl stop runnerd.service; {TAKE_A_SLOT}")
        notes["systemd"] = host.sh(f"systemctl show --property={self.TRACES} runnerd.service")
        runs["a slot short"] = host.set_up()
        host.sh(BRING_IT_BACK)
        runs["whole again"] = host.set_up()
        return SetUp(host, runs, notes)

    def shipped(self) -> SetUp:
        """
        A host whose image shipped the slots, and whose settings have no slot image: two runs. Then with every key.

        :return: The host.
        """
        host = Host(self._docker, OLDER_SETTINGS)
        host.ship_slots()
        listed = "find /root/runnerd /world/vms /usr/local/sbin /etc/systemd/system /var/snap -type f | sort"
        notes: Dict[str, object] = {"files before": host.sh(listed)}
        runs = {"first": host.set_up()}
        notes["files after"] = host.sh(listed)
        notes["config"] = host.json("/etc/runnerd/runnerd.json")
        notes["starts"] = host.starts
        runs["again"] = host.set_up()
        host.set(SETTINGS)
        runs["every key"] = host.set_up()
        notes["starts at the end"] = host.starts
        return SetUp(host, runs, notes)

    def shipped_beside_an_empty_image(self) -> SetUp:
        """
        A host whose image shipped the slots, and an empty file with the slot image's name.

        :return: The host. runnerd's config and the file's size are in the notes.
        """
        host = Host(self._docker, OLDER_SETTINGS)
        host.ship_slots()
        host.write(SLOT_IMAGE, "")
        runs = {"first": host.set_up()}
        size = int(host.sh(f"stat --format %s {SLOT_IMAGE}"))
        return SetUp(host, runs, {"config": host.json("/etc/runnerd/runnerd.json"), "image": size})

    def signalled(self) -> SetUp:
        """
        A new host. The first run gets SIGTERM while runnerd builds the slot image. During the second one, which is then
        killed while it makes the slots, somebody runs the command too; and again once it has been killed, while its
        command goes on. Then that one is ended, and the command runs again.

        :return: The host. What is left after the first run is in the notes.
        """
        host = Host(self._docker, SETTINGS)
        host.hang(r"^runnerd\.py slot-image ")
        runs = {"SIGTERM": host.set_up(signal="TERM")}
        notes: Dict[str, object] = {
            "processes": host.ask("pgrep -af '[r]unnerd|[s]leep 100000'").stdout,
            "image files": host.sh(f"ls $(dirname {SLOT_IMAGE})"),
            "bucket": host.bucket,
        }
        host.hang(r"^runnerd\.py build")
        host.sh(f"nohup {host.COMMAND} runnerd-host > /world/killed.log 2>&1 & echo $! > /world/killed")
        host.sh(host.HANGING)
        runs["during another run"] = host.set_up()
        host.sh("kill -KILL $(cat /world/killed); sleep 0.5")
        runs["during a killed run's command"] = host.set_up()
        host.hang()
        host.sh("pkill -KILL -f '[r]unnerd.py build'; sleep 0.5")
        runs["after that"] = host.set_up()
        return SetUp(host, runs, notes)

    def silent(self) -> SetUp:
        """
        A host with the slots of its image, on which Multipass doesn't answer. Then it leaves something out of its list:
        half of the last row, the last two columns, and all but two titles. Then it prints all of it.

        :return: The host.
        """
        host = Host(self._docker, SETTINGS)
        host.ship_slots()
        host.shorten_the_wait_for_an_answer()
        host.fail("^multipass list")
        runs = {"no answer": host.set_up()}
        host.fail()
        for name, cut in {
            "half an answer": "sed '$ s/,,.*//'",
            "two columns": "cut -d, -f1,2",
            "two titles": "head -n 1 | cut -d, -f1,2",
        }.items():
            host.write("/world/cut-the-list", cut)
            runs[name] = host.set_up()
        host.sh("rm /world/cut-the-list")
        runs["an answer"] = host.set_up()
        return SetUp(host, runs, {})

    def slow(self) -> SetUp:
        """
        A new host, on which the clone never ends. Then it does.

        :return: The host. What was still running after the first run is in the notes.
        """
        host = Host(self._docker, SETTINGS)
        host.patch("steps", 'Step("clone runnerd", 360', 'Step("clone runnerd", 3')
        host.hang("^git clone")
        runs = {"slow": host.set_up()}
        notes: Dict[str, object] = {"processes": host.ask("pgrep -af '[g]it|[s]leep 100000'").stdout}
        host.hang()
        runs["in time"] = host.set_up()
        return SetUp(host, runs, notes)

    def stopped(self) -> SetUp:
        """
        A host that makes its slots, but doesn't start runnerd yet. Then it does, and its third slot goes. The command
        runs while runnerd is up, and once it has been stopped. Then with a slot that lacks its snapshot, with a
        Multipass that doesn't answer, and with every slot.

        :return: The host.
        """
        host = Host(self._docker, SETTINGS)
        host.shorten_the_wait_for_an_answer()
        runs = {"no start": host.set_up("--no-start"), "started": host.set_up()}
        host.sh(TAKE_A_SLOT)
        runs["up"] = host.set_up()
        host.sh("systemctl stop runnerd.service")
        runs["a slot short"] = host.set_up()
        host.sh(f"{BRING_IT_BACK}; mv /world/vms/runnerd-2/clean /world/away")
        runs["a snapshot short"] = host.set_up()
        host.sh("mv /world/away /world/vms/runnerd-2/clean")
        host.fail("^multipass list --snapshots")
        runs["no answer"] = host.set_up()
        host.fail()
        runs["whole again"] = host.set_up()
        return SetUp(host, runs, {})

    def unanswered(self) -> SetUp:
        """
        A new host whose Multipass answers until the host has its image, and then can't list the slots: two runs. Then
        it can, and the slot image has become an empty file.

        :return: The host. The slot image's size at the end is in the notes.
        """
        host = Host(self._docker, SETTINGS)
        host.shorten_the_wait_for_an_answer()
        host.fail("^multipass list --snapshots")
        runs = {"no answer": host.set_up(), "still none": host.set_up()}
        host.fail()
        host.sh(f": > {SLOT_IMAGE}")
        runs["an answer"] = host.set_up()
        return SetUp(host, runs, {"image": int(host.sh(f"stat --format %s {SLOT_IMAGE}"))})

    # --- Private methods ---

    @staticmethod
    def _with_other_slots(host: Host) -> SetUp:
        """
        runnerd starts with three slots, and is stopped. The settings then ask for two, and for four under another name,
        while the third slot is gone; and for four while it is there. Then it goes between the run's two looks. At last
        it is back for good.

        :param host: A host that isn't set up yet, or that has its image's slots.
        :return: It. In the notes: runnerd's config after its start, and at the end.
        """
        settings = host.json("/etc/runnerd/host.json")
        config = "/etc/runnerd/runnerd.json"
        runs = {"first": host.set_up()}
        notes: Dict[str, object] = {"config": host.json(config)}

        host.sh(f"systemctl stop runnerd.service; {TAKE_A_SLOT}")
        host.set({**settings, "slots": 2})
        runs["two, a slot short"] = host.set_up()
        host.set({**settings, "slots": 4, "slot_host": "other"})
        runs["four others, a slot short"] = host.set_up()
        host.sh(BRING_IT_BACK)
        host.set({**settings, "slots": 2})
        host.write("/world/after-look-1", TAKE_A_SLOT)
        runs["two, a slot short at the last look"] = host.set_up()
        host.sh(BRING_IT_BACK)
        host.set({**settings, "slots": 4})
        runs["four"] = host.set_up()
        notes["config at the end"] = host.json(config)
        return SetUp(host, runs, notes)
