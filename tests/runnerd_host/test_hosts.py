"""
Tests of ``ih-github runnerd-host`` on hosts: containers of Ubuntu 24.04 with systemd, on which the command is installed
as a host has it, from the standalone package in ``dist/``.

systemd, apt, the package and its ``ih-github runner-slot-image`` are real. ``snap``, ``multipass``, ``git``, ``nft``,
runnerd and S3 are the stand-ins of ``world/``. They write down what is done to the host, and a test can make any call
of theirs fail, or never end.

They need Docker, whose containers may be privileged: systemd runs in them. All scenarios run at the same time, before
the first test looks at one: see :mod:`tests.runnerd_host.scenarios`.
"""

import time
from pathlib import Path

import pytest

from tests.runnerd_host.docker import Docker
from tests.runnerd_host.host import (
    COMMIT,
    MULTIPASSD,
    OLDER_COMMIT,
    OLDER_SETTINGS,
    PACKAGE,
    SETTINGS,
    SLOT_IMAGE_SETTINGS,
)
from tests.runnerd_host.scenarios import (
    BUILD,
    CHECKOUT,
    CLONE,
    FAILURES,
    GET_IMAGE,
    HOLD,
    INSTALL,
    NAMES,
    NEW_HOST,
    RULES,
    RUN,
    SLOT_IMAGE,
    SNAPD,
    Hosts,
    SetUp,
)

pytestmark = pytest.mark.runnerd_host

SLOTS = ["runnerd-1", "runnerd-2", "runnerd-3"]
LACKS_A_SLOT = "runnerd isn't started: this host lacks runnerd-3, or its snapshot 'clean'"
IS_STOPPING = "runnerd isn't started: it is stopping"
NOTHING_TO_DO = "There is nothing to do."
TERMINATING = "This host is terminating, and is left alone."
UP = ["active", "enabled"]
#: What systemd has of a unit that has never started, and of one that it has forgotten.
NO_TRACES = ["ActiveEnterTimestampMonotonic=0", "ActiveState=inactive", "UnitFileState=disabled"]


class TestContainers:
    """What the other tests stand on."""

    def test_the_package_is_of_this_tree(self, hosts: Hosts) -> None:
        """Otherwise these tests would say something about another version of the command: run ``make
        package-standalone``."""
        host = hosts["new"].result().host
        ours = Path(__file__).resolve().parents[2] / "infrahouse_toolkit/github_runner/runnerd_host"
        for file in ours.glob("*.py"):
            assert host.sh(f"cat {PACKAGE}/{file.name}") == file.read_text(encoding="utf-8"), file.name

    def test_a_container_ends_by_itself(self, docker: Docker) -> None:
        """If the tests' process is killed, nobody removes its containers. Docker does, once their lifetime is over."""
        container = docker.start(lifetime="3s")
        deadline = time.monotonic() + 60
        while container[:12] in docker.containers:
            assert time.monotonic() < deadline
            time.sleep(0.5)

    def test_sessions_dont_share_containers(self, docker: Docker, hosts: Hosts) -> None:
        """Another session sees none of this one's, and so removes none."""
        assert hosts["new"].result().host.container[:12] in docker.containers
        assert Docker().containers == []


