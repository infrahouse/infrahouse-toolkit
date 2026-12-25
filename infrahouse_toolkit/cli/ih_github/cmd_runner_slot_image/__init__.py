"""
.. topic:: ``ih-github runner-slot-image``

    A ``ih-github runner-slot-image`` subcommand: gets a runnerd host its slot image, the disk of a built VM that the
    host makes its VMs ("slots") from. Every host of a pool needs the same image. Building it takes about 4 minutes and
    downloading it 17 seconds, so one host builds it and uploads it to the pool's S3 bucket, and the others wait and
    download it:

    .. code-block:: bash

        ih-github runner-slot-image --bucket example-pool-runnerd --region us-west-1 \\
            --config /root/runnerd/image.json \\
            --output /var/snap/multipass/common/slot-cache/slot.qcow2

    **Inputs.** Each is an option, and none comes from an environment variable. The AWS credentials are the default
    chain's: on a host, its role's.

    - ``--bucket`` and ``--region``: the pool's bucket.
    - ``--runnerd``: runnerd's script.
    - ``--config``: the runnerd config that the image is made from.
    - ``--output``: the image's file on this host. Its directory must exist. An output that is the config or runnerd's
      script, under any name, is refused before anything runs.
    - ``--timeout``: how long to wait for another host's image, in seconds. A host's launch hook ends it 1800 seconds
      after the launch. Some 250 of them pass before this command runs, a build after a wait that ended without an
      image takes 240, and making the slots 80. The default, 1200, leaves room for all of them.

    **What it does.** ``runnerd.py slot-image-id`` prints the ID of the image that the config asks for. The image is
    ``images/<ID>.qcow2`` in the bucket, and its lock ``locks/<ID>``.

    1. The image is in the bucket: the host downloads it. No lock is involved.
    2. It isn't, and the host gets the lock: it looks again, because another host may have published the image
       meanwhile. If the image still isn't there, ``runnerd.py slot-image`` builds it at the output, and the host
       uploads it.
    3. Another host has the lock: this one looks for the image, and tries for the lock, every 2 seconds. The lock of a
       host that died is free again after its lease, 60 seconds, and one of the hosts that wait builds. Once
       ``--timeout`` is over, the host doesn't look again, doesn't ask for the lock again and doesn't begin a build. If
       S3 gave it the lock too late, it releases it.

    The host's Python, ``/usr/bin/python3``, runs runnerd, with an environment of its own that has nothing of the
    command's. What runnerd logs appears as it comes.

    **A download** goes in parallel parts to a new file beside the output, ``<output>.<8 hex digits>.download``. Once
    its SHA-256 is the one in the object's metadata, it gets the output's name, readable by all, as Multipass's daemon
    needs it. Otherwise it is removed. If that name is another file's by then, that file is neither published nor
    removed, and the download has failed.

    **An upload** goes in parallel parts, with the SHA-256 in the metadata, and ends on the condition that there is no
    such image yet. One that fails is aborted. An image that got shorter since its SHA-256 was taken is a failed upload:
    nobody could replace it in the bucket.

    **The bucket and the role.** The host's role needs, and nothing more:

    - ``s3:ListBucket`` on the bucket. Without it S3 answers 403, not 404, for an image or a lock that isn't there, and
      the command fails;
    - ``s3:GetObject``, ``s3:PutObject`` and ``s3:AbortMultipartUpload`` on ``images/*``;
    - ``s3:GetObject``, ``s3:PutObject`` and ``s3:DeleteObject`` on ``locks/*``.

    The bucket's policy should refuse, to everybody, an image that is finished without ``If-None-Match``, a lock that is
    written without ``If-None-Match`` or ``If-Match``, and a lock that is deleted without ``If-Match``: the command does
    none of that. It must let two requests under ``images/`` through that have no condition, ``CreateMultipartUpload``
    and ``UploadPart``: of a multipart upload only the end, ``CompleteMultipartUpload``, has one. In a policy the key
    ``s3:ObjectCreationOperation`` tells them apart. The bucket's lifecycle should expire the images, and abort the
    uploads that a host left when it disappeared.

    **Exit codes.** 0: the output is the image. These don't change that, and are in the log:

    - another host published the image first, and S3 refused this upload;
    - the upload failed for any other reason: an error, because the next host then builds again;
    - the lock was lost, or couldn't be released: a warning.

    1: the host has no image, and the last line of the log says what failed: runnerd, S3's answer to the look for the
    image or to the request for the lock, the wait, or the download. An output that was there before is untouched. The
    command never builds because S3 gave an error. What S3 refuses, such as a 403 or a bucket that isn't there, ends it
    at once. A failure of S3's own, no answer, or one that isn't whole, ends it when it comes in three tries in a row.
    S3's 409, which says that another request was in flight, is no error: the host looks, or asks for the lock, again
    until ``--timeout`` is over, and a transfer is begun again, three times at most.

    2: an option is missing, or its value has the wrong form.

    143 and 130: SIGTERM or Ctrl-C stopped it. It has ended runnerd and what runnerd started, aborted the upload,
    removed its own file and released the lock. What was under way when the signal came was the last step that it took:
    an older output is still there unless the image had its name already. The VM that runnerd was building in is
    Multipass's: it stays until the next ``slot-image`` on the host, which deletes it.

    **A bad object.** If the object in the bucket has no SHA-256 in its metadata, or another one than its bytes have,
    every host that asks for this image exits 1, and new hosts don't help. No host can get past it: the policy refuses
    to replace an image, and the role can't delete one. Somebody with ``s3:DeleteObject`` on ``images/*`` has to delete
    the object. The next host then builds the image again. Otherwise the object stays until the bucket's lifecycle
    expires it. When only one host says that the SHA-256 is another one, look at that host first: at its disk, for
    example.

    **A run that is killed,** with SIGKILL for example, can't clean up. The next run on the host works all the same, but
    it doesn't clean up either, since another run may still be at work. What can be left:

    - its unfinished download, ``<output>.<8 hex digits>.download``, which can be as large as the image. Nothing reads
      it: remove it when no run of this command is left on the host;
    - runnerd, if the run was building. It goes on until its image has the output's name, and nobody uploads that one.
      Until then another ``slot-image`` on the host exits 1 at once, and so does this command if it has to build. Wait
      for its end, or end it with ``kill -INT -- -<its PID>``, on which it removes its unfinished file,
      ``<output>.<8 hex digits>.partial``. If runnerd was killed too, that file stays: remove it;
    - the lock, until its lease is over, and an unfinished upload, until the bucket's lifecycle aborts it.

    **The log.** INFO goes to stdout, warnings and errors to stderr. It says as it happens that the host waits, builds,
    uploads or downloads, and at the end one line has the image's ID, how the host got it, its size and how long each
    step took. It quotes none of S3's text: of an answer it has the HTTP status and the error code. That holds for what
    infrahouse-core's lock logs too, in which the content of another host's lock is left out. What the AWS libraries log
    can quote S3, so none of it is there, also not with ``ih-github --debug``.
"""

