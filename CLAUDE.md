# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## First Steps

**Your first tool call in this repository MUST be reading .claude/CODING_STANDARD.md.
Do not read any other files, search, or take any actions until you have read it.**
This contains InfraHouse's comprehensive coding standards for Terraform, Python, and general formatting rules.

## Project Overview

**infrahouse-toolkit** is a Python CLI toolkit for AWS infrastructure provisioning, operational tasks, and CI/CD
workflows. It provides 14 CLI tools built with Click, packaged as both a PyPI package and Debian packages.

## Common Commands

```bash
# Setup
make bootstrap                  # Install all deps + editable install + git hooks

# Linting (does NOT modify files, only checks)
make lint                       # Run all linters (yamllint, black, isort, mdformat, reqsort, pylint)

# Formatting (modifies files)
make black                      # Reformat code with black
make isort                      # Reformat imports

# Testing
pytest --cov --cov-report=term-missing -xvvs infrahouse_toolkit           # Full test suite
pytest -xvvs infrahouse_toolkit/cli/ih_ec2/cmd_list/                      # Single test directory
pytest -xvvs infrahouse_toolkit/cli/ih_ec2/cmd_list/ -k "test_my_func"    # Single test

# Build
make dist                       # Build wheel + sdist
make package-standalone         # Build the standalone .deb, the released package, into dist/
make package-smoke-test         # Install dist/*.deb on a clean ubuntu:noble and smoke-test it
make test-runnerd-host          # Set runnerd hosts up in privileged containers, with dist/*.deb (needs Docker)
make package-macos              # Build the macOS arm64 tarball for Homebrew into dist/ (arm64 Mac, pinned uv)
make package-macos-smoke-test   # Unpack dist/*-macos-arm64.tar.gz as Homebrew would and smoke-test it
make homebrew-test              # Run publish-homebrew's scripts against a local tap, gh and the token stubbed
```

The standalone .deb is the released package. CD publishes it, with PyPI, to the release repo
`release-noble.infrahouse.com` (codename `noble`, amd64 and arm64) when a commit bumps the version, and publishes
every `main` push as a candidate version to the testing repo `testing-noble.infrahouse.com` (codename
`noble-testing`). Puppet never downgrades, so a bad release is fixed by releasing a higher version. See
packaging/README.md.

The macOS arm64 tarball, `infrahouse-toolkit-<version>-macos-arm64.tar.gz`, is what the Homebrew formula installs.
It is built from the same interpreter and `requirements.lock` as the standalone .deb, and on a version bump CD attaches
it and its `.sha256` to the GitHub release `v<version>` (`publish-macos`).
Then `publish-homebrew` opens the pull request in `infrahouse/homebrew-tap` that moves the formula to that release,
as the GitHub App `infrahouse-homebrew-tap`, whose key is in KMS; Aleks merges it. `release.yml` creates the release
with `GITHUB_TOKEN`. See packaging/README.md, "How a release reaches the Homebrew formula".

## Architecture

### CLI Structure

All CLI tools use Click and follow the same hierarchical pattern:

```
infrahouse_toolkit/cli/ih_<tool>/
├── __init__.py              # Click group with global options (--debug, --aws-profile, --aws-region)
├── cmd_<subcommand>/
│   └── __init__.py          # Click command implementation
└── cmd_<subcommand2>/
    └── __init__.py
```

**Pattern**: The parent group initializes `ctx.obj` with shared resources (AWS clients, config), and subcommands
access them via `@click.pass_context`. Subcommands are registered with `group.add_command(cmd)` in the group's
`__init__.py`. Nested groups (e.g., `ih-aws autoscaling complete`) are supported.

Entry points are registered in `setup.py` `console_scripts`.

### CLI Tools

| Command | Purpose |
|---------|---------|
| `ih-aws` | AWS helpers (credentials, autoscaling, ECS) |
| `ih-certbot` | Bundled certbot wrapper |
| `ih-ec2` | EC2 instance management; Session Manager shells and tunnels, SSM Run Command |
| `ih-elastic` | Elasticsearch cluster operations |
| `ih-github` | GitHub: runners, CI/CD; the drift pull request; a runnerd host's setup, its token and its slot image |
| `ih-mysql` | MySQL/Percona cluster bootstrap |
| `ih-openvpn` | OpenVPN certificate management |
| `ih-plan` | Terraform plan helpers; `has-changes` says whether a saved plan has changes |
| `ih-puppet` | Puppet client wrapper |
| `ih-registry` | Terraform registry publishing |
| `ih-s3` | S3 utilities |
| `ih-s3-reprepro` | Debian repo management in S3 |
| `ih-secrets` | AWS Secrets Manager access |
| `ih-skeema` | Skeema database schema tool |