class TestNewHost:
    """A host that boots an ordinary Ubuntu image."""

    @pytest.fixture(name="new")
    def _new(self, hosts: Hosts) -> SetUp:
        """
        :param hosts: Every host.
        :return: The new host.
        """
        return hosts["new"].result()

    def test_it_ends_with_runnerd_serving(self, new: SetUp) -> None:
        """The first run succeeds, and leaves runnerd enabled and running, with every slot."""
        run = new.runs["new"]
        assert (run.code, run.runnerd, run.stderr) == (0, UP, ""), run.output
        assert run.messages[-1] == "runnerd is started."
        assert new.host.slots == SLOTS

    def test_the_steps_come_in_the_readmes_order(self, new: SetUp) -> None:
        """Each command runs once, and runnerd starts last."""
        assert new.runs["new"].actions == NEW_HOST

    def test_each_step_has_a_line_when_it_begins_and_when_it_ends(self, new: SetUp) -> None:
        """With its seconds, all in ASCII, also what a command printed otherwise."""
        run = new.runs["new"]
        assert len(run.steps) == 18
        for step in run.steps:
            begins = run.messages.index(f"{step}: begins")
            assert any(line.startswith(f"{step}: ") and line.endswith(" s)") for line in run.messages[begins + 1 :])
        assert run.output.isascii()
        assert "  | multipass 1.16.1 from Canonical??? installed" in run.messages

    def test_multipassd_had_restarted_by_itself_before_the_first_vm(self, new: SetUp) -> None:
        """The stand-in restarts once after its install, as the real one does, and the host waited that out."""
        assert new.host.sh("cat /world/daemon").splitlines() == [
            "multipassd started",
            "multipassd started",
            "the names' check launches its VM",
        ]

    def test_the_image_is_in_the_bucket(self, new: SetUp) -> None:
        """And the lock is released."""
        (key,) = new.host.bucket
        assert key.startswith("images/") and key.endswith(".qcow2")

    def test_hosts_with_the_same_settings_have_the_same_image(self, hosts: Hosts) -> None:
        """Its ID is in the key."""
        assert hosts["stopped"].result().host.bucket == hosts["new"].result().host.bucket

    def test_the_configs(self, new: SetUp) -> None:
        """The image is made from base.yaml with the pool's contents, and the slots from the image."""
        image, runnerd = new.host.json("/etc/runnerd/image.json"), new.host.json("/etc/runnerd/runnerd.json")
        assert (image["cloud_init"], image["slots"], image["disk"]) == ("/root/runnerd/base.yaml", 1, "30G")
        assert "image" not in image
        contents = ("packages", "apt_repositories", "prepull_images")
        assert {key: image[key] for key in contents} == {key: SETTINGS[key] for key in contents}
        assert runnerd["image"] == f"file://{SLOT_IMAGE}"
        assert (runnerd["cloud_init"], runnerd["slots"], runnerd["disk"]) == ("/root/runnerd/slot.yaml", 3, "30G")
        assert not set(contents) & set(runnerd)

    def test_the_rules_unit_holds_multipassd(self, new: SetUp) -> None:
        """Enabled, the rules' unit is one that multipassd requires: no slot runs without the rules."""
        assert "runnerd-slot-rules.service" in new.host.sh(f"systemctl show --property=Requires {MULTIPASSD}")

    @pytest.mark.parametrize("name", ["again", "a new commit"])
    def test_a_later_run_does_nothing(self, new: SetUp, name: str) -> None:
        """It says so in a line. No file changes, no service restarts, and the host keeps the runnerd it has."""
        run = new.runs[name]
        assert (run.code, run.actions, run.runnerd) == (0, [], UP), run.output
        assert run.messages[-1] == NOTHING_TO_DO
        assert new.notes[f"after {name}"] == new.notes[f"before {name}"]
        assert new.host.sh("cat /root/runnerd/.git/HEAD").strip() == COMMIT


class TestFailures:
    """A host on which every step fails once."""

    @pytest.fixture(name="failing")
    def _failing(self, hosts: Hosts) -> SetUp:
        """
        :param hosts: Every host.
        :return: The host on which every step fails once.
        """
        return hosts["failing"].result()

    @pytest.mark.parametrize("name", FAILURES)
    def test_a_step_that_fails_stops_the_run(self, failing: SetUp, name: str) -> None:
        """The last line says which step and why, no step comes after it, and runnerd isn't started, nor enabled."""
        step, _, _, said = FAILURES[name]
        run = failing.runs[name]
        assert run.code == 1, run.output
        assert len(run.errors) == 1, run.output
        assert run.errors[0].startswith(f"{step}: failed after "), run.output
        assert said in run.errors[0], run.output
        assert run.steps[-1] == step
        assert run.runnerd in (["inactive"], ["inactive", "disabled"])
        assert RUN not in run.actions
        assert "Traceback" not in run.output

    def test_every_step_fails_once(self, failing: SetUp, hosts: Hosts) -> None:
        """No step of a new host is left out."""
        new = hosts["new"].result().runs["new"]
        assert {failure.step for failure in FAILURES.values()} == set(new.steps)
        assert set(failing.runs) == {*FAILURES, "mended"}

    def test_what_is_done_isnt_done_again(self, failing: SetUp) -> None:
        """
        Over all the runs: each step ran until it had worked, and never after. The wait for snapd is the one that has
        nothing to see, and costs nothing.
        """
        actions = [action for action in failing.host.actions if action != SNAPD]
        expected = [
            *[INSTALL] * 2, *[HOLD] * 2, CLONE, CLONE, CHECKOUT, CLONE, CHECKOUT, CLONE, CHECKOUT, RULES[0], *RULES,
            *[NAMES] * 2, *[GET_IMAGE] * 2, *[BUILD] * 2, RUN,
        ]  # fmt: skip
        assert actions == expected

    def test_a_slot_without_its_snapshot_is_made_again(self, failing: SetUp) -> None:
        """The failed build left one, which a build without --force would take for built."""
        vms = failing.notes["a slot that isn't built"]
        assert "/world/vms/runnerd-1:\nclean" in vms and "/world/vms/runnerd-2:\n" in vms
        assert "/world/vms/runnerd-2:\nclean" not in vms
        assert failing.host.slots == SLOTS

    def test_the_last_run_ends_with_runnerd_serving(self, failing: SetUp) -> None:
        """Once nothing is broken any more."""
        run = failing.runs["mended"]
        assert (run.code, run.actions, run.runnerd) == (0, [RUN], UP), run.output


