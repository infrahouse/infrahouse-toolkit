"""
.. topic:: ``ih-github runnerd-host``

    A ``ih-github runnerd-host`` subcommand: makes an Ubuntu 24.04 host one that runs `runnerd
    <https://github.com/infrahouse/runnerd>`_, which runs each job of GitHub Actions in a VM of its own, a "slot". It
    makes the host's slots, unless the host's image came with them, and then starts runnerd:

    .. code-block:: bash

        ih-github runnerd-host --settings /etc/runnerd/host.json

    Root runs it: Puppet, at each of its runs while runnerd isn't up, or a person. A run with nothing to do changes
    nothing, but that it writes down a start of runnerd that it is the first one to see. One that failed is followed by
    another one, which goes on from the step that failed.

    **What it does** depends on what it finds on the host:

    - *runnerd is up*: nothing. If the last run that started it ended before it had enabled its unit, the unit is
      enabled. A runnerd that somebody else has started is left as it is, enabled or not. The first run that sees it
      writes that down.
    - *runnerd has started here before, and isn't up*: it is started, if the host has every slot. Nothing else is done,
      whatever the settings are by now: it goes on with what it ran with. Its slots are therefore the ones that
      ``runnerd.json`` names, and not those of the settings.
    - *The host has to make its slots*: it lacks a slot, or a slot's snapshot ``clean``, and runnerd has never started
      here. The steps are those of runnerd's README, in its order: Multipass, ``git``, ``nftables`` and ``qemu-utils``,
      runnerd's clone at its commit, the slots' firewall rules and the units, ``runnerd-check-names``, the slot image,
      and the slots. The slot image is ``ih-github runner-slot-image``'s, with the pool's bucket. Then runnerd is
      started.
    - *The host has made its slots*: it has them all, and the slot image, and runnerd has never started here. The rules'
      unit is started and enabled, unless it is, ``runnerd.json`` is written, and runnerd is started. Nothing is made
      again.
    - *The host's image came with its slots*: it has them all, and no slot image. The same, and ``runnerd.json`` has no
      image in it. An empty file with the slot image's name is none.

    Nothing starts runnerd but the last step, and that looks for the slots itself: runnerd starts only if every one that
    ``runnerd.json`` names is there with its snapshot. Just before it asks systemd for the start, it writes
    ``/var/lib/runnerd-host.start``, and it enables the unit afterwards. By any of these a later run knows that runnerd
    has started, or may have: the file, the enabled unit, or what systemd says of the unit. A unit that has started,
    isn't enabled and has stopped looks to systemd like a new one, and then only the file tells. It never stands for the
    slots. If somebody else starts runnerd, the file is written by the first run that sees that, while runnerd is up or
    as long as systemd remembers it. A start that no run has seen is one that nobody knows of: once runnerd has stopped,
    the host counts as one on which it has never started.

    **What it refuses.** It exits 1, and has changed nothing, but for that file if it has just seen a start, when

    - *runnerd is stopping*, which takes it as long as its longest job. A start would wait for the stop's end, with
      nobody to look for the slots then. If a stop begins between the look and the start, systemd refuses the start;
    - *a slot is gone, and runnerd has started here before*. Its slots are its own from then on, and nothing makes them
      again. Replace the host;
    - *the host's image has runnerd, but not every slot* that the settings ask for. An image has to have them all, or no
      runnerd. ``/root/runnerd`` is the host's own, and not its image's, if ``/var/lib/runnerd-host`` is there;
    - *systemd or Multipass doesn't answer*, or answers what nobody expects, such as half of a list. Multipass has two
      minutes: just after a boot it doesn't answer at once;
    - *runnerd has started here before, and its config is gone* or doesn't say which slots runnerd has. Nothing writes
      ``runnerd.json`` again on such a host: put it back, or replace the host;
    - *the settings are wrong*. If the look at the host failed too, the message says both;
    - *another run is at work* on the host, or a command that a killed run has left.

    A host that is terminating is left alone, with exit 0: one that has the file that the setting ``terminating_marker``
    names. If that file appears during a run, the step that is under way is the last one. The last step looks for the
    file again right before it asks for runnerd's start, since its look for the slots can take two minutes.

    The command never restarts, reloads or stops runnerd's unit, the rules' unit or multipassd: each would end the
    host's jobs. Once runnerd has started on a host, nothing of what the command made changes. Another
    ``runnerd_commit``, another number of ``slots``, and any other setting that has changed, reaches new hosts only. So
    does a setting that was wrong when runnerd was started and failed: replace the host.

    **The settings** are one JSON object in the file ``--settings``, or in the one that it links to. A key that isn't in
    these tables is ignored. A null and an empty string count as missing, and an empty list doesn't. The message names
    every key that is missing or wrong, of those that the host needs, and nothing has been set up then. In a list it
    names the item, counted from 0, such as ``packages[2]``, and five wrong ones of a list at most. What the host needs
    depends on what it is, so the host is looked at first. For that look the command needs ``slots``, ``slot_host`` and
    ``terminating_marker``. Without them it looks at nothing, and names only the keys that every host needs.

    Every host needs these. The first eight are keys of the host's ``runnerd`` fact, as terraform-aws-actions-runner's
    ``docs/runnerd.md`` describes them:

    .. list-table::
       :header-rows: 1

       * - Key
         - Value
         - What for
       * - ``github_org_name``
         - organization's name
         - The organization that the runners register with.
       * - ``github_app_id``
         - whole number, 1 or more
         - The GitHub App that runnerd gets its token as.
       * - ``github_app_kms_key_arn``
         - ARN of a KMS key, or of a key's alias
         - The KMS key that signs for the App.
       * - ``labels``
         - list of one or more strings
         - The runners' labels.
       * - ``slots``
         - whole number, 1 or more
         - How many slots the host has: ``<slot_host>-1`` to ``<slot_host>-<slots>``.
       * - ``slot_vcpus``
         - whole number, 1 or more
         - A slot's vCPUs.
       * - ``slot_memory_gb``
         - whole number, 1 or more
         - A slot's memory, in GB.
       * - ``aws_region``
         - region, such as ``us-west-1``
         - The region of the bucket.
       * - ``slot_host``
         - name of letters, digits and ``-``, the first a letter
         - What the slots' names begin with. An image that ships its slots has built them under this name.
       * - ``runner_prefix``
         - name of letters, digits, ``.``, ``_`` and ``-``, the first a letter or a digit
         - What the runners' names begin with. It tells the hosts apart: the host's instance ID.
       * - ``runnerd_commit``
         - 40 lowercase hex digits
         - The commit of runnerd that a new host installs.
       * - ``terminating_marker``
         - absolute path
         - The file that says that the host is terminating. The host's drain makes it before it stops runnerd.

    ``slot_host`` and ``runner_prefix`` have 53 characters at most with up to 9 slots, 52 with 10 to 99, and so on.
    GitHub takes 64 for a runner's name, and runnerd puts ``-<slot>-<8 hex digits>`` after either of them. A host needs
    these five too, keys of the fact, unless its image came with its slots:

    .. list-table::
       :header-rows: 1

       * - Key
         - Value
         - What for
       * - ``slot_disk_gb``
         - whole number, 1 or more
         - A slot's disk, in GB.
       * - ``slot_image_bucket``
         - bucket name
         - The bucket in which the pool's hosts share the slot image.
       * - ``packages``
         - list of Debian packages' names
         - The packages that the slots have.
       * - ``apt_repositories``
         - list of objects
         - The repositories that they come from. Each has the six keys below, and no other.
       * - ``prepull_images``
         - list of Docker images, such as ``postgres:18``
         - The Docker images that the slots have.

    The six keys of a repository are strings, but for ``components``. What each may have is what runnerd takes:

    - ``name``: lowercase letters, digits and ``-``, 63 at most, and the first isn't ``-``. No two have the same one;
    - ``url`` and ``key_url``: ``https://``, a host, a port if need be, and a path of letters, digits and ``._~+/-``;
    - ``suite``, and each of the one or more ``components``: letters, digits, ``.``, ``_`` and ``-``, the first a letter
      or a digit;
    - ``key_fingerprint``: the key's full one, 40 or 64 hex digits, without spaces.

    An example:

    .. code-block:: json

        {
          "github_org_name": "example",
          "github_app_id": 123456,
          "github_app_kms_key_arn": "arn:aws:kms:us-west-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab",
          "labels": ["self-hosted", "linux"],
          "slots": 3,
          "slot_vcpus": 2,
          "slot_memory_gb": 4,
          "aws_region": "us-west-1",
          "slot_host": "runnerd",
          "runner_prefix": "i-0123456789abcdef0",
          "runnerd_commit": "57a05bfbfdfde142319d59779e9e8a861e66c764",
          "terminating_marker": "/var/lib/runnerd-drain/terminating",
          "slot_disk_gb": 30,
          "slot_image_bucket": "example-pool-runnerd",
          "packages": ["golang"],
          "apt_repositories": [
            {
              "name": "example",
              "url": "https://apt.example.com",
              "suite": "noble",
              "components": ["main"],
              "key_url": "https://apt.example.com/key.asc",
              "key_fingerprint": "0123456789ABCDEF0123456789ABCDEF01234567"
            }
          ],
          "prepull_images": ["postgres:18"]
        }

    **What it writes.** All of it is root's. A file is written whole or not at all.

    - ``/etc/runnerd/runnerd.json``: runnerd's config;
    - ``/etc/runnerd/image.json``: the config that the slot image is made from. What the image's ID covers comes from
      the settings alone, so two hosts with the same settings share an image;
    - ``/root/runnerd``: runnerd's clone. From it come ``slots.nft``, ``slots-bridge-name.nft`` and
      ``slots-bridge-ports.nft`` in ``/etc/runnerd``, ``/usr/local/sbin/runnerd-slot-rules``, and the units
      ``runnerd-slot-rules.service`` and ``runnerd.service`` in ``/etc/systemd/system``;
    - ``/var/snap/multipass/common/slot-cache/slot.qcow2``: the slot image. Multipass reads one only from the snap's own
      directories;
    - ``/var/lib/runnerd-host``: that the clone is the host's own, and for which revision of the Multipass snap
      ``runnerd-check-names`` has passed;
    - ``/var/lib/runnerd-host.start``: that runnerd may have started here, and whether its unit's enabling is still to
      come. It is on the disk before the start is asked for. If somebody else has started runnerd, it says only that
      runnerd was found to have started.

    **What a step goes by** is what it makes, as the host has it: the snap and its hold as snapd lists them, the
    packages, with nothing that dpkg has left to do, the clone's commit, the files' content and permissions, what
    systemd has loaded, an image that is newer than all it is made from, the slots with their snapshots.
    ``runnerd-check-names`` leaves nothing to see, so its success is written down. After a step, the same look has to
    find what the step makes. Something else in the place of a file, such as an empty file with the slot image's name,
    is replaced. A directory there is an error: remove it.

    **Time.** Each step has a limit, one that only writes files too, and one that runs out is ended. The wait for
    another host's slot image is ``--image-timeout``, 900 seconds by default. With that, a run takes 11670 seconds at
    most, with each step at its limit. Whatever calls this needs a longer limit of its own. A launch hook that ends the
    host after 1800 seconds doesn't wait for that: a new host is ready within a few minutes, or in some 25 if it waits
    the whole ``--image-timeout`` and then builds the image itself.

    **The log.** INFO goes to stdout, warnings and errors to stderr, and all of it is ASCII. Each step has a line when
    it begins, and one when it ends, with its seconds. What its commands printed is between the two, each line marked
    with ``|``, as a terminal would end up showing it: without what a spinner has drawn. It is the last 200 lines, and
    the last 1000 characters of a line. What a command printed that was only asked something is there if it gave no
    answer. The last line of a run that failed says which step it was, and why.

    **Exit codes.** 0: runnerd is up, or the host is terminating, or ``--no-start`` was given and the host is ready. 1:
    the run failed, and the last line says why. 2: an option is wrong. 143 and 130: SIGTERM or Ctrl-C stopped the run.
    The command of the step that was under way has been ended, and no other one has been run. The next run goes on from
    that step. If that was runnerd's start, systemd may have started it all the same: the next run then enables its
    unit.

    **dpkg isn't cut off** when a signal or the step's limit ends an install of packages, since every ``apt-get`` on the
    host would refuse to work after that, Puppet's too. The run waits until dpkg has ended, a minute at most, which can
    come on top of the step's limit. The packages may be installed then. If a dpkg was cut off all the same, by anybody,
    the step that installs the packages finishes it first, with ``dpkg --configure -a``.

    **A run that is killed,** with SIGKILL for example, leaves the command that it was running. That one goes on, and
    until it ends no other run begins. ``fuser -v /run/runnerd-host.lock`` shows it. Then a new run goes on from that
    step.

    **A VM can stay** if a signal, or the limit of its step, ends ``runnerd-check-names``: a VM with 1 GB of memory and
    a disk of 5 GB, named ``runnerd-names-<8 hex digits>``. The check deletes its VM only once the VM's launch has
    succeeded, and the launch is most of its time. If it is ended during that, or if the launch fails, it only prints
    the name, which is then in the log; if it is killed, it doesn't do that either. The next run checks again, with
    another VM, and leaves this one. So once no run is at work, look for such a VM with ``multipass list``, and delete
    it with ``multipass delete --purge <name>``.

    **What it runs.** Each command is run by its full path and never through a shell, with an environment that has
    ``HOME=/root``, ``LC_ALL=C.UTF-8`` and ``PATH``, and nothing of the caller's. The AWS credentials are therefore
    those of the host's role. ``ih-github runner-slot-image`` says what the role needs. runnerd's token needs
    ``kms:Sign`` besides, once runnerd runs: see ``ih-github runner-app-token``.
"""

