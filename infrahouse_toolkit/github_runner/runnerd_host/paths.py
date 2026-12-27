"""
Where a runnerd host has what it is set up with.
"""

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class HostPaths:  # pylint: disable=too-many-instance-attributes
    """
    The files and directories of a runnerd host. runnerd's README has most of them, in "What goes where on a Linux
    host".
    """

    #: runnerd's clone. Its units and its scripts name this directory.
    clone: str = "/root/runnerd"
    #: dpkg's journal. It has entries, whose names are numbers, while a dpkg works, and after one that was cut off.
    dpkg_journal: str = "/var/lib/dpkg/updates"
    #: runnerd's configs and the firewall rules of its slots.
    etc: str = "/etc/runnerd"
    #: The slot image. Multipass reads an image only from the snap's own directories.
    image: str = "/var/snap/multipass/common/slot-cache/slot.qcow2"
    #: Held by a run of the command, and by each command that it runs.
    lock: str = "/run/runnerd-host.lock"
    #: Multipass's client.
    multipass: str = "/snap/bin/multipass"
    #: A link to the directory of the Multipass snap's revision, which is its name.
    multipass_revision: str = "/snap/multipass/current"
    #: What the host writes down while it makes its slots. That this directory is there says that the clone is the
    #: host's own, and not its image's.
    records: str = "/var/lib/runnerd-host"
    #: The loader of the slots' firewall rules.
    rules_loader: str = "/usr/local/sbin/runnerd-slot-rules"
    #: That runnerd may have started here. It isn't in ``records``, which a host whose image ships its slots never gets.
    start_record: str = "/var/lib/runnerd-host.start"
    #: The toolkit's ``ih-github``, as a host has it.
    toolkit: str = "/usr/local/bin/ih-github"
    #: systemd's units.
    units: str = "/etc/systemd/system"

    # --- Public properties ---

    @property
    def base_yaml(self) -> str:
        """
        :return: The cloud-init file of a slot that is built.
        :rtype: str
        """
        return os.path.join(self.clone, "base.yaml")

    @property
    def image_config(self) -> str:
        """
        :return: The runnerd config that the slot image is made from.
        :rtype: str
        """
        return os.path.join(self.etc, "image.json")

    @property
    def names_record(self) -> str:
        """
        :return: The revision of the Multipass snap whose names the check has passed.
        :rtype: str
        """
        return os.path.join(self.records, "names-checked-for-multipass")

    @property
    def runnerd_config(self) -> str:
        """
        :return: The config that runnerd runs with, and that the slots are made by.
        :rtype: str
        """
        return os.path.join(self.etc, "runnerd.json")

    @property
    def script(self) -> str:
        """
        :return: runnerd itself.
        :rtype: str
        """
        return os.path.join(self.clone, "runnerd.py")

    @property
    def slot_yaml(self) -> str:
        """
        :return: The cloud-init file of a slot that is made from the slot image.
        :rtype: str
        """
        return os.path.join(self.clone, "slot.yaml")