### Shared Modules

- `infrahouse_toolkit/cli/lib.py` — Terraform backend parsing, S3 clients, Secrets Manager helpers
- `infrahouse_toolkit/cli/utils.py` — Subprocess execution, S3 mounting, retry logic, dependency checking
- `infrahouse_toolkit/cli/exceptions.py` — Custom `IHCLIError` exception hierarchy
- `infrahouse_toolkit/aws/` — AWS utility classes and their tests
- `infrahouse_toolkit/aws/client_config.py` — `AWSClientConfig`, the retry configuration of `ih-aws`'s clients:
  botocore's `adaptive` mode, `TOTAL_MAX_ATTEMPTS` (10) attempts per call, so a throttled call is retried in the
  client, never by `ResourceDeleter`'s passes or in a `delete()`. The `ih-aws` group calls `apply()` on its session
  (the session's default client config, which overrides `AWS_RETRY_MODE` / `AWS_MAX_ATTEMPTS`): every client created
  from it afterwards inherits it, infrahouse-core's (`session.client(...)`, `get_client(..., session=session)`
  without `role_arn`) included. A session made from other credentials doesn't inherit it: apply it there too
  (`OwnedSecret`'s owner-role session does). Core's `get_session(role_arn=..., session=...)` makes such a session,
  so `ih-aws` passes no `role_arn` with its session. `ih-aws autoscaling scale-in` (core's `ASGInstance` without
  `session=`) and `mark-unhealthy` (the toolkit's `aws/asg_instance.py`, `get_client()` without a session) don't use
  the group's session: their clients keep botocore's default retries. The toolkit's wrappers create clients with
  `client()`: from the session, or, without one, from boto3's default session with the configuration passed
  explicitly. botocore's adaptive rate limiter is per client, not shared between clients
- `infrahouse_toolkit/aws/resource_discovery.py` — behind `ih-aws resources`: finds resources by tags with the
  Resource Groups Tagging API, plus IAM roles and auto scaling groups (`AutoScalingGroupFinder`) searched for
  directly, since the Tagging API misses them; `resource_for_arn()` maps an ARN to its infrahouse-core class. A
  listener's default rule is left out of verified results (it goes with its listener), and so are a VPC's defaults
  (`VPCDefaults`), and security groups come as `SecurityGroupWithLambdaCleanup`, whose plain `delete()` removes
  orphaned Lambda network interfaces. A Cognito user pool (`cognito-idp` `userpool/<id>`) maps to core's
  `CognitoUserPool`. A resource with no class can't be checked: it is kept with `exists` `True` and
  `has_resource_class` `False`, and listed under "Not checked" (it may already be deleted: the Tagging API returns
  resources long gone), never as left.
  `parse_arn()` splits the resource part at its first colon or slash, whichever comes first; one that starts with
  a slash (EMR Serverless: `/applications/<id>`) is read after it, so the type is `applications` and the ID `<id>`.
  An application maps to core's `EMRServerlessApplication`, whose `delete()` stops a `STARTED` one first (a wait of
  up to 120 seconds, a deadline on `time.monotonic()` since core 1.11); a job run (`<id>/jobruns/<id>`) maps to
  nothing, it goes with its application.
  An ECS task definition revision maps to the toolkit's `ECSTaskDefinition`. Its `delete()` goes by the revision's
  status (botocore's `TaskDefinitionStatus`), never by a message: ECS returns the generic `ClientException` for most
  errors and doesn't model `DeleteTaskDefinitions`' failure reasons. It describes the revision, deregisters only an
  `ACTIVE` one (any error raised) and does nothing for one `DELETE_IN_PROGRESS`. A revision listed under `failures`
  counts as deleted only if it is `DELETE_IN_PROGRESS` afterwards; otherwise `IHECSTaskDefinitionDeletionRefused`
  (also core's `IHAWSException`, not a `ClientError`: ECS gives no code) names the failure's reason, and is retried.
  `exists` is `False` for `DELETE_IN_PROGRESS` and for the one not-found error, which ECS doesn't model either:
  `ClientException` with the message `Unable to describe task definition.` (checked live), matched by code and
  message together (`ECS_TASK_DEFINITION_NOT_FOUND_CODE` / `_MESSAGE`). Any other describe error is raised: discovery
  then keeps the revision (`exists` `True`), and `ResourceDeleter` tries `delete()`, which raises it and fails the
  revision, retried by the passes
- `infrahouse_toolkit/aws/resource_listing.py` — `resources list`'s output: a table (the resources without a class
  last, under "Not checked"), JSON (keeps `has_resource_class`) or bare ARNs (lists them too); and `NOT_CHECKED_NOTE`,
  what both commands say of those resources
- `infrahouse_toolkit/aws/vpc_resources.py` — `VPC_RESOURCE_CLASSES`, core's class for each EC2 type of a VPC
  (`vpc`, `subnet`, `route-table`, `internet-gateway`, `elastic-ip` by allocation ID, `vpc-endpoint`,
  `vpc-flow-log`; `InternetGateway.delete()` detaches first). `VPCDefaults` tells apart what goes with the VPC and is
  left out of verified results: the default security group (`GroupName` `default`, a name EC2 reserves), the main
  route table (`Associations[].Main`, it can be tagged) and the default network ACL (`IsDefault`), by those markers,
  never by names or tags. A resource that can't be described is kept
- `infrahouse_toolkit/aws/rds_deletion.py` — `RDS_RESOURCE_CLASSES` for `rds` `db:`, `cluster:` (the toolkit's
  `RDSInstanceWithProtectionCheck` / `RDSClusterWithProtectionCheck`) and `subgrp:` (core's `RDSDBSubnetGroup`,
  whose `IHRDSDBSubnetGroupInUse` is retried). `deleting` is status `deleting`, which the deleter counts as in
  progress; `delete()` raises `IHDeletionProtected` for deletion protection, never turns it off, and deletes no
  cluster member then. An instance in a DB cluster (Aurora) is refused when the cluster is protected: AWS deletes
  a protected cluster's instances. Both delete without a final snapshot
- `infrahouse_toolkit/aws/ebs_volume.py` — `EBSVolume`, what `resource_for_arn()` gives for a volume. `delete()`
  force-detaches a data volume; a root volume (attachment `Device` == the instance's `RootDeviceName`) can't be
  detached: while its instance isn't terminated (`shutting-down` included) it raises `IHRootVolumeInUse` (also
  core's `IHAWSException`) at once, never waiting for the instance: `ResourceDeleter`'s passes retry it within
  `--max-wait`. A volume EC2 deletes itself (`DeleteOnTermination` on a terminated instance, or `deleting`) is waited
  for (`volume_deleted`), never deleted; a released one for `volume_available`. That one wait is bounded by
  `wait_timeout` (default `EBS_WAIT_TIMEOUT`)
- `infrahouse_toolkit/aws/owned_secret.py` — `OwnedSecret`, core's `Secret` as `resource_for_arn()` gives it, with
  the secret's `owner` tag (from the discovered tags) and `force` (`--no-force-secrets` turns it off). `delete()`
  uses `ForceDeleteWithoutRecovery` by default, which also deletes a secret an earlier run scheduled for deletion
  (by its full ARN); without force, a scheduled one is left as it is, and `ResourceDeleter._in_progress` reports
  it as deletion in progress (`OwnedSecret.force` off and `deletion_scheduled`). When the delete fails with
  `AccessDeniedException` whose message says `explicit deny in a resource-based policy` (the infrahouse/secret/aws
  module's policy), it retries once as the owner role, assumed with the `--aws-profile` session's STS client (core's
  `Secret(role_arn=...)` would assume it from the default credential chain instead). Only an IAM role ARN in the
  secret's partition and account is assumed; no owner tag, any other value, or a failed AssumeRole raises
  `IHSecretOwnerRoleError` (also core's `IHAWSException`), naming the role. The owner role's own
  `AccessDeniedException` is raised as `IHSecretOwnerRoleDenied`, which still is that `ClientError`, chained
- `infrahouse_toolkit/aws/resource_deletion.py` — behind `ih-aws resources delete`: `DeletionPlan` sorts resources by
  `DELETE_ORDER`, the one rank table, keyed on (service, resource type) as `parse_arn()` gives them (a type it doesn't
  name gets `DEFAULT_DELETE_RANK`): give a newly mapped type its rank there. `ResourceDeleter` deletes in that order, in
  passes: it waits for terminated instances (its own and those of deleted auto scaling groups) before going past
  `EC2_INSTANCE_RANK` (a group's instances only once its delete succeeded or is in progress), retries failures with
  `PASS_DELAYS` backoff while anything has failed, until `--max-wait` is used up (the only bound on retries). A resource
  whose `delete()` returned isn't retried; one that no longer `exists`, or an auto scaling group / CloudFront
  distribution already being deleted (or an unforced secret already scheduled for deletion), isn't deleted.
  `DeletionPlan` takes every discovered resource: one found gone (`exists` `False`) is `GONE` from the start, one with
  no class `NOT_CHECKED` (counted and listed under its own heading, exit code unaffected); neither is asked about,
  shown in the dry run's numbered order, or deleted.
  `ClientError`, `BotoCoreError` (e.g. `WaiterError`), `IHAWSException` and `TimeoutError` fail one resource, never the
  run; an error in the deleter's own lookups fails that lookup for the pass. An RDS instance or cluster being deleted
  is in progress. `FailureTriage` tells a failure no pass can fix: the errors in `PERMANENT_ERROR_TYPES` /
  `PERMANENT_ERROR_CODES` (by service; the one documented list: add to it only when sure; core's
  `IHCognitoUserPoolDeletionProtected` is there; core's `IHVPCEndpointDeletionRefused` and the toolkit's
  `IHECSTaskDefinitionDeletionRefused` aren't: a later pass may get past them), or an
  `IHSecurityGroupInUse` whose interfaces belong to an RDS instance (`RDSNetworkInterface`; the instances in the group
  are looked up) or to an EC2 instance as its primary interface (`DeviceIndex` 0; an ECS task's secondary interface,
  or an interface the run deletes itself, never counts), that the run doesn't delete and isn't being deleted. It sets
  `permanent_reason`: reported at once and in the summary, not retried; the run ends when nothing retryable is left.
  Anything else, or a failed lookup, is retried. Its `sleep` / `monotonic` are module-level (patched in tests) or
  injected. The command exits 1 when any resource ends failed
- `infrahouse_toolkit/aws/ssm_session.py` — `SSMSession`, behind `ih-ec2 ssm` and `tunnel`: `StartSession`, then AWS's
  `session-manager-plugin` run as `awscli/customizations/sessionmanager.py` runs it: its arguments in that order
  (response, region, `StartSession`, profile, request, endpoint URL), the response in `AWS_SSM_START_SESSION_RESPONSE`
  for plugins newer than 1.2.497.0, `SIGINT`/`SIGQUIT`/`SIGTSTP` ignored while the plugin runs (Ctrl-C is the remote
  shell's), and `TerminateSession` when the plugin can't start. Unlike the AWS CLI, the plugin is found and its
  version read before `StartSession`, so a missing plugin starts no session. The plugin reads credentials itself
  (AWS SDK for Go) from the profile it gets: `--aws-profile`, or empty for the default chain; an SSO profile's from
  `~/.aws/sso/cache`. The `ih-ec2` group's `ctx.obj` carries `aws_session` and `aws_profile` for these commands
- `infrahouse_toolkit/aws/remote_command.py` — `RemoteCommand`, behind `ih-ec2 exec`: core's
  `EC2Instance.execute_command()` (`AWS-RunShellScript`) with `send_timeout` 600 and `--timeout` as `execution_timeout`,
  1 to 3600: core sends no `executionTimeout`, so the document's 3600 seconds stop the command on the instance. Core's
  waits are deadlines on `time.monotonic()` since core 1.11: the `SIGALRM` alarm of earlier
  versions was lost when it fired during an AWS call (infrahouse-core#189). Core's `TimeoutError` becomes
  `IHRemoteCommandTimeout`, which says the command isn't stopped and ends with core's message (which wait ran out; the
  command ID once SSM accepted it); core's plain `RuntimeError` (a terminated or shutting-down instance; its subclasses
  are bugs and propagate), `ClientError` and other `BotoCoreError`s become `IHRemoteCommandNoResult`, naming the
  instance; a negative `ResponseCode` raises `IHRemoteCommandNoExitCode` when `CommandResult.exit_code` is read. All
  three are `IHRemoteCommandError`, on which `exec` exits 255. Core logs a command's output itself; `CoreLogFilter`
  drops those records (`STDOUT:\n%s`, `STDERR:\n%s`) while it runs, since `exec` prints it, and, without `--debug`
  (`RemoteCommand(debug=False)`), core's `Invocation not yet available. Retrying.` warning, expected right after
  `SendCommand`; it matches the format strings, never the rendered text. `setup_logging()` sends INFO to stdout, which
  is the command's: without `--debug`, `exec` sets the root logger to WARNING, so core's `Instance is not ready yet`
  retry warnings and every error still reach stderr while no INFO is logged
- `infrahouse_toolkit/terraform/saved_plan.py` — `SavedPlan`, behind `ih-plan has-changes`, which prints `true` or
  `false` and nothing else on stdout: `terraform show -json -no-color` of a plan file, of which it reads only
  `applyable` (Terraform 1.8 and later write it). It runs in the current directory, which must be the one
  `terraform plan` made the plan in, initialized: `terraform show` needs its providers. It needs none of `ih-plan`'s
  group options. It runs `terraform` from `PATH`, or, when setup-terraform's wrapper is installed
  (`TERRAFORM_CLI_PATH` is set, which setup-terraform exports only then), `$TERRAFORM_CLI_PATH/terraform-bin`: the
  wrapper stores what terraform prints as step outputs. `TERRAFORM_CLI_PATH` without an executable `terraform-bin`
  raises `IHPlanError` and runs nothing, since `terraform` is then likely the wrapper. The plan's JSON reaches no
  output, log or error: a failure shows terraform's stderr, never its stdout, and a decoding error is raised
  `from None` (`JSONDecodeError.doc` holds the text). No `applyable`, or one that isn't a bool, raises `IHPlanError`,
  which the command turns into exit 1. A workflow assigns its output to a variable before writing
  `$GITHUB_OUTPUT`: in `echo "drift=$(ih-plan has-changes tf.plan)"`, `bash -e` ignores the failure
- `infrahouse_toolkit/github_runner/` — `RunnerRegistration`, behind `ih-github runner register`: runs the actions
  runner's `config.sh` with a registration token delivered over SSM (infrahouse-core's `RegistrationTokenReceiver`),
  from a Secrets Manager secret (deleted after a successful registration), or from the GitHub API. The token goes to
  `config.sh` only in `ACTIONS_RUNNER_INPUT_TOKEN`, never in argv or logs; SIGTERM unwinds the registration
- `infrahouse_toolkit/github_runner/health_check.py` — `RunnerHealthCheck`, behind `ih-github runner check-health`
  (SEC-121), which root's cron runs on every runner host. Marking a host unhealthy ends its job, so `decision` marks
  one only if `actions-runner` isn't active (first, whatever else is true), or if the disk is over the threshold and
  no job runs (`pgrep` finds no `Runner.Worker`). A busy host is left alone, and over the critical threshold its drain
  is started: `gha-drain.service` (`DRAIN_UNIT`), a contract with puppet-code, which ships the unit. The check never
  stops, restarts or signals the runner: a stop cancels the job. An error never ends a job: a `pgrep` that fails means
  busy, and a `systemctl is-active` that fails (any exit code but 0, 3 and 4) gets only an idle host marked, not a busy
  one, and none on a machine without `systemctl`: in a container `pgrep` doesn't see the host's job. `Syslog` writes
  one line per run, tagged `gha-check-health`, before the action, and a second one if the action fails. A healthy run
  prints nothing, since cron mails what it prints: a reading that failed is then only in syslog
- `infrahouse_toolkit/github_runner/slot_image/` — `RunnerSlotImage`, behind `ih-github runner-slot-image` (SEC-94):
  gets a runnerd host the image it makes its VMs from. A pool's hosts share it through the bucket of
  terraform-aws-actions-runner's `runnerd_bucket.tf`: `images/<ID>.qcow2`, and core's S3 lock at `locks/<ID>`
  (`S3Bucket.lock()`, core 1.16), which picks the host that builds. Each try looks for the image (`HeadObject`),
  downloads it without the lock, or asks for the lock once (`timeout=0`), looks again and builds; a host without the
  lock tries again every 2 seconds, and begins no look, no request for the lock and no build once `--timeout` is over; a
  lock that came too late is released. What counts is this host's image: once it is built, a refused (412) or failed
  upload, a lost lock and a failed release are log lines and exit 0. S3's error never makes a host build: a refusal ends
  the run; a failure of S3's own, a missing answer or one that can't be read (`IHSlotImageBucketUnanswered`) does after 3
  tries in a row; a 409 (`IHSlotImageBucketConflict`) is tried again until `--timeout`, and 3 times for a transfer.
  `SlotImageBucket.lock()` turns core's errors into these: before the block they are raised, after it they are warnings
  - The role needs `s3:ListBucket` on the bucket (without it S3 answers 403 for what isn't there);
    `s3:GetObject`, `s3:PutObject` and `s3:AbortMultipartUpload` on `images/*`; `s3:GetObject`, `s3:PutObject` and
    `s3:DeleteObject` on `locks/*`. The bucket's policy denies everybody an image that is finished without
    `If-None-Match`, a lock written without `If-None-Match` or `If-Match`, and one deleted without `If-Match`. It must
    let `CreateMultipartUpload` and `UploadPart` through without a condition: only `CompleteMultipartUpload` has one
  - The upload sends its own parts, since boto3's `upload_file` takes no `IfNoneMatch`, with the SHA-256 in the
    metadata. Nobody can replace a published image, so `BuiltImage.read()` reads each part in full and fails on an early
    end of the file. Parts, up and down, go through a client of their own (`S3Clients.transfers`): urllib3 takes
    `connect_timeout` as the limit of each write of a request's body too, so with a short one a part that stands still
    for a moment on a slow uplink fails. Both clients are made by the run's first request, before any other thread runs:
    a boto3 session isn't thread-safe
  - Of S3's answers a message has the HTTP status and a one-word error code, never text (`S3Failure`). `LockLog` filters
    core's lock logger while the lock is held: core logs the `repr()` of S3's errors and quotes the lock's content, and
    logs a loss as an error. It goes by core's format strings, and a test fails if core changes them. `LibraryLog` turns
    boto3's, botocore's, s3transfer's and urllib3's loggers off during the run: they quote S3 in tracebacks at DEBUG and
    in warnings, so `--debug` adds nothing of theirs
  - An answer that botocore can't parse comes out of a call as a `ValueError`, `KeyError`, `TypeError` or
    `ResponseParserError` with S3's text (`ANSWER_ERRORS`). Every call to S3 is in a `_reading()` block, which turns them
    into `IHSlotImageAnswerError`: a new call needs one too
  - `StopSignals`: SIGTERM and SIGINT only set an attribute, and the work calls `check()` between its steps, so an
    upload's ID and a taken lock are never lost to an exception from a handler. Python runs the handler in the main
    thread only, and a signal that another thread got, or that came just before a wait began, doesn't end that wait. So
    the main thread never waits without an end: `run()` does the work in another thread and wakes up every `TICK`. Both
    transfers go through it, since s3transfer and a pool of threads wait without one. `check()` raises `SystemExit`,
    which botocore doesn't retry as it does an `Exception` from a part's body. s3transfer is the opposite: its callback,
    and the hook on its requests, raise an `Exception`. The hooks are on botocore's `request-created`, which comes
    before each HTTP request, a retry too; `before-call` comes once per call. The abort has none, and neither has core's
    lock: when the answer to its write is lost, core must look whether the lock is its own, or nobody releases it
  - `StagedFile` publishes and removes its file only while the path is still that file's, as runnerd's `StagedImage`
    does. `Runnerd` runs `/usr/bin/python3` in its own session with an environment made from scratch, and ends it with
    SIGINT (runnerd then removes its unfinished file; SIGTERM kills it at once), then SIGKILL
  - A run that is killed leaves its `.download` file, runnerd, which goes on, and its lock until the lease is over. No
    later run cleans up, since another one may still write the file: the command's page says what to do. An object
    without a SHA-256, or with a wrong one, fails every host until somebody deletes it: no host can
    (`SlotImageBucket.WAY_OUT`, the end of both messages)
  - Tests (`slot_image/tests/`): `fake_s3.py`, an HTTP server on localhost with the bucket's policy, faults and a clock
    the test moves, so that several processes share one bucket; `fake_runnerd.py`; `Host.run()` in the test's process,
    `Host.start()` in its own; `test_wait.py` puts a clock of its own in the place of the command's
- `infrahouse_toolkit/github_runner/runnerd_host/` — `RunnerdHost`, behind `ih-github runnerd-host` (SEC-94): makes a
  runnerd host's slots, unless its image came with them, and starts runnerd. The command's page has what it finds and
  does, the settings (puppet-code writes them) and the files. `_look()` decides, `_plan()` lists the steps,
  `HostSteps` has them
  - Three rules hold everywhere. A look that fails is an `IHRunnerdHostError`, never "not there": `SystemdUnit` and
    `Multipass` take only the whole output that they expect, and `HostFiles.exists()` raises what the system can't tell.
    Nothing restarts, reloads or stops runnerd's unit, the rules' unit or multipassd. runnerd is started in one place,
    `HostSteps._start()`, which looks for the slots itself, looks for the drain's marker after that and after an unmask,
    and starts with `--job-mode=fail`: a start that waits for a stop's end would skip the look
  - A `Step` goes by what it makes: `is_made` is asked before it and after it. One that leaves nothing to see (the
    names' check) writes a record of what it holds for. Never take a marker for what a step makes.
    `/var/lib/runnerd-host` says that the clone is the host's own: without it, a clone and a missing slot are an image
    that was built wrong, and refused
  - `StartRecord`, `/var/lib/runnerd-host.start`, is on the disk before the start is asked for, so it holds however the
    run ends then. systemd alone doesn't tell: a unit that started, wasn't enabled and has stopped looks new. After it,
    or an enabled unit, the plan is the start alone (`HostState.STARTED`): no slot, config or unit file is written
    again. It never stands for the slots. Its contents: `ASKED`, and the unit's enabling is still to come; `DONE`; and
    `SEEN`, of a start that a run has only found. Without `ASKED`, a runnerd that is up and disabled is somebody else's,
    and left alone. Every look at runnerd's unit goes through `RunnerdUnit`, which writes `SEEN` down if systemd says
    that runnerd has run (`UnitLook.has_run`) and nothing is written yet; a unit that is only masked or enabled isn't
    that. So a look can write this one file, on a host that is refused too, and before the settings are checked
  - Once runnerd has started, its slots are those of `runnerd.json` (`RunnerdConfigs.slots`), and never the settings',
    which may ask for others by then. Before that the settings decide. The last step's look, and the slots' step, always
    go by the config, which the run has just written on a host where runnerd is new. A config that doesn't say it is an
    `IHRunnerdHostUnknown`
  - A signal ends the command that is under way, and no other one runs, at the start too. `HostFiles` checks the signal
    and the step's time before each file, and before a file gets its name; it never waits for a named pipe
  - `HostSettings.check()` comes after the look, since what the host is decides which keys it needs: so one message
    names all that are wrong, after the reason of a look that failed. `check_for_look()` has the three that the look
    itself needs. Nothing else reads a setting before
  - `rules.py` has what the values may be: the forms of the pinned runnerd (`SlotContents`, `Config`) for all that goes
    into its configs, and the patterns of `cli/ih_github/params.py` for what becomes an option of the toolkit's own
    commands (a test compares them). What it lets through, neither may refuse later, when the host is set up halfway.
    So a later runnerd with other forms, or another key of a repository, needs a change here. An unknown key of the
    settings themselves is ignored
  - A new step needs a limit, and the page's longest run, which a test adds up, changes with it. The launch hook ends a
    host after 1800 seconds
  - `HostCommands` runs everything: full path, no shell, an environment of its own, pipes (the Multipass snap reads
    nothing from a file, and what it writes to one is lost), a session that is ended with SIGTERM, then SIGKILL. The
    commands inherit the lock's descriptor, so what a killed run leaves keeps other runs out. `TerminalText` is what a
    command printed as a terminal would end up showing it, in ASCII, in bounded memory
  - The slot image's step runs `ih-github runner-slot-image` as a command, so there is one implementation of it
  - dpkg must never be cut off: every `apt-get` on the host refuses to work after that, Puppet's too. It dies as soon as
    its `apt-get` does, although it is in a session of its own. So a command that has a dpkg at work gets an `Ending`:
    SIGINT to `apt-get` alone, on which it lets its dpkg finish, and a minute before SIGTERM; `dpkg` itself would die of
    SIGINT, and is only waited for. If one was cut off all the same, the packages' step finishes it. Its look goes by
    dpkg's journal too, since dpkg still works when the packages count as installed; `apt-get check` tells a dpkg that
    was cut off from one that is at work
  - Tests: `runnerd_host/tests/` with `FakeHost`, the decision as a table that has to have every combination; and
    `tests/runnerd_host/`, containers with systemd and the package from `dist/` (`make test-runnerd-host`,
    packaging/README.md, "Container tests")
- `infrahouse_toolkit/config_drift/` — `ConfigDriftPullRequest`, behind `ih-github config-drift-pr` (IH-215): opens
  an environment's drift pull request, or pushes an empty commit to the open one, as the GitHub App
  `infrahouse-config-drift`, so that CI plans it (GitHub starts no workflow for what a job's `GITHUB_TOKEN` pushes).
  The token comes from core's `GitHubAppTokenSource` and `KMSSigner` (the region is the alias ARN's), for the
  repository only, with `contents`, `issues` and `pull_requests` write. The rest goes through GitHub's REST API with
  PyGithub, with no checkout: a commit with its parent's tree and no author or committer (GitHub makes it the App's
  bot's), the ref, the pull request, its label. An open pull request counts only if its head repository is this one,
  not a fork; then the commit goes on its branch as a fast forward. Otherwise the commit goes on `--sha`, the branch
  (`--branch` must be `config-drift/<name>`) is moved to it by force, and a pull request into `main` opens with the
  label `config-drift`, which is checked before anything is pushed: github-control creates it. `DriftCheck` holds the
  inputs and the run's URL. The token is in no output, log (PyGithub masks `Authorization` in its DEBUG log),
  environment variable, argument, file or URL. Tests: `FakeGitHub` (`config_drift/tests/conftest.py`), GitHub's API
  for one repository in memory through `responses`, with a fake token source; it patches out PyGithub's one-second
  wait between writes
- `infrahouse_toolkit/cli/ih_github/cmd_runner_app_token/` — `RunnerAppToken`, behind `ih-github runner-app-token`
  (SEC-94), for runnerd's `token_command`: the command prints the token of the runner App's installation in `--org`,
  and nothing else. `mint()` gets it from core's `GitHubAppTokenSource` and `KMSSigner` (`--kms-key-arn` is a key's
  ARN or an alias's; the region is the ARN's, and `AWSPartitionARN` in `params.py` refuses one that botocore's
  `EndpointResolver.get_partition_for_region()` doesn't put in `aws`, such as `cn-north-1`: it loads botocore's data
  with `create_loader()` and makes no session, so it reads no AWS profile or config, and an error botocore raises
  while it loads the data is one line and exit 1), with `organization_self_hosted_runners: write` only and no
  repositories, so PyGithub makes the exchange. An AWS profile or config that botocore can't use fails when
  `KMSSigner` makes its client, inside `mint()`, as one line. `setup_logging()` sends INFO to stdout, which is
  the token's, and at DEBUG PyGithub logs GitHub's answer, the token in it, and botocore logs KMS's. So `mint()`, and
  the region's lookup, which botocore logs at DEBUG, run in a `NoLogging` block (`cli/ih_github/silence.py`,
  `logging.disable(CRITICAL)`): no logger makes a record, whatever its own level or handlers (a child logger at
  DEBUG; the stderr handler that PyGithub up to 2.10 gives the `github` logger), and `--debug` adds nothing. A failure
  is an `IHRunnerAppTokenError` (`cli/ih_github/exceptions.py`: JWT not signed, App not installed, token not granted,
  token unusable), which the command turns into one line on stderr, all of stderr, and exit 1. The message is made of
  the inputs and GitHub's HTTP status, a KMS error code in `KMS_ERROR_CODES` or an error's class name, never of text
  from GitHub's or AWS's answers; the error under it isn't chained (`from None`), since PyGithub's holds GitHub's
  answer. Core's plain `RuntimeError` is the missing installation; its other subclasses propagate. An answer that
  isn't what GitHub's API documents, in its body, status or headers (`MALFORMED_ANSWER_ERRORS`, caught around the one
  call of the token source: PyGithub's `assert`s, its `AttributeError` on a refusal that isn't a JSON object, a
  `ValueError` or `OverflowError` on a rate-limit or `Link` header, a `RecursionError` on 202 after 202) and a token
  that isn't a string of visible ASCII characters are both "unusable": PyGithub gives `None` for an answer without a
  token. Tests (`cli/ih_github/tests/`): click's runner with the real `setup_logging()`, the answers' loggers at DEBUG
  themselves and a handler on `github`; a stubbed token source that logs as the libraries can; core's own against a
  fake of GitHub's App API; runs in a process of its own; and control tests that patch the silence out and show the
  leak

### Key Dependencies

- **Click** — CLI framework
- **boto3/botocore** — AWS SDK
- **infrahouse-core** — InfraHouse shared library (logging via `setup_logging()`, AWS helpers)
- **PyGithub** — GitHub API
- **elasticsearch** — Elasticsearch client

## Configuration

- **Black**: line-length = 120 (configured in `pyproject.toml`)
- **isort**: profile = "black" (configured in `pyproject.toml`)
- **pylint**: configured via `.pylintrc`
- **Version**: managed by `bump2version` across `setup.py` and `infrahouse_toolkit/__init__.py`

## Adding a New CLI Tool

1. Create `infrahouse_toolkit/cli/ih_<name>/__init__.py` with a `@click.group()` function
2. Create subcommand directories `cmd_<action>/__init__.py` with `@click.command()` functions
3. Register subcommands via `group.add_command(cmd)` in the group's `__init__.py`
4. Add entry point to `console_scripts` in `setup.py`
5. Add any new dependencies to `requirements.txt` (pinned with `~=` to major version)