import sys
from logging import getLogger

import click

from infrahouse_toolkit.cli.ih_github.params import FiniteSeconds
from infrahouse_toolkit.github_runner.exceptions import IHRunnerdHostError
from infrahouse_toolkit.github_runner.runnerd_host.runnerd_host import RunnerdHost
from infrahouse_toolkit.github_runner.runnerd_host.settings import HostSettings
from infrahouse_toolkit.github_runner.slot_image.stop import StopSignals

LOG = getLogger(__name__)

#: Where Puppet writes the settings.
DEFAULT_SETTINGS = "/etc/runnerd/host.json"
#: How long to wait for another host's image, in seconds. The launch hook gives a host 1800. This outlasts the build of
#: a host that dies at its end, its lock's lease of a minute, and the build of the host that takes over.
DEFAULT_IMAGE_TIMEOUT = 900


@click.command(name="runnerd-host", short_help="Set a runnerd host up: its slots, then runnerd.")
@click.option(
    "--settings",
    "settings_path",
    type=click.Path(),
    default=DEFAULT_SETTINGS,
    show_default=True,
    help="The host's settings, a JSON file.",
)
@click.option(
    "--start/--no-start",
    default=True,
    show_default=True,
    help="Whether to start runnerd in the end.",
)
@click.option(
    "--image-timeout",
    type=FiniteSeconds(min=0),
    default=DEFAULT_IMAGE_TIMEOUT,
    show_default=True,
    help="How long to wait for another host's slot image, in seconds.",
)
def cmd_runnerd_host(settings_path: str, start: bool, image_timeout: float) -> None:
    """
    Set a runnerd host up: make its slots, the VMs that its jobs run in, and then start runnerd.

    A host with nothing yet gets Multipass, runnerd, the slots' firewall rules, the pool's slot image and its slots. A
    host that has its slots, its own or its image's, gets only runnerd's config. runnerd is started only if every slot
    is there with its snapshot.

    \b
        ih-github runnerd-host --settings /etc/runnerd/host.json

    Run it as root, as often as you like. If there is nothing to do, it does nothing. After a run that failed, it goes
    on from the step that failed. It never restarts or stops runnerd. Once runnerd has started on a host, it never makes
    the slots again, and other settings change nothing there.

    \b
    The settings are one JSON object:
      github_org_name, github_app_id, github_app_kms_key_arn, labels, slots,
      slot_vcpus, slot_memory_gb, aws_region: as in the host's runnerd fact;
      slot_host: what the slots' names begin with, such as runnerd;
      runner_prefix: what the runners' names begin with, the instance ID;
      runnerd_commit: the commit of runnerd to install;
      terminating_marker: the file that says that the host is terminating;
      slot_disk_gb, slot_image_bucket, packages, apt_repositories,
      prepull_images: as in the fact, unless the image came with its slots.

    It exits 0 when runnerd is up, when the host is terminating, and with --no-start when the host is ready. It exits
    1 when a step fails, when runnerd is stopping, when a slot is gone since runnerd has started, and when systemd or
    Multipass doesn't answer. The last line says what it was. SIGTERM and Ctrl-C end the step's command, and the exit
    code is 143 or 130.
    """
    try:
        with StopSignals() as stop:
            RunnerdHost(HostSettings.load(settings_path), stop, image_timeout).set_up(start)
    except IHRunnerdHostError as err:
        LOG.error("%s", err)
        sys.exit(1)
