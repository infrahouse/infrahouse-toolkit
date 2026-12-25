"""
The slot image of a runnerd host: the disk of a built VM ("slot") that the host makes its VMs from.

Every host of a pool needs the same image. Building it takes minutes, and downloading it seconds. So the pool's hosts
share it through an S3 bucket: one of them builds it and uploads it, and the others wait and download. A lock in the
bucket picks the one that builds. Any host can disappear at any moment, the one that builds too: its lock then ends
with its lease, and one of those that wait builds.

:class:`~infrahouse_toolkit.github_runner.slot_image.runner_slot_image.RunnerSlotImage` gets a host its image, with:

* :class:`~infrahouse_toolkit.github_runner.slot_image.runnerd.Runnerd`: runnerd, which names the image and builds it;
* :class:`~infrahouse_toolkit.github_runner.slot_image.bucket.SlotImageBucket`: the images and the locks in the bucket;
* :class:`~infrahouse_toolkit.github_runner.slot_image.staged_file.StagedFile`: a download, until it is whole;
* :class:`~infrahouse_toolkit.github_runner.slot_image.stop.StopSignals`: SIGTERM and Ctrl-C.

``ih-github runner-slot-image`` is its command line.
"""