import sys
from logging import getLogger

import click

from infrahouse_toolkit.cli.ih_github.params import AWS_REGION, S3_BUCKET, FiniteSeconds
from infrahouse_toolkit.github_runner.exceptions import IHSlotImageError
from infrahouse_toolkit.github_runner.slot_image.bucket import SlotImageBucket
from infrahouse_toolkit.github_runner.slot_image.runner_slot_image import (
    RunnerSlotImage,
)
from infrahouse_toolkit.github_runner.slot_image.runnerd import Runnerd
from infrahouse_toolkit.github_runner.slot_image.stop import StopSignals

LOG = getLogger(__name__)

#: How long to wait for another host's image, in seconds. The launch hook gives a host 1800: about 250 pass before the
#: command runs, a build after the wait takes 240, and making the slots 80.
DEFAULT_TIMEOUT = 1200


@click.command(name="runner-slot-image", short_help="Get a runnerd host its slot image.")
@click.option("--bucket", type=S3_BUCKET, required=True, help="The pool's S3 bucket, which its hosts share images in.")
@click.option("--region", type=AWS_REGION, required=True, help="The bucket's AWS region.")
@click.option(
    "--runnerd",
    type=click.Path(),
    default="/root/runnerd/runnerd.py",
    show_default=True,
    help="runnerd's script. /usr/bin/python3 runs it.",
)
@click.option("--config", type=click.Path(), required=True, help="The runnerd config that the image is made from.")
@click.option(
    "--output",
    type=click.Path(),
    required=True,
    help="The file that is to be the image. Its directory must exist.",
)
@click.option(
    "--timeout",
    type=FiniteSeconds(min=0),
    default=DEFAULT_TIMEOUT,
    show_default=True,
    help="How long to wait for another host's image, in seconds.",
)
def cmd_runner_slot_image(  # pylint: disable=too-many-arguments
    bucket: str, region: str, runnerd: str, config: str, output: str, timeout: float
) -> None:
    """
    Get a runnerd host its slot image, the disk that it makes its VMs from.

    Every host of a pool needs the same image, and shares it through the pool's S3 bucket. If the image is there, the
    host downloads it. If it isn't, the one host that gets the image's lock builds it with runnerd's slot-image, as
    root, and uploads it. The others wait, and download it within seconds of the upload's end. If the host that builds
    dies, one of the others builds.

    \b
        ih-github runner-slot-image --bucket example-pool-runnerd --region us-west-1 \\
            --config /root/runnerd/image.json \\
            --output /var/snap/multipass/common/slot-cache/slot.qcow2

    The image is images/<ID>.qcow2 in the bucket, and its lock locks/<ID>. The ID is what runnerd's slot-image-id
    prints for --config.

    \b
    The AWS credentials are the default chain's. The role needs:
      s3:ListBucket on the bucket: without it S3 answers 403 for an image
        that isn't there, and the command fails;
      s3:GetObject, s3:PutObject and s3:AbortMultipartUpload on images/*;
      s3:GetObject, s3:PutObject and s3:DeleteObject on locks/*.

    \b
    The bucket's policy should deny everybody
      an image that is finished without If-None-Match;
      a lock that is written without If-None-Match or If-Match;
      a lock that is deleted without If-Match.
    It must allow CreateMultipartUpload and UploadPart on images/* without a
    condition: only CompleteMultipartUpload has one.

    It exits 0 when --output is the image, also if the upload failed or the lock was lost: the log then says so. It
    exits 1, with one line that says what failed, when the host has no image: runnerd failed, S3 refused or didn't
    answer, no image came in --timeout seconds, or the download failed. A file that was at --output before is then
    untouched. It never builds because S3 gave an error.

    SIGTERM and Ctrl-C end runnerd, abort the upload and release the lock, and the exit code is 143 or 130.
    """
    stop = StopSignals()
    try:
        RunnerSlotImage(
            SlotImageBucket(bucket, region, stop), Runnerd(runnerd, config, stop), output, timeout, stop
        ).get()
    except IHSlotImageError as err:
        LOG.error("%s", err)
        sys.exit(1)