class TestRunsThatEndEarly:
    """New hosts on which a run is stopped, killed, or runs out of time."""

    @pytest.fixture(name="signalled")
    def _signalled(self, hosts: Hosts) -> SetUp:
        """
        :param hosts: Every host.
        :return: The host whose first two runs got a signal.
        """
        return hosts["signalled"].result()

    def test_sigterm_ends_the_step_and_the_run(self, signalled: SetUp) -> None:
        """The image's step was under way. Nothing of it stays: no process, no part of a file, no lock."""
        run = signalled.runs["SIGTERM"]
        assert run.code == 143, run.output
        assert run.errors[-1].startswith("get the slot image: ended by SIGTERM after "), run.output
        assert run.steps[-1] == "get the slot image"
        assert (signalled.notes["processes"], signalled.notes["image files"], signalled.notes["bucket"]) == ("", "", [])
        assert run.runnerd == ["inactive", "disabled"]

    @pytest.mark.parametrize("name", ["during another run", "during a killed run's command"])
    def test_two_runs_dont_meet(self, signalled: SetUp, name: str) -> None:
        """The second one fails at once, and does nothing. What a killed run has left counts as a run."""
        run = signalled.runs[name]
        assert (run.code, run.steps) == (1, []), run.output
        assert run.errors[-1].startswith("Nothing was changed: another run of this command is at work on this host")
        assert RUN not in run.actions and BUILD not in run.actions
        assert run.seconds < 10

    def test_a_run_after_a_killed_one_goes_on(self, signalled: SetUp) -> None:
        """It makes the slots, which the killed one hadn't."""
        run = signalled.runs["after that"]
        assert (run.code, run.actions, run.runnerd) == (0, [SNAPD, BUILD, RUN], UP), run.output
        assert signalled.host.slots == SLOTS

    def test_a_step_that_runs_out_of_time_is_ended(self, hosts: Hosts) -> None:
        """The run says which step it was, and after how long, and shows what the command had printed."""
        slow = hosts["slow"].result()
        run = slow.runs["slow"]
        assert run.code == 1
        assert run.errors[-1].startswith(
            "clone runnerd: failed after 3 s, of 3 at most: /usr/bin/git clone "
        ), run.output
        assert "took too long, and was ended" in run.errors[-1]
        assert f"  | stand-in: {CLONE}: made to hang" in run.messages
        assert slow.notes["processes"] == ""
        run = slow.runs["in time"]
        assert (run.code, run.actions) == (0, [SNAPD, CLONE, *NEW_HOST[4:]]), run.output

    @pytest.fixture(name="cut_off")
    def _cut_off(self, hosts: Hosts) -> SetUp:
        """
        :param hosts: Every host.
        :return: The host whose dpkg is slow, and is cut off by others.
        """
        return hosts["cut_off"].result()

    @pytest.mark.parametrize("name", ["SIGTERM", "SIGTERM while it finishes dpkg"])
    def test_sigterm_doesnt_cut_dpkg_off(self, cut_off: SetUp, name: str) -> None:
        """The run waits until dpkg has ended. An install, by Puppet for example, then works as before."""
        run = cut_off.runs[name]
        assert run.code == 143, run.output
        assert run.errors[-1].startswith("install the packages: ended by SIGTERM after "), run.output
        waits = "apt-get" if name == "SIGTERM" else "dpkg"
        assert f"Waiting up to 60 s for /usr/bin/{waits} to end by itself" in run.messages
        assert cut_off.notes[name] == ["0" if name == "SIGTERM" else "100", "0"]
        assert CLONE not in run.actions

    def test_a_step_without_time_doesnt_cut_dpkg_off(self, cut_off: SetUp) -> None:
        """It fails all the same."""
        run = cut_off.runs["out of time"]
        assert run.code == 1, run.output
        assert run.errors[-1].startswith("install the packages: failed after "), run.output
        assert "s, of 2 at most: /usr/bin/apt-get " in run.errors[-1]
        assert "took too long, and was ended" in run.errors[-1]
        assert cut_off.notes["out of time"] == ["0", "0"]

    def test_a_dpkg_that_was_cut_off_is_finished(self, cut_off: SetUp) -> None:
        """apt-get refuses to work after it. The run gets past that, and goes on to its end."""
        run = cut_off.runs["the last run"]
        assert (run.code, run.actions, run.runnerd) == (0, [SNAPD, CLONE, *NEW_HOST[4:]], UP), run.output
        assert any("dpkg was interrupted" in message for message in run.messages), run.output
        assert cut_off.notes["the last run"] == ["100", "0"]
        installed = "dpkg-query --show --showformat='${db:Status-Status} ' git nftables qemu-utils"
        assert cut_off.host.sh(installed).split() == ["installed"] * 3


