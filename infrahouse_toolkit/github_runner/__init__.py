"""
Self-hosted GitHub Actions runners: registering a runner with GitHub.

:class:`~infrahouse_toolkit.github_runner.registration.RunnerRegistration` runs the actions runner's ``config.sh``
with a registration token from one of three places: the token delivered over SSM, a Secrets Manager secret, or the
GitHub API. ``ih-github runner register`` is its command line.
"""
