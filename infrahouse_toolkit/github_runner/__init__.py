"""
Self-hosted GitHub Actions runners: registering a runner with GitHub, checking the health of its host, and getting a
runnerd host the image that it makes its VMs from.

:class:`~infrahouse_toolkit.github_runner.registration.RunnerRegistration` runs the actions runner's ``config.sh``
with a registration token from one of three places: the token delivered over SSM, a Secrets Manager secret, or the
GitHub API. ``ih-github runner register`` is its command line.

:class:`~infrahouse_toolkit.github_runner.health_check.RunnerHealthCheck` replaces a host whose runner stopped or whose
disk is full, without ending a running job. ``ih-github runner check-health`` is its command line.

:mod:`infrahouse_toolkit.github_runner.slot_image` gets a runnerd host its slot image, from the pool's S3 bucket or from
a build. ``ih-github runner-slot-image`` is its command line.
"""