class TestShippedSlots:
    """A host whose image has it all, with an older runnerd and without qemu-utils."""

    @pytest.fixture(name="shipped")
    def _shipped(self, hosts: Hosts) -> SetUp:
        """
        :param hosts: Every host.
        :return: The host whose image shipped the slots.
        """
        return hosts["shipped"].result()

    def test_runnerd_starts_and_nothing_else_is_done(self, shipped: SetUp) -> None:
        """With settings that have none of the slot image's keys."""
        run = shipped.runs["first"]
        assert (run.code, run.actions, run.runnerd) == (0, [RUN], UP), run.output

    def test_the_config_is_todays(self, shipped: SetUp) -> None:
        """It names no slot image and no disk."""
        assert shipped.notes["config"] == {
            "org": "example",
            "host": "runnerd",
            "runner_prefix": "i-0123456789abcdef0",
            "multipass": "/snap/bin/multipass",
            "slots": 3,
            "cpus": 2,
            "memory": "4G",
            "cloud_init": "/root/runnerd/base.yaml",
            "labels": ["self-hosted", "Linux", "X64"],
            "token_command": [
                "/usr/local/bin/ih-github", "runner-app-token", "--app-id", "123456",
                "--kms-key-arn", OLDER_SETTINGS["github_app_kms_key_arn"], "--org", "example",
            ],
            "reset": "snapshot",
        }  # fmt: skip

    @pytest.mark.parametrize("name", ["again", "every key"])
    def test_later_runs_change_nothing(self, shipped: SetUp, name: str) -> None:
        """The second one with the same settings, the third one with every key."""
        run = shipped.runs[name]
        assert (run.code, run.actions, run.messages[-1]) == (0, [], NOTHING_TO_DO), run.output
        assert shipped.notes["starts at the end"] == shipped.notes["starts"]

    def test_what_the_image_has_stays(self, shipped: SetUp) -> None:
        """No package, no config of an image, no slot image, and no file of the clone's, more or less."""
        assert shipped.host.ask("dpkg-query --status qemu-utils").returncode != 0
        made = "/etc/runnerd/image.json /var/lib/runnerd-host /var/snap/multipass/common/*"
        assert shipped.host.ask(f"ls -d {made}").stdout == ""
        assert shipped.notes["files after"] == shipped.notes["files before"]
        assert shipped.host.sh("cat /root/runnerd/.git/HEAD").strip() == OLDER_COMMIT

    def test_an_empty_file_is_no_slot_image(self, hosts: Hosts) -> None:
        """With the slot image's name it changes nothing: the settings need none of its keys, and runnerd gets the
        config that it gets without the file."""
        beside = hosts["shipped_beside_an_empty_image"].result()
        run = beside.runs["first"]
        assert (run.code, run.actions, run.runnerd) == (0, [RUN], UP), run.output
        assert beside.notes == {"config": hosts["shipped"].result().notes["config"], "image": 0}


