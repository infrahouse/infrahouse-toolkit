# A runnerd host for the container tests: Ubuntu 24.04 with systemd, the toolkit's standalone package, installed as a
# host installs it, and the stand-ins of world/. See test_hosts.py. conftest.py builds it, in a directory that also has
# the package, as toolkit.deb, and the stand-in for S3, fake_s3.py.
#
# git, nftables and qemu-utils are packages of a repository in the image: apt installs them as it does on a host, but
# what is in them are the stand-ins. manuals is a fourth one, which every host has: with it, dpkg can be slow. The
# network is needed to build the image, not to run it.
FROM ubuntu:24.04

RUN apt-get update \
  && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    systemd systemd-sysv dbus python3 psmisc needrestart reprepro gpg s3fs \
  && systemctl mask systemd-resolved.service systemd-networkd.service console-getty.service

COPY world/ /world/
RUN /world/bin/make-packages \
  && rm -f /etc/apt/sources.list.d/* \
  && echo 'deb [trusted=yes] file:/world/packages ./' > /etc/apt/sources.list \
  && ln -s /world/bin/snap /usr/bin/snap \
  && touch /world/actions /world/questions /world/fail /world/hang \
  && cp /world/units/* /etc/systemd/system/ \
  && systemctl enable fake-s3.service lifetime.timer

# The package's git is the stand-in. No lists of packages stay: a cloud image comes without them, or with old ones.
COPY toolkit.deb fake_s3.py /world/
RUN apt-get update \
  && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends manuals /world/toolkit.deb \
  && rm -rf /var/lib/apt/lists/*

CMD ["/world/bin/boot"]
