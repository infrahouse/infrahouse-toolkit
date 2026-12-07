"""
Configuration drift: the pull request that reconciles a Terraform environment with its configuration.

:class:`~infrahouse_toolkit.config_drift.pull_request.ConfigDriftPullRequest` opens the drift pull request of an
environment, or pushes a new commit to the open one, as the GitHub App ``infrahouse-config-drift``, through GitHub's
REST API. ``ih-github config-drift-pr`` is its command line.
"""