class TestOtherSlots:
    """Hosts that have run runnerd with three slots, and whose settings ask for others since."""

    @pytest.fixture(name="other", params=["other_slots", "other_slots_shipped"])
    def _other(self, request: pytest.FixtureRequest, hosts: Hosts) -> SetUp:
        """
        :param request: Which host.
        :param hosts: Every host.
        :return: The host: one that has made its slots, or one whose image shipped them.
        """
        return hosts[request.param].result()

    @pytest.mark.parametrize("name", ["two, a slot short", "four others, a slot short"])
    def test_a_slot_of_runnerds_has_to_be_there(self, other: SetUp, name: str) -> None:
        """runnerd starts with the config that it has, so all three have to be there, and no others."""
        run = other.runs[name]
        assert (run.code, run.actions, run.runnerd) == (1, [], ["inactive", "enabled"]), run.output
        assert LACKS_A_SLOT in run.errors[-1] and run.steps == ["look at the host"]

    def test_the_last_look_goes_by_that_too(self, other: SetUp) -> None:
        """The slot goes once the first look has seen it."""
        run = other.runs["two, a slot short at the last look"]
        assert (run.code, run.actions, run.runnerd) == (1, [], ["inactive", "enabled"]), run.output
        assert LACKS_A_SLOT in run.errors[-1] and run.steps == ["look at the host", "start runnerd"]

    def test_with_its_slots_runnerd_starts(self, other: SetUp) -> None:
        """Nobody misses a fourth one, and the config stays."""
        run = other.runs["four"]
        assert (run.code, run.actions, run.runnerd) == (0, [RUN], UP), run.output
        assert other.notes["config at the end"] == other.notes["config"]


class TestStoppedHost:
    """A host that has made its slots, and then lacks one while runnerd is up or stopped."""

    @pytest.fixture(name="stopped")
    def _stopped(self, hosts: Hosts) -> SetUp:
        """
        :param hosts: Every host.
        :return: The host.
        """
        return hosts["stopped"].result()

    def test_no_start(self, stopped: SetUp) -> None:
        """All but runnerd's start is done, and the next run does that alone."""
        run = stopped.runs["no start"]
        assert (run.code, run.actions, run.runnerd) == (0, NEW_HOST[:-1], ["inactive", "disabled"]), run.output
        assert run.messages[-1] == "runnerd isn't started, since --no-start asks for that."
        run = stopped.runs["started"]
        assert (run.code, run.actions, run.runnerd) == (0, [RUN], UP), run.output

    def test_a_host_whose_runnerd_is_up_is_left_alone(self, stopped: SetUp) -> None:
        """Whatever its slots are: they are runnerd's."""
        run = stopped.runs["up"]
        assert (run.code, run.actions, run.runnerd) == (0, [], UP), run.output
        assert run.messages[-1] == NOTHING_TO_DO

    @pytest.mark.parametrize("name, slot", [("a slot short", "runnerd-3"), ("a snapshot short", "runnerd-2")])
    def test_runnerd_isnt_started_again_without_a_slot(self, stopped: SetUp, name: str, slot: str) -> None:
        """The last line names the slot that isn't there or lacks its snapshot, and nothing is built."""
        run = stopped.runs[name]
        assert (run.code, run.actions, run.runnerd) == (1, [], ["inactive", "enabled"]), run.output
        assert f"runnerd isn't started: this host lacks {slot}, or its snapshot 'clean'" in run.errors[-1]
        assert "nothing makes its slots again" in run.errors[-1]

    def test_runnerd_isnt_started_again_when_nobody_knows(self, stopped: SetUp) -> None:
        """The last line has what Multipass said."""
        run = stopped.runs["no answer"]
        assert (run.code, run.actions, run.runnerd) == (1, [], ["inactive", "enabled"]), run.output
        assert "stand-in: multipass list --snapshots --format csv: made to fail" in run.errors[-1]

    def test_runnerd_starts_again_with_every_slot(self, stopped: SetUp) -> None:
        """Nothing else is done."""
        run = stopped.runs["whole again"]
        assert (run.code, run.actions, run.runnerd) == (0, [RUN], UP), run.output


class TestInterruptedHost:
    """A host with the slots of its image, which lacks one while runnerd is neither up nor down."""

    @pytest.fixture(name="interrupted")
    def _interrupted(self, hosts: Hosts) -> SetUp:
        """
        :param hosts: Every host.
        :return: The host.
        """
        return hosts["interrupted"].result()

    def test_a_crashed_runnerd_isnt_started_without_a_slot(self, interrupted: SetUp) -> None:
        """systemd is about to start it again. The command doesn't do that at once."""
        run = interrupted.runs["crashed"]
        assert (run.code, run.actions, run.runnerd) == (1, [], ["activating", "enabled"]), run.output
        assert LACKS_A_SLOT in run.errors[-1]

    def test_no_start_is_queued_while_runnerd_stops(self, interrupted: SetUp) -> None:
        """systemd would keep it until the stop ends."""
        run = interrupted.runs["stopping"]
        assert (run.code, run.actions, run.runnerd) == (1, [], ["deactivating", "enabled"]), run.output
        assert IS_STOPPING in run.errors[-1]
        assert interrupted.notes["stopping"] == ["stop", "inactive"]

    def test_after_the_stop_the_slots_decide(self, interrupted: SetUp) -> None:
        """runnerd isn't started without the slot, and is with it."""
        run = interrupted.runs["stopped"]
        assert (run.code, run.actions, run.runnerd) == (1, [], ["inactive", "enabled"]), run.output
        assert LACKS_A_SLOT in run.errors[-1]
        run = interrupted.runs["whole again"]
        assert (run.code, run.actions, run.runnerd) == (0, [RUN], UP), run.output

    @pytest.mark.parametrize("name, state", [("draining", "deactivating"), ("drained", "inactive")])
    def test_a_terminating_host_is_left_alone(self, interrupted: SetUp, name: str, state: str) -> None:
        """While runnerd drains, and after that. Its lack of a slot is no error."""
        run = interrupted.runs[name]
        assert (run.code, run.stderr, run.actions, run.runnerd) == (0, "", [], [state, "enabled"]), run.output
        assert run.messages == [TERMINATING]
        assert interrupted.notes["draining"] == ["stop", "inactive"]


class TestOvertakenHost:
    """A host on which a stop of runnerd begins while the command is at its start. The one start is the test's."""

    @pytest.fixture(name="overtaken")
    def _overtaken(self, hosts: Hosts) -> SetUp:
        """
        :param hosts: Every host.
        :return: The host.
        """
        return hosts["overtaken"].result()

    def test_what_the_first_look_saw_starts_nothing(self, overtaken: SetUp) -> None:
        """The step that starts runnerd looks again."""
        run = overtaken.runs["before the last look"]
        assert (run.code, run.actions, run.runnerd) == (1, [RUN], ["deactivating", "enabled"]), run.output
        assert run.errors[-1].startswith("start runnerd: failed") and IS_STOPPING in run.errors[-1]
        assert overtaken.notes["before the last look"] == ["stop", "inactive"]

    def test_a_start_after_the_look_doesnt_wait_for_a_stop(self, overtaken: SetUp) -> None:
        """systemd refuses it, and the last line says so. The next run looks again."""
        run = overtaken.runs["after the last look"]
        assert (run.code, run.actions, run.runnerd) == (1, [RUN], ["deactivating", "enabled"]), run.output
        assert "runnerd.service has 'stop' job queued" in run.output
        assert run.errors[-1].startswith("start runnerd: failed")
        assert overtaken.notes["after the last look"] == ["stop", "inactive"]
        run = overtaken.runs["the next run"]
        assert (run.code, run.actions, run.runnerd) == (1, [], ["inactive", "enabled"]), run.output
        assert LACKS_A_SLOT in run.errors[-1]

    def test_the_marker_alone_keeps_runnerd_from_starting(self, overtaken: SetUp) -> None:
        """No stop is under way that systemd could refuse the start for: the command looks for the marker again."""
        run = overtaken.runs["only the marker"]
        assert (run.code, run.stderr, run.actions, run.runnerd) == (0, "", [], ["inactive", "enabled"]), run.output
        assert run.steps[-1] == "start runnerd"
        assert run.messages[-1] == TERMINATING

    def test_a_host_that_begins_to_terminate_is_left_alone(self, overtaken: SetUp) -> None:
        """A stop is under way too, and nothing is asked of systemd."""
        run = overtaken.runs["terminating"]
        assert (run.code, run.stderr, run.runnerd) == (0, "", ["deactivating", "enabled"]), run.output
        assert run.messages[-1].startswith(TERMINATING)
        assert overtaken.notes["terminating"] == ["stop", "inactive"]


class TestForgottenStart:
    """A host on which runnerd started, and whose unit no run had enabled when it stopped."""

    @pytest.fixture(name="forgotten")
    def _forgotten(self, hosts: Hosts) -> SetUp:
        """
        :param hosts: Every host.
        :return: The host.
        """
        return hosts["forgotten"].result()

    def test_sigterm_ends_the_start(self, forgotten: SetUp) -> None:
        """runnerd has started by then. Nothing comes after the command that was under way."""
        run = forgotten.runs["SIGTERM"]
        assert (run.code, run.actions, run.runnerd) == (143, NEW_HOST, ["active", "disabled"]), run.output
        assert run.errors[-1].startswith("start runnerd: ended by SIGTERM after "), run.output
        assert "  | asked for the start" in run.messages

    def test_systemd_has_forgotten_it(self, forgotten: SetUp) -> None:
        """The unit looks like one that never started. If it didn't, the next test would show nothing."""
        assert sorted(str(forgotten.notes["systemd"]).splitlines()) == NO_TRACES

    @pytest.mark.parametrize("name", ["a slot short", "still a slot short"])
    def test_nothing_makes_the_slots_again(self, forgotten: SetUp, name: str) -> None:
        """The host itself remembers the start."""
        run = forgotten.runs[name]
        assert (run.code, run.actions, run.runnerd) == (1, [], ["inactive", "disabled"]), run.output
        assert LACKS_A_SLOT in run.errors[-1] and "nothing makes its slots again" in run.errors[-1]

    def test_the_enabling_is_made_up_for(self, forgotten: SetUp) -> None:
        """With every slot runnerd starts. Its unit can't be enabled, and the next run does that, and nothing else."""
        run = forgotten.runs["not enabled"]
        assert (run.code, run.actions, run.runnerd) == (1, [RUN], ["active", "disabled"]), run.output
        assert "no enable runnerd.service" in run.errors[-1]
        run = forgotten.runs["enabled"]
        assert (run.code, run.actions, run.runnerd) == (0, [], UP), run.output
        assert run.steps == ["look at the host", "enable runnerd's unit"]


class TestSeenStart:
    """A host on which somebody else has started runnerd, and whose unit nobody has enabled when it stops."""

    @pytest.fixture(name="seen")
    def _seen(self, hosts: Hosts) -> SetUp:
        """
        :param hosts: Every host.
        :return: The host.
        """
        return hosts["seen"].result()

    def test_until_runnerd_starts_a_slot_is_made_again(self, seen: SetUp) -> None:
        """A run with --no-start leaves nothing that says that runnerd has started."""
        run = seen.runs["a slot short, never started"]
        assert (run.code, run.actions, run.runnerd) == (0, [SNAPD, BUILD], ["inactive", "disabled"]), run.output
        assert seen.notes["record before"] == ""

    @pytest.mark.parametrize("name", ["up", "still up"])
    def test_a_runnerd_that_is_up_is_left_alone(self, seen: SetUp, name: str) -> None:
        """It isn't enabled either. The host writes down that it has started."""
        run = seen.runs[name]
        assert (run.code, run.actions, run.runnerd) == (0, [], ["active", "disabled"]), run.output
        assert run.messages[-1] == NOTHING_TO_DO
        assert seen.notes["was left alone"]
        assert seen.notes["record after"] == "runnerd was found to have started\n"

    def test_nothing_makes_its_slots_again(self, seen: SetUp) -> None:
        """To systemd the unit is like one that never started."""
        assert sorted(str(seen.notes["systemd"]).splitlines()) == NO_TRACES
        run = seen.runs["a slot short"]
        assert (run.code, run.actions, run.runnerd) == (1, [], ["inactive", "disabled"]), run.output
        assert LACKS_A_SLOT in run.errors[-1] and "nothing makes its slots again" in run.errors[-1]

    def test_with_every_slot_runnerd_starts(self, seen: SetUp) -> None:
        """And this time its unit is enabled."""
        run = seen.runs["whole again"]
        assert (run.code, run.actions, run.runnerd) == (0, [RUN], UP), run.output


class TestSilentMultipass:
    """Hosts whose Multipass can't list the slots."""

    def test_a_host_with_slots_isnt_taken_for_a_new_one(self, hosts: Hosts) -> None:
        """The command says that it can't tell, and does nothing, also with a part of an answer. With a whole one, it
        sees the slots."""
        runs = hosts["silent"].result().runs
        run = runs["no answer"]
        assert (run.code, run.actions, run.runnerd) == (1, [], ["inactive", "disabled"]), run.output
        assert run.steps == ["look at the host"]
        assert "multipass list --snapshots --format csv: made to fail" in run.errors[-1]
        for name, said in {
            "half an answer": "the row 'runnerd-3,clean', which is no snapshot's",
            "two columns": "runnerd-3,clean\\n', which is no list of snapshots",
            "two titles": "it printed 'Instance,Snapshot\\n', which is no list of snapshots",
        }.items():
            run = runs[name]
            assert (run.code, run.actions, run.runnerd) == (1, [], ["inactive", "disabled"]), run.output
            assert said in run.errors[-1]
        assert (runs["an answer"].code, runs["an answer"].actions) == (0, [RUN]), runs["an answer"].output

    def test_a_new_host_makes_no_slots(self, hosts: Hosts) -> None:
        """Only a slot that is known to be missing is made. The next run can't tell either, and does nothing."""
        runs = hosts["unanswered"].result().runs
        run = runs["no answer"]
        assert (run.code, run.actions) == (1, NEW_HOST[: NEW_HOST.index(BUILD)]), run.output
        assert run.errors[-1].startswith("make the slots: failed")
        for run in (runs["no answer"], runs["still none"]):
            assert "multipass list --snapshots --format csv: made to fail" in run.errors[-1]
            assert run.runnerd == ["inactive", "disabled"]
        assert (runs["still none"].code, runs["still none"].actions) == (1, [])

    def test_with_an_answer_it_makes_them(self, hosts: Hosts) -> None:
        """And then runnerd starts. An empty file isn't taken for the slot image: the host gets it from the bucket."""
        unanswered = hosts["unanswered"].result()
        run = unanswered.runs["an answer"]
        assert (run.code, run.actions, run.runnerd) == (0, [SNAPD, BUILD, RUN], UP), run.output
        assert any(line.startswith("get the slot image: done (") for line in run.messages), run.output
        assert unanswered.notes["image"] > 0


class TestRefusedHosts:
    """Hosts that the command refuses. It changes nothing on them."""

    @pytest.mark.parametrize("name", ["no slot image", "no bucket", "a null bucket", "an empty bucket"])
    def test_a_host_that_makes_its_slots_needs_the_slot_image(self, hosts: Hosts, name: str) -> None:
        """The last line names each key that is missing."""
        incomplete = hosts["incomplete"].result()
        run = incomplete.runs[name]
        assert (run.code, run.actions, run.runnerd) == (1, [], ["inactive"]), run.output
        missing = [key for key in SLOT_IMAGE_SETTINGS if key in run.errors[-1]]
        assert missing == (list(SLOT_IMAGE_SETTINGS) if name == "no slot image" else ["slot_image_bucket"])
        before, after = incomplete.notes[name]
        assert after == before

    @pytest.mark.parametrize(
        "name, says",
        [
            ("a key too many", 'apt_repositories[0] has the key "arch"'),
            ("half a fingerprint", "apt_repositories[0].key_fingerprint must be a key's full fingerprint"),
            ("a long name", "runner_prefix must have 53 characters at most"),
        ],
    )
    def test_settings_that_runnerd_wouldnt_take(self, hosts: Hosts, name: str, says: str) -> None:
        """Before anything is installed, and not once runnerd reads its config."""
        incomplete = hosts["incomplete"].result()
        run = incomplete.runs[name]
        assert (run.code, run.actions, run.runnerd) == (1, [], ["inactive"]), run.output
        assert f"nothing was set up: {says}" in run.errors[-1]
        before, after = incomplete.notes[name]
        assert after == before

    @pytest.mark.parametrize(
        "name, slot", [("four", "runnerd-4"), ("four again", "runnerd-4"), ("a snapshot short", "runnerd-2")]
    )
    def test_an_image_ships_all_the_slots_or_none(self, hosts: Hosts, name: str, slot: str) -> None:
        """Otherwise the last line says what doesn't match."""
        mismatched = hosts["mismatched"].result()
        run = mismatched.runs[name]
        assert (run.code, run.actions, run.runnerd) == (1, [], ["inactive", "disabled"]), run.output
        assert f"lacks {slot}, or its snapshot 'clean'. An image has to have every slot" in run.errors[-1]
        before, after = mismatched.notes[name]
        assert after == before

    def test_with_every_slot_runnerd_starts(self, hosts: Hosts) -> None:
        """And that is all."""
        run = hosts["mismatched"].result().runs["whole"]
        assert (run.code, run.actions, run.runnerd) == (0, [RUN], UP), run.output
