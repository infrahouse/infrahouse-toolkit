==================
InfraHouse Toolkit
==================


.. image:: https://img.shields.io/pypi/v/infrahouse_toolkit.svg
        :target: https://pypi.python.org/pypi/infrahouse_toolkit

.. image:: https://readthedocs.org/projects/infrahouse-toolkit/badge/?version=latest
        :target: https://infrahouse-toolkit.readthedocs.io/en/latest/?version=latest
        :alt: Documentation Status

.. image:: https://app.codacy.com/project/badge/Grade/26f8863a19434e3fb578bfa254328e9d
    :target: https://app.codacy.com/gh/infrahouse/infrahouse-toolkit/dashboard?utm_source=gh&utm_medium=referral&utm_content=&utm_campaign=Badge_grade

A collection of tools for building infrastructure.


* Free software: Apache Software License 2.0
* Documentation: https://infrahouse-toolkit.readthedocs.io.
    - `Usage examples <https://infrahouse-toolkit.readthedocs.io/en/latest/readme.html#infrahouse-toolkit>`_
    - `Installation <https://infrahouse-toolkit.readthedocs.io/en/latest/installation.html>`_
    - `Code documentation <https://infrahouse-toolkit.readthedocs.io/en/latest/modules.html>`_
    - `Contributing <https://infrahouse-toolkit.readthedocs.io/en/latest/contributing.html>`_

.. contents:: List of tools


``ih-aws``: AWS helpers
-----------------------

The command group to work with AWS services.

``ih-aws credentials``: retrieve temporary AWS credentials
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``ih-aws credentials`` authenticates a user in `AWS IAM Identity Center <https://aws.amazon.com/iam/identity-center/>`_
and prints acquired AWS credentials. It is useful when you have configured IAM roles in ~/.aws/config
and boto3 gets short-lived access key.
The command prints the credentials in a format that you can copy&paste for different scenarios.

.. code-block:: bash

    $ ih-aws credentials
    AWS_ACCESS_KEY_ID=ASIA***************A
    AWS_SECRET_ACCESS_KEY=ILA***********************************GR
    AWS_DEFAULT_REGION=us-west-1
    AWS_SESSION_TOKEN=IQoJb*************************************A==


With a ``-e`` option, the tool adds the ``export`` keyword in case you want a child process to have access to the credentials

.. code-block:: bash

    $ ih-aws credentials -e
    export AWS_ACCESS_KEY_ID=ASIA***************A
    export AWS_SECRET_ACCESS_KEY=ILA***********************************GR
    export AWS_DEFAULT_REGION=us-west-1
    export AWS_SESSION_TOKEN=IQoJb*************************************A==

If you want to pass the AWS credentials to a docker, the ``--docker`` option will generate a command line options to
the ``docker`` command.

.. code-block:: bash

    $ docker run $(ih-aws credentials --docker) amazon/aws-cli \
        sts get-caller-identity
    {
        "UserId": "AROAXFXZRL24IKXUK6SPX:aleks",
        "Account": "493370826424",
        "Arn": "arn:aws:sts::493370826424:assumed-role/AWSReservedSSO_AWSAdministratorAccess_a84a03e62f490b50/aleks"
    }

``ih-aws credentials`` reads ``~/.aws/config`` and can accept a profile from it.

For example, if the config file looks like this

.. code-block:: ini

    ### InfraHouse profiles
    [default]
    sso_session = infrahouse
    sso_account_id = 493370826424
    sso_role_name = AWSAdministratorAccess
    region = us-west-1
    output = json

    [profile AWSAdministratorAccess-493370826424]
    sso_session = infrahouse
    sso_account_id = 493370826424
    sso_role_name = AWSAdministratorAccess
    region = us-west-1
    output = json

    [profile infrahouse-admin-cicd]
    sso_session = infrahouse
    sso_account_id = 303467602807
    sso_role_name = AWSAdministratorAccess
    region = us-west-1
    output = json

then you can get credentials for a specific profile.

.. code-block:: bash

    $ docker run $(ih-aws --aws-profile infrahouse-admin-cicd credentials --docker) \
        amazon/aws-cli sts get-caller-identity
    {
        "UserId": "AROAUNKAUEN3ZL5YKTQ5Z:aleks",
        "Account": "303467602807",
        "Arn": "arn:aws:sts::303467602807:assumed-role/AWSReservedSSO_AWSAdministratorAccess_422821c726d81c14/aleks"
    }

``ih-aws resources``: discover and manage AWS resources by tags
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``ih-aws resources`` finds AWS resources by tag key/value pairs using the
`Resource Groups Tagging API <https://docs.aws.amazon.com/resourcegroupstagging/latest/APIReference/overview.html>`_.
The Tagging API doesn't return auto scaling groups and sometimes misses IAM roles, so those are also searched for
with the Auto Scaling and IAM APIs. A load balancer listener's default rule is not listed (unless ``--no-verify`` is
given): AWS deletes it with its listener, never on its own. Nor are a VPC's default security group, main route table
and default network ACL, told apart by EC2's own markers (the group's name ``default``, the main association, the
ACL's ``IsDefault``), not by their tags: EC2 deletes them with their VPC.

``ih-aws resources list``: list tagged resources
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. code-block:: bash

    $ ih-aws resources list --help
    Usage: ih-aws resources list [OPTIONS]

      List AWS resources matching the given tag filters.

      Auto scaling groups are found with the Auto Scaling API, since the Resource
      Groups Tagging API doesn't return them.  Unless --no-verify is given, a load
      balancer listener's default rule isn't listed: it is deleted with its
      listener.  Nor are a VPC's default security group, main route table and
      default network ACL: they are deleted with the VPC.

      A resource of a type the command has no class for can't be checked: the table
      lists it last, under "Not checked", since it may already be deleted (the
      Resource Groups Tagging API keeps returning some resources after they are
      gone).  JSON marks it with "has_resource_class": false; the bare ARN list
      includes it.

    Options:
      -t, --tag TEXT                  Tag filter as key=value or just key (any
                                      value).  May be repeated; multiple tags use
                                      AND logic.
      --service TEXT                  Shorthand for --tag service=VALUE.
      --environment TEXT              Shorthand for --tag environment=VALUE.
      -o, --output [table|json|arns]  Output format.  [default: table]
      --no-verify                     Skip per-resource existence checks (faster,
                                      may show stale entries).
      --no-tags                       Hide tags column in table output.
      --help                          Show this message and exit.

Find all resources created by a specific Terraform module:

.. code-block:: bash

    $ ih-aws --aws-profile infrahouse-admin-cicd resources list \
        -t created_by=infrahouse/terraform-aws-ecs --no-verify
    +---------------------+-------------------------------------------+---------------------------------------------+
    | Service/Type        | ARN                                       | Tags                                        |
    +=====================+===========================================+=============================================+
    | ecs/task-definition | arn:aws:ecs:us-west-2:303467602807:task-  | {                                            |
    |                     | definition/test-terraform-aws-ecs-cw-     |     "created_by": "infrahouse/terraform-     |
    |                     | agent-daemon:1                            |     aws-ecs",                                |
    |                     |                                           |     "environment": "development",            |
    |                     |                                           |     "service": "test-terraform-aws-ecs"      |
    |                     |                                           | }                                            |
    +---------------------+-------------------------------------------+---------------------------------------------+
    | iam/role            | arn:aws:iam::303467602807:role/task-      | {                                            |
    |                     | 20251202052012326100000001                |     "created_by": "infrahouse/terraform-     |
    |                     |                                           |     aws-ecs"                                 |
    |                     |                                           | }                                            |
    +---------------------+-------------------------------------------+---------------------------------------------+

Multiple tag filters use AND logic. Use ``--no-tags`` for a compact view or ``-o json``/``-o arns``
for machine-readable output.

``ih-aws resources delete``: delete tagged resources
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. code-block:: bash

    $ ih-aws resources delete --help
    Usage: ih-aws resources delete [OPTIONS]

      Delete AWS resources matching the given tag filters.

      Resources are deleted in dependency order, dependents first: auto scaling
      groups (force-deleted, with their instances), ECS services and clusters, EC2
      instances, Lambda functions, EMR Serverless applications, RDS clusters and
      instances, listener rules and listeners, load balancers, target groups, EFS
      file systems, VPC endpoints and flow logs, NAT gateways, network interfaces,
      volumes, security group rules and security groups, DB subnet groups, elastic
      IPs, internet gateways, subnets, route tables, VPCs, launch templates and key
      pairs, Cognito user pools (with their domains), then IAM and everything else,
      KMS keys last.  Before going on past the instances, the command waits for the
      instances it terminated to reach the terminated state: until then they hold
      their volumes, network interfaces and security groups.

      What fails is retried in further passes, 15, 30, then every 60 seconds, until
      nothing is left to retry or --max-wait is used up: raise --max-wait to outwait
      a slow dependency, such as the network interfaces of a deleted Lambda function
      or an RDS instance being deleted.  A resource that is already gone, or already
      being deleted, isn't deleted again.  A failure that waiting can't fix isn't
      retried: it is reported at once, with the reason, and the run ends when
      nothing else is left to retry.  Those are a VPC's default security group
      (CannotDelete), deletion protection, a secret whose owner role can't be
      assumed or is denied the delete too, and a security group that an RDS
      instance, or an EC2 instance by its primary network interface, holds when the
      run doesn't delete it and it isn't being deleted.  So is a Cognito user pool
      with deletion protection active: the command never turns it off.  Any other
      failure is retried.  The run ends with the resources left and the last error
      for each.  A throttled AWS call ("Rate exceeded") is retried by the AWS client
      itself, with backoff, up to 10 attempts in all (botocore's adaptive retry
      mode), before it fails a resource.

      By default the command asks about each resource, in deletion order, before
      deleting any; q quits without deleting anything.  Use --yes to skip prompts or
      --dry-run to show the order without deleting.

      A resource found by its tags that AWS no longer has is counted as already
      gone.  A resource of a type the command has no class for can be neither
      checked nor deleted: it is listed at the end, under "Not checked", and may
      already be deleted, since the Resource Groups Tagging API keeps returning some
      resources after they are gone.

      Auto scaling groups are found with the Auto Scaling API, since the Resource
      Groups Tagging API doesn't return them.  A load balancer listener's default
      rule isn't listed: it is deleted with its listener. Nor are a VPC's default
      security group, main route table and default network ACL: they are deleted
      with the VPC.  An internet gateway is detached before it is deleted.  RDS
      instances and clusters are deleted without a final snapshot; one with deletion
      protection on fails, and the protection is left on.  So does an Aurora
      instance whose cluster has deletion protection on. A security group that
      orphaned Lambda network interfaces keep in use is deleted after removing them;
      if it is still in use, the error names the network interfaces and the security
      groups that hold it.  A data volume is force-detached; a root volume can't be:
      it fails until its instance is terminated, and is retried within --max-wait
      while the instance is shutting down.  A volume that EC2 deletes with its
      instance (DeleteOnTermination) isn't deleted again.  A started EMR Serverless
      application is stopped, and waited for up to 120 seconds, before it is
      deleted; one still being created, starting or stopping fails, and is retried
      within --max-wait.  KMS keys are scheduled for deletion, with a 7-day waiting
      period.

      Secrets are deleted without a recovery window, also those an earlier run
      scheduled for deletion (see --no-force-secrets).  When a secret's own resource
      policy denies the delete (the infrahouse/secret/aws module's policy denies
      account admins), the delete is retried once as the role in the secret's owner
      tag, assumed with the --aws-profile credentials.  Only an IAM role in the
      secret's own account is assumed; if there is none, or it can't be assumed, the
      secret fails with a message naming the role.

      Exit status: 1 if a resource's deletion failed, or if discovery failed; 0
      otherwise.  Resources declined at the prompt, resources already being deleted,
      resources not checked (no resource class) and quitting with q don't make it 1.

    Options:
      -t, --tag TEXT                  Tag filter as key=value or just key (any
                                      value).  May be repeated; multiple tags use
                                      AND logic.
      --service TEXT                  Shorthand for --tag service=VALUE.
      --environment TEXT              Shorthand for --tag environment=VALUE.
      -y, --yes                       Non-interactive mode — delete all matching
                                      resources without prompting.
      --dry-run                       Show the resources in the order they would be
                                      deleted, without deleting anything.
      --max-wait INTEGER RANGE        Seconds the run may spend waiting, in all: for
                                      terminated instances, and between the passes
                                      that retry what failed.  0 makes one pass,
                                      without waiting.  [default: 900; x>=0]
      --force-secrets / --no-force-secrets
                                      Delete Secrets Manager secrets without a
                                      recovery window (ForceDeleteWithoutRecovery),
                                      so that their names can be used again at once.
                                      --no-force-secrets schedules their deletion
                                      instead, with the 30-day recovery window; a
                                      secret already scheduled for deletion then
                                      counts as deletion in progress.  [default:
                                      force-secrets]
      --help                          Show this message and exit.

Interactively delete leftover resources from a Terraform module:

.. code-block:: bash

    $ ih-aws --aws-region us-west-2 --aws-profile infrahouse-admin-cicd \
        resources delete -t created_by=infrahouse/terraform-aws-http-redirect
    Found 2 resource(s) to delete.

    [1/2] arn:aws:cloudfront::123456789012:distribution/E1A2B3C4D5E6F7
        created_by: infrahouse/terraform-aws-http-redirect
      Delete this resource? [y/n/q] [n]: y
    [2/2] arn:aws:acm:us-west-2:123456789012:certificate/81365c06-...
        created_by: infrahouse/terraform-aws-http-redirect
      Delete this resource? [y/n/q] [n]: y
    Deleting 2 resource(s) in dependency order.

    [1/2] arn:aws:cloudfront::123456789012:distribution/E1A2B3C4D5E6F7
      Deleting ...
      OK: CloudFrontDistribution deleted.

    [2/2] arn:aws:acm:us-west-2:123456789012:certificate/81365c06-...
      Deleting ...
      FAILED: Certificate arn:aws:acm:us-west-2:123456789012:certificate/81365c06-... in use.

    1 resource(s) failed; retrying in 15 s.

    Pass 2: retrying 1 resource(s).

    [1/1] arn:aws:acm:us-west-2:123456789012:certificate/81365c06-...
      Deleting ...
      OK: ACMCertificate deleted.

    Done. Deleted 2, already gone 0, deletion in progress 0, failed 0, skipped 0, not checked 0.

Use ``--dry-run`` to see the order the resources would be deleted in, or ``--yes`` to skip prompts.

A failure that waiting can't fix isn't retried: the resource is reported at once, and the summary says why, e.g. a
security group that an RDS instance outside the run holds:

.. code-block:: bash

    Left (1):
      arn:aws:ec2:us-east-1:123456789012:security-group/sg-06f2dd8f7bd764f6e
        Security group sg-06f2dd8f7bd764f6e is in use by 1 network interface: eni-0e47c89313a5b922f (in-use, RDSNetworkInterface).
        Not retried: the group is held by RDS DB instance pytest-postgres-942b4991 (available), which this run doesn't delete.

When only such failures are left, the run ends without waiting out ``--max-wait``.

The Resource Groups Tagging API keeps returning some resources after they are deleted. A resource the command has a
class for is checked: one AWS no longer has counts as already gone. A resource of a type it has no class for can be
neither checked nor deleted, so it isn't reported as left either: it is listed under its own heading, because it may
already be deleted:

.. code-block:: bash

    Done. Deleted 20, already gone 18, deletion in progress 0, failed 0, skipped 0, not checked 1.

    Not checked (1): no resource class to check whether they exist, or to delete them.
    They may already be deleted: the Resource Groups Tagging API keeps returning some resources after they are gone.
      arn:aws:redshift:us-east-1:123456789012:cluster:my-cluster

``resources list`` lists such resources last, under the same heading; ``-o json`` marks them with
``"has_resource_class": false``.

The command exits with 1 if a resource's deletion failed (or if discovery failed), so a script or CI job can tell a
clean run from one that left resources behind. Resources declined at the prompt, resources already being deleted,
resources not checked (no resource class) and quitting with ``q`` exit with 0.

``ih-aws autoscaling``: autoscaling group helpers
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Commands that act on the autoscaling group of the local EC2 instance, or of an instance or group given as an
argument. On InfraHouse instances they need no ``--aws-region``: the region comes from ``/root/.aws/config``.

.. code-block:: bash

    $ ih-aws autoscaling --help
    Usage: ih-aws autoscaling [OPTIONS] COMMAND [ARGS]...

      AWS autoscaling Commands.

    Options:
      --help  Show this message and exit.

    Commands:
      cancel-instance-refresh  Cancel the active instance refresh of an...
      complete                 Complete a lifecycle action for a given hook...
      mark-unhealthy           Mark instance Unhealthy so Autoscaling group...
      scale-in                 scale-in EC2 instance from scale-in event.

``ih-aws autoscaling cancel-instance-refresh`` cancels the active instance refresh. ``ih-puppet`` runs it when
Puppet fails and ``--cancel-instance-refresh-on-error`` is set.

.. code-block:: bash

    $ ih-aws autoscaling cancel-instance-refresh --help
    Usage: ih-aws autoscaling cancel-instance-refresh [OPTIONS] [ASG_NAME]

      Cancel the active instance refresh of an autoscaling group.

      ASG_NAME is the autoscaling group name. If omitted, the group of the local
      EC2 instance is used. A group without an active instance refresh is not an
      error.

    Options:
      --help  Show this message and exit.

``ih-aws ecs``: ECS helpers
~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: bash

    $ ih-aws ecs wait-services-stable --help
    Usage: ih-aws ecs wait-services-stable [OPTIONS]

      Wait up to --timeout seconds until all specified services in an ECS cluster
      become stable.

      The service is considered stable when there is only one deployment for it
      and number of running tasks is equal to desired number tasks.

    Options:
      --cluster TEXT          ECS cluster name that runs requested services.
                              [required]
      --service TEXT          ECS service name that we wait to become stable.
                              Multiple services can be specified.  [required]
      --wait-timeout INTEGER  Time in seconds to wait until all services become
                              stable.  [default: 1200]
      --help                  Show this message and exit.

``ih-certbot``: a bundled certbot
---------------------------------

``ih-certbot`` is a wrapper around. InfraHouse Toolkit packages it to avoid installing ``certbot``
in the system Python environment. To see what ``certbot`` provides, get its help.

.. code-block:: bash

    $ ih-certbot -- --help

    - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -

      certbot [SUBCOMMAND] [options] [-d DOMAIN] [-d DOMAIN] ...

    Certbot can obtain and install HTTPS/TLS/SSL certificates.  By default,
    it will attempt to use a webserver both for obtaining and installing the
    certificate. The most common SUBCOMMANDS and flags are:

    obtain, install, and renew certificates:
        (default) run   Obtain & install a certificate in your current webserver
        certonly        Obtain or renew a certificate, but do not install it
        renew           Renew all previously obtained certificates that are near
    ....
    More detailed help:

      -h, --help [TOPIC]    print this message, or detailed help on a topic;
                            the available TOPICS are:

       all, automation, commands, paths, security, testing, or any of the
       subcommands or plugins (certonly, renew, install, register, nginx,
       apache, standalone, webroot, etc.)
      -h all                print a detailed help page including all topics
      --version             print the version number
    - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -


``ih-ec2``: common EC2 operations
---------------------------------

The ``ih-ec2`` command works with AWS EC2.

.. code-block:: bash

    $ ih-ec2
    Usage: ih-ec2 [OPTIONS] COMMAND [ARGS]...

      AWS EC2 helpers.

    Options:
      --debug                         Enable debug logging.
      --aws-profile [default|AWSAdministratorAccess-493370826424|infrahouse-admin-cicd|...]
                                      AWS profile name for authentication.
      --aws-region [af-south-1|ap-east-1|ap-northeast-1|ap-northeast-2|ap-northeast-3|ap-south-1|ap-southeast-1|ap-southeast-2|ap-southeast-3|ca-central-1|eu-central-1|eu-north-1|eu-south-1|eu-west-1|eu-west-2|eu-west-3|me-south-1|sa-east-1|us-east-1|us-east-2|us-west-1|us-west-2]
                                      AWS region to use.
      --version                       Show the version and exit.
      --help                          Show this message and exit.

    Commands:
      exec              Run a shell command on an EC2 instance with SSM.
      instance-types    Describe AWS EC2 instance types.
      launch            Start an EC2 instance.
      launch-templates  Describe AWS launch-templates.
      list              List created EC2 instances.
      ssm               Open a shell on an EC2 instance with Session Manager.
      subnets           Describe AWS subnets.
      tags              List EC2 instance tags.
      terminate         Terminate an EC2 instance.
      tunnel            Forward a local port to a port on an EC2 instance.

Note, the help message reads your ``~/.aws/config`` and prints available AWS profiles.

``ih-ec2 list``: list EC2 instances
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``ih-ec2 list`` command prints a list of ECS instances in a region.

Without additional options, it shows an instance's Name, PrivateIpAddress, InstanceId, InstanceType, and State.

.. code-block:: bash

    $ ih-ec2 list
    +--------------------+--------------------+---------------------+----------------+---------+
    | Name               | PrivateIpAddress   | InstanceId          | InstanceType   | State   |
    +====================+====================+=====================+================+=========+
    | auth               | 10.0.1.233         | i-053a08fa0f4d583c1 | t3.small       | running |
    | jumphost           | 10.0.1.130         | i-0f7b00928e84b9173 | t3a.micro      | running |
    | mail               | 10.0.3.66          | i-0e1c3c842edc1a43a | t3a.micro      | running |
    | openvpn            | 10.0.1.213         | i-069ff960335c93087 | m6in.large     | running |
    | openvpn-portal     | 10.0.3.177         | i-0a77715da944ed583 | t3.small       | running |
    | terraform-registry | 10.0.3.117         | i-011f470b96279cb89 | t3.micro       | running |
    | webserver          | 10.0.6.203         | i-00eb66708c5108595 | t3.micro       | running |
    | webserver          | 10.0.7.88          | i-0ff80ad49cf5a46ea | t3.micro       | running |
    +--------------------+--------------------+---------------------+----------------+---------+

Should you want to see the instance's public DNS name or IP address, use ``--public-dns-name``
and ``--public-ip-address`` options respectively.

The ``--tags`` option will add formatted instance tags.

.. code-block:: bash

    $ ih-ec2 list --tags
    +--------------------+--------------------+---------------------+----------------+--------------------------------------------------------------------------------+---------+
    | Name               | PrivateIpAddress   | InstanceId          | InstanceType   | Tags                                                                           | State   |
    +====================+====================+=====================+================+================================================================================+=========+
    | auth               | 10.0.1.233         | i-053a08fa0f4d583c1 | t3.small       | {                                                                              | running |
    |                    |                    |                     |                |     "AmazonECSManaged": "true",                                                |         |
    |                    |                    |                     |                |     "account": "493370826424",                                                 |         |
    |                    |                    |                     |                |     "aws:autoscaling:groupName": "auth2024030222363784960000000d",             |         |
    |                    |                    |                     |                |     "aws:ec2launchtemplate:id": "lt-0d93139ab32de43aa",                        |         |
    |                    |                    |                     |                |     "aws:ec2launchtemplate:version": "2",                                      |         |
    |                    |                    |                     |                |     "environment": "development",                                              |         |
    |                    |                    |                     |                |     "managed-by": "terraform",                                                 |         |
    |                    |                    |                     |                |     "service": "auth"                                                          |         |
    |                    |                    |                     |                | }                                                                              |         |
    +--------------------+--------------------+---------------------+----------------+--------------------------------------------------------------------------------+---------+
    | jumphost           | 10.0.1.130         | i-0f7b00928e84b9173 | t3a.micro      | {                                                                              | running |
    |                    |                    |                     |                |     "aws:autoscaling:groupName": "jumphost-20240223005113359100000009-02R7BZ", |         |
    |                    |                    |                     |                |     "aws:ec2launchtemplate:id": "lt-001743d1d2257c40b",                        |         |
    |                    |                    |                     |                |     "aws:ec2launchtemplate:version": "10",                                     |         |
    |                    |                    |                     |                |     "created_by_module": "infrahouse/jumphost/aws"                             |         |
    |                    |                    |                     |                | }                                                                              |         |
    +--------------------+--------------------+---------------------+----------------+--------------------------------------------------------------------------------+---------+

It is possible to filter output based on a tag value, multiple values or its existence.

To print instances that have a ``service`` tag with any value.

.. code-block:: bash

    $ ih-ec2 list --tags --service
    +--------------------+--------------------+---------------------+----------------+-------------------------------------------------------------------------------+---------+
    | Name               | PrivateIpAddress   | InstanceId          | InstanceType   | Tags                                                                          | State   |
    +====================+====================+=====================+================+===============================================================================+=========+
    | auth               | 10.0.1.233         | i-053a08fa0f4d583c1 | t3.small       | {                                                                             | running |
    |                    |                    |                     |                |     "AmazonECSManaged": "true",                                               |         |
    |                    |                    |                     |                |     "account": "493370826424",                                                |         |
    |                    |                    |                     |                |     "aws:autoscaling:groupName": "auth2024030222363784960000000d",            |         |
    |                    |                    |                     |                |     "aws:ec2launchtemplate:id": "lt-0d93139ab32de43aa",                       |         |
    |                    |                    |                     |                |     "aws:ec2launchtemplate:version": "2",                                     |         |
    |                    |                    |                     |                |     "environment": "development",                                             |         |
    |                    |                    |                     |                |     "managed-by": "terraform",                                                |         |
    |                    |                    |                     |                |     "service": "auth"                                                         |         |
    |                    |                    |                     |                | }                                                                             |         |
    +--------------------+--------------------+---------------------+----------------+-------------------------------------------------------------------------------+---------+
    ...
    +--------------------+--------------------+---------------------+----------------+-------------------------------------------------------------------------------+---------+
    | webserver          | 10.0.7.88          | i-0ff80ad49cf5a46ea | t3.micro       | {                                                                             | running |
    |                    |                    |                     |                |     "account": "493370826424",                                                |         |
    |                    |                    |                     |                |     "aws:autoscaling:groupName": "web20231125205239428700000003",             |         |
    |                    |                    |                     |                |     "aws:ec2launchtemplate:id": "lt-042ea5dd55b0fff3b",                       |         |
    |                    |                    |                     |                |     "aws:ec2launchtemplate:version": "6",                                     |         |
    |                    |                    |                     |                |     "environment": "production",                                              |         |
    |                    |                    |                     |                |     "managed-by": "terraform",                                                |         |
    |                    |                    |                     |                |     "service": "website"                                                      |         |
    |                    |                    |                     |                | }                                                                             |         |
    +--------------------+--------------------+---------------------+----------------+-------------------------------------------------------------------------------+---------+

To print instances of a "website" service.

.. code-block:: bash

    $ ih-ec2 list --tags --service=website
    +-----------+--------------------+---------------------+----------------+-------------------------------------------------------------------+---------+
    | Name      | PrivateIpAddress   | InstanceId          | InstanceType   | Tags                                                              | State   |
    +===========+====================+=====================+================+===================================================================+=========+
    | webserver | 10.0.6.203         | i-00eb66708c5108595 | t3.micro       | {                                                                 | running |
    |           |                    |                     |                |     "account": "493370826424",                                    |         |
    |           |                    |                     |                |     "aws:autoscaling:groupName": "web20231125205239428700000003", |         |
    |           |                    |                     |                |     "aws:ec2launchtemplate:id": "lt-042ea5dd55b0fff3b",           |         |
    |           |                    |                     |                |     "aws:ec2launchtemplate:version": "6",                         |         |
    |           |                    |                     |                |     "environment": "production",                                  |         |
    |           |                    |                     |                |     "managed-by": "terraform",                                    |         |
    |           |                    |                     |                |     "service": "website"                                          |         |
    |           |                    |                     |                | }                                                                 |         |
    +-----------+--------------------+---------------------+----------------+-------------------------------------------------------------------+---------+
    | webserver | 10.0.7.88          | i-0ff80ad49cf5a46ea | t3.micro       | {                                                                 | running |
    |           |                    |                     |                |     "account": "493370826424",                                    |         |
    |           |                    |                     |                |     "aws:autoscaling:groupName": "web20231125205239428700000003", |         |
    |           |                    |                     |                |     "aws:ec2launchtemplate:id": "lt-042ea5dd55b0fff3b",           |         |
    |           |                    |                     |                |     "aws:ec2launchtemplate:version": "6",                         |         |
    |           |                    |                     |                |     "environment": "production",                                  |         |
    |           |                    |                     |                |     "managed-by": "terraform",                                    |         |
    |           |                    |                     |                |     "service": "website"                                          |         |
    |           |                    |                     |                | }                                                                 |         |
    +-----------+--------------------+---------------------+----------------+-------------------------------------------------------------------+---------+

To print instances of more than one service, list them with a comma.

.. code-block:: bash

    $ ih-ec2 list --tags --service=website,auth
    +-----------+--------------------+---------------------+----------------+--------------------------------------------------------------------+---------+
    | Name      | PrivateIpAddress   | InstanceId          | InstanceType   | Tags                                                               | State   |
    +===========+====================+=====================+================+====================================================================+=========+
    | auth      | 10.0.1.233         | i-053a08fa0f4d583c1 | t3.small       | {                                                                  | running |
    |           |                    |                     |                |     "AmazonECSManaged": "true",                                    |         |
    |           |                    |                     |                |     "account": "493370826424",                                     |         |
    |           |                    |                     |                |     "aws:autoscaling:groupName": "auth2024030222363784960000000d", |         |
    |           |                    |                     |                |     "aws:ec2launchtemplate:id": "lt-0d93139ab32de43aa",            |         |
    |           |                    |                     |                |     "aws:ec2launchtemplate:version": "2",                          |         |
    |           |                    |                     |                |     "environment": "development",                                  |         |
    |           |                    |                     |                |     "managed-by": "terraform",                                     |         |
    |           |                    |                     |                |     "service": "auth"                                              |         |
    |           |                    |                     |                | }                                                                  |         |
    +-----------+--------------------+---------------------+----------------+--------------------------------------------------------------------+---------+
    | webserver | 10.0.6.203         | i-00eb66708c5108595 | t3.micro       | {                                                                  | running |
    |           |                    |                     |                |     "account": "493370826424",                                     |         |
    |           |                    |                     |                |     "aws:autoscaling:groupName": "web20231125205239428700000003",  |         |
    |           |                    |                     |                |     "aws:ec2launchtemplate:id": "lt-042ea5dd55b0fff3b",            |         |
    |           |                    |                     |                |     "aws:ec2launchtemplate:version": "6",                          |         |
    |           |                    |                     |                |     "environment": "production",                                   |         |
    |           |                    |                     |                |     "managed-by": "terraform",                                     |         |
    |           |                    |                     |                |     "service": "website"                                           |         |
    |           |                    |                     |                | }                                                                  |         |
    +-----------+--------------------+---------------------+----------------+--------------------------------------------------------------------+---------+
    | webserver | 10.0.7.88          | i-0ff80ad49cf5a46ea | t3.micro       | {                                                                  | running |
    |           |                    |                     |                |     "account": "493370826424",                                     |         |
    |           |                    |                     |                |     "aws:autoscaling:groupName": "web20231125205239428700000003",  |         |
    |           |                    |                     |                |     "aws:ec2launchtemplate:id": "lt-042ea5dd55b0fff3b",            |         |
    |           |                    |                     |                |     "aws:ec2launchtemplate:version": "6",                          |         |
    |           |                    |                     |                |     "environment": "production",                                   |         |
    |           |                    |                     |                |     "managed-by": "terraform",                                     |         |
    |           |                    |                     |                |     "service": "website"                                           |         |
    |           |                    |                     |                | }                                                                  |         |
    +-----------+--------------------+---------------------+----------------+--------------------------------------------------------------------+---------+

``ih-ec2 ssm``: a shell on an instance
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``ih-ec2 ssm`` command opens an interactive shell on an EC2 instance with AWS Systems Manager Session Manager,
as ``aws ssm start-session --target INSTANCE_ID`` does, without the AWS CLI. The profile and the region come from
``ih-ec2``'s ``--aws-profile`` and ``--aws-region``.

.. code-block:: bash

    $ ih-ec2 --aws-profile PROFILE --aws-region us-west-1 ssm i-0123456789abcdef0

    Starting session with SessionId: ...
    sh-5.2$

The session ends when you exit the shell. Ctrl-C goes to the remote shell, not to ``ih-ec2``. The command exits
with the Session Manager plugin's exit code, or 1 when the session can't be started.

**Prerequisite:** ``ssm`` and ``tunnel`` need AWS's Session Manager plugin, ``session-manager-plugin``, on ``PATH``.
AWS distributes it apart from the AWS CLI and from Ubuntu's archive, so the toolkit's packages don't install it:
follow AWS's `install instructions`_. Without the plugin, both commands exit 1 with an error that links them, and
start no session. The instance needs a running SSM agent and an instance profile that allows Session Manager.

The plugin makes AWS calls of its own (to sign its connection, to resume or end the session), with the credentials
of the profile it is given: ``--aws-profile``'s, or, without it, the AWS SDK's default chain. For an SSO profile,
those come from the SSO token in ``~/.aws/sso/cache``, which ``ih-ec2`` logs in for when it has to, as
``aws sso login`` does.

.. _install instructions:
   https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html

``ih-ec2 tunnel``: forward a port to an instance
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``ih-ec2 tunnel`` command forwards a local port to a port on an EC2 instance with an
``AWS-StartPortForwardingSession`` session. By default, local port 2222 reaches the instance's SSH port, 22;
``--local-port`` and ``--remote-port`` change them. The tunnel stays open until Ctrl-C. Like ``ssm``, it needs
``session-manager-plugin``: see AWS's `install instructions`_.

.. code-block:: bash

    $ ih-ec2 --aws-profile PROFILE tunnel i-0123456789abcdef0

    Starting session with SessionId: ...
    Port 2222 opened for sessionId ...
    Waiting for connections...

    # In another terminal:
    $ ssh -p 2222 USER@localhost

To reach a database on the instance instead:

.. code-block:: bash

    $ ih-ec2 tunnel i-0123456789abcdef0 --local-port 15432 --remote-port 5432

``ih-ec2 exec``: run a command on an instance
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``ih-ec2 exec`` command runs one shell command line on an EC2 instance with SSM Run Command (the
``AWS-RunShellScript`` document), waits for it, prints its stdout to stdout and its stderr to stderr, and exits with
its exit code. It doesn't need ``session-manager-plugin``: Run Command goes through the SSM API only.

.. code-block:: bash

    $ ih-ec2 --aws-region us-west-1 exec i-0123456789abcdef0 -- 'uname -r'
    6.1.158-180.294.amzn2023.x86_64

    $ ih-ec2 --aws-region us-west-1 exec i-0123456789abcdef0 --timeout 600 -- \
        'dnf upgrade -y --releasever=2023.12.20261127 kernel && rpm -q kernel && grubby --default-kernel'

- ``COMMAND`` is one argument: quote it, and join several steps with ``&&``. The ``--`` lets it start with a dash.
- ``--timeout`` (default 60) is how many seconds ``exec`` waits for the command to finish, counted from when SSM
  accepts it; delivering it to an instance whose SSM agent isn't connected is retried for up to 600 seconds first.
  When ``--timeout`` runs out, ``exec`` exits 255 with an error that names the instance and the timeout, but the
  command isn't stopped: it runs until it finishes or reaches ``AWS-RunShellScript``'s ``executionTimeout``, 3600
  seconds. That is why ``--timeout`` is at most 3600. The error ends with infrahouse-core's message, which says
  which wait ran out and gives the command ID once SSM accepted the command, for
  ``aws ssm get-command-invocation`` or ``aws ssm cancel-command``.
- ``exec`` exits with the command's exit code, or 255 when there is none: ``--timeout`` ran out; SSM reports none
  (``ResponseCode`` -1: the command timed out or was cancelled on the instance, or never started there); or no result
  came back, because the instance is terminated or shutting down, AWS refused a request, or AWS couldn't be reached.
  Each of those prints one error line that names the instance and says which.
- SSM returns only the first 24,000 characters of stdout and the first 8,000 of stderr (the limits of
  ``GetCommandInvocation``): longer output is cut. Write long output to a file on the instance instead.
- Without ``--debug``, ``exec`` logs warnings and errors, on stderr, and nothing on stdout, so stdout is the
  command's stdout alone. The warnings include the retries while the instance's SSM agent isn't connected, so a wait
  for delivery doesn't pass in silence. One warning is left out: ``Invocation not yet available. Retrying.``, which
  infrahouse-core logs when SSM has no result for the command yet, as is usual right after it is sent. So a
  successful run prints nothing on stderr but the command's own stderr. ``--debug`` adds its progress and the
  command ID, on stdout as for every ``ih-*`` command, and keeps that warning; the command's output is printed once
  either way.

``ih-elastic``: manage Elasticsearch cluster
--------------------------------------------

The ``ih-elastic`` command works with an Elasticsearch cluster.

.. code-block:: bash

    $ ih-elastic
    Usage: ih-elastic [OPTIONS] COMMAND [ARGS]...

      Elasticsearch helper.

    Options:
      --debug                         Enable debug logging.
      --quiet                         Suppress informational messages and output
                                      only warnings and errors.
      --username TEXT                 Username in Elasticsearch cluster.
                                      [default: elastic]
      --password TEXT                 Password for the Elasticsearch user. By
                                      default try to read it from puppet facts/AWS
                                      secretsmanager.
      --password-secret TEXT          AWS secretsmanager secret id with the
                                      password.
      --es-protocol TEXT              Elasticsearch protocol  [default: http]
      --es-host TEXT                  Elasticsearch host  [default: 127.0.1.1]
      --es-port INTEGER               Elasticsearch port  [default: 9200]
      --format [text|json|cbor|yaml|smile]
                                      Output format
      --help                          Show this message and exit.

    Commands:
      cat             Compact and aligned text (CAT) APIs.
      cluster         Cluster level operations.
      cluster-health  Connect to Elasticsearch host and print the cluster...
      passwd          Change password for Elasticsearch user.
      snapshots       Work with snapshots.

``ih-elastic cluster-health``: Show cluster health
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``ih-elastic cluster-health`` shows the cluster health. The command is supposed to be run on an Elasticsearch node.

.. code-block:: bash

    $ ih-elastic cluster-health
    2024-07-13 23:04:30,987: INFO: botocore.credentials:credentials.load():1075: Found credentials from IAM Role: elastic-master-dhBLZE
    2024-07-13 23:04:31,573: INFO: elastic_transport.transport:_transport.perform_request():349: GET http://10.1.2.145:9200/_cluster/health [status:200 duration:0.002s]
    2024-07-13 23:04:31,573: INFO: root:__init__.cmd_cluster_health():25: {
        "cluster_name": "elastic",
        "status": "green",
        "timed_out": false,
        "number_of_nodes": 6,
        "number_of_data_nodes": 3,
        "active_primary_shards": 167,
        "active_shards": 433,
        "relocating_shards": 0,
        "initializing_shards": 0,
        "unassigned_shards": 0,
        "delayed_unassigned_shards": 0,
        "number_of_pending_tasks": 0,
        "number_of_in_flight_fetch": 0,
        "task_max_waiting_in_queue_millis": 0,
        "active_shards_percent_as_number": 100.0
    }

``ih-elastic cluster allocation-explain``: Explain allocation problems
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: bash

    $ ih-elastic cluster allocation-explain --help
    Usage: ih-elastic cluster allocation-explain [OPTIONS]

      Provides explanations for shard allocations in the cluster.

    Options:
      --index TEXT           Specifies the name of the index that you would like
                             an explanation for. Run ih-elastic cat shards to get
                             a list.
      --shard INTEGER        Specifies the ID of the shard that you would like an
                             explanation for. Run ih-elastic cat shards to get a
                             list.
      --primary / --replica  If --primary, returns explanation for the primary
                             shard for the given shard ID.
      --help                 Show this message and exit.


``ih-elastic cat shards``: List shards
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: bash

    $ ih-elastic cat shards --help
    Usage: ih-elastic cat shards [OPTIONS]

      Provides a detailed view of shard allocation on nodes.

    Options:
      --help  Show this message and exit.

``ih-elastic cat snapshots``: Shows backup copies
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``ih-elastic cat snapshots`` shows available backup copies. It also has to be run on an Elasticsearch node.

.. code-block:: bash

    $ ih-elastic cat snapshots | head
    2024-07-13 23:06:38,874: INFO: botocore.credentials:credentials.load():1075: Found credentials from IAM Role: elastic-master-dhBLZE
    2024-07-13 23:06:39,952: INFO: elastic_transport.transport:_transport.perform_request():349: GET http://10.1.2.145:9200/_cat/snapshots/_all?v=true [status:200 duration:0.979s]
    2024-07-13 23:06:39,952: INFO: root:__init__.cmd_snapshots():23:
    id                                 repository  status start_epoch start_time end_epoch  end_time duration indices successful_shards failed_shards total_shards
    elastic-2024-02-20_19-19-54.544449 backups    SUCCESS 1708456794  19:19:54   1708456796 19:19:56     1.8s      33                33             0           33
    elastic-2024-02-20_19-43-51.722634 backups    SUCCESS 1708458231  19:43:51   1708458233 19:43:53     1.6s      33                33             0           33
    elastic-2024-02-20_19-52-25.053742 backups    SUCCESS 1708458745  19:52:25   1708458745 19:52:25    801ms      33                33             0           33
    elastic-2024-02-20_20-01-23.072070 backups    SUCCESS 1708459282  20:01:22   1708459283 20:01:23    801ms      34                34             0           34
    elastic-2024-02-21_11-44-02.921604 backups    SUCCESS 1708515842  11:44:02   1708515844 11:44:04     1.4s      36                36             0           36
    elastic-2024-02-21_12-37-02.628985 backups    SUCCESS 1708519022  12:37:02   1708519023 12:37:03    800ms      36                36             0           36


``ih-elastic snapshots``: Create or restore snapshots
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``ih-elastic snapshots`` can take or restore a snapshot.

.. code-block:: bash

    $ ih-elastic snapshots
    2024-07-13 23:07:58,835: INFO: botocore.credentials:credentials.load():1075: Found credentials from IAM Role: elastic-master-dhBLZE
    Usage: ih-elastic snapshots [OPTIONS] COMMAND [ARGS]...

      Work with snapshots.

    Options:
      --help  Show this message and exit.

    Commands:
      create             Creates a snapshot in a repository.
      create-repository  Creates a repository.
      delete-repository  Deletes a repository.
      restore            Restores a snapshot in a repository.
      status             Returns information about the status of a snapshot.

``ih-github``: manage action runners
------------------------------------

As the name suggests, the ``ih-github`` command works with GitHub.

.. code-block:: bash

    $ ih-github --help
    Usage: ih-github [OPTIONS] COMMAND [ARGS]...

      Various GitHub helper commands. See ih-github --help for details.

    Options:
      --debug    Enable debug logging.
      --version  Show the version and exit.
      --help     Show this message and exit.

    Commands:
      backup             infrahouse-github-backup implementation.
      config-drift-pr    Open or update the drift pull request as the GitHub App.
      run                Run a command and publish its output to as a comment...
      runner             Manage self-hosted runners.
      runner-app-token   Print an installation token of the runner GitHub App.
      runner-slot-image  Get a runnerd host its slot image.
      runnerd-host       Set a runnerd host up: its slots, then runnerd.
      scan               Scan the current directory for dependency...


The ``ih-github run`` command can run a command and publish its output as a command in a pull request.

.. code-block:: bash

    $ ih-github run --help
    Usage: ih-github run [OPTIONS] REPO PULL_REQUEST_NUMBER

      Run a command and publish its output to as a comment in GitHub pull request.

      For instance

    Options:
      --github-token TEXT    Personal access token for GitHub.
      --run-timeout INTEGER  How many seconds the command it allowed to run
                             [default: 3600]
      --help                 Show this message and exit.

I use it often in CI workflows.

.. code-block:: yaml

    jobs:
      check:
        runs-on: ["self-hosted", "Linux", "environment:sandbox", "skeema"]
        environment: "continuous-integration"
        steps:
          - uses: "actions/checkout@v4"

          - name: "Linters"
            run: |
              yamllint .github
              ih-github run ${{ github.repository }} ${{ github.event.pull_request.number }} \
              skeema lint --workspace docker


The ``ih-github runner`` command allows to manipulate with self-hosted action runners in GitHub.

.. code-block:: bash

    $ ih-github runner --help
    Usage: ih-github runner [OPTIONS] COMMAND [ARGS]...

      Manage self-hosted runners.

    Options:
      --github-token TEXT         Personal access token for GitHub.
      --github-token-secret TEXT  Read GitHub token from AWS secret.
      --org TEXT                  GitHub organization
      --help                      Show this message and exit.

    Commands:
      check-health   Check if the runner on this instance is healthy, and act...
      deregister     deregister a self-hosted runner.
      download       Download an actions-runner release tar-ball.
      is-registered  Check if a runner with the given name is already...
      list           List self-hosted runners
      register       register a self-hosted runner.

For example, I can see what runners are offline.

.. code-block:: bash

    $ ih-github runner --org infrahouse --github-token **** list | jq .runners[] | jq '"Name: \(.name), Status: \(.status)"'
    "Name: ip-10-1-1-132, Status: online"
    "Name: ip-10-1-1-61, Status: online"
    "Name: ip-10-1-2-8, Status: online"
    "Name: ip-10-1-3-224, Status: online"
    "Name: ip-10-1-1-119, Status: offline"
    "Name: ip-10-1-1-161, Status: offline"
    "Name: ip-10-1-1-168, Status: offline"
    "Name: ip-10-1-1-24, Status: offline"
    "Name: ip-10-1-1-51, Status: offline"
    "Name: ip-10-1-1-72, Status: offline"
    "Name: ip-10-1-1-82, Status: offline"
    "Name: ip-10-1-2-221, Status: offline"
    "Name: ip-10-1-2-40, Status: offline"
    "Name: ip-10-1-2-6, Status: offline"
    "Name: ip-10-1-2-7, Status: offline"
    "Name: ip-10-1-3-61, Status: offline"
    "Name: ip-10-1-3-65, Status: offline"

The ``ih-github runner check-health`` command checks the runner on the instance it runs on. It is for root's cron. An
instance whose ``actions-runner`` service isn't active is marked unhealthy in its autoscaling group, which replaces it.
So is an idle one whose root disk is over ``--disk-usage-threshold``. Replacing an instance cancels its job, so a full
disk never does that to an instance with a running job: over ``--disk-usage-threshold`` the check only logs it, and
over ``--disk-usage-critical-threshold`` it starts the systemd unit ``gha-drain.service``, which waits for the job to
end and then has the instance replaced. Without the second option there is no critical level.

.. code-block:: bash

    $ ih-github runner check-health --disk-usage-threshold 80 --disk-usage-critical-threshold 90

A healthy run prints nothing and exits with 0. If the instance isn't healthy, or the action fails, the exit code is 1.
Every run writes a line to syslog, tagged ``gha-check-health``, before it acts, and a second one if the action fails.

.. code-block:: bash

    $ journalctl -t gha-check-health -o cat -n 1
    service_active=yes disk_used=85.31% threshold=80% critical_threshold=90% job_running=yes decision=leave-alone

See ``ih-github runner check-health --help``.

The ``ih-github config-drift-pr`` command opens the drift pull request of a Terraform environment, or pushes a new
empty commit to the open one, as the GitHub App ``infrahouse-config-drift``, so that CI plans it. A drift workflow's
job runs it after the drift check found changes, with AWS credentials that may sign with the App's key in KMS. The
App ID, the KMS alias ARN, the repository, the planned commit and the workflow run come from the environment.

.. code-block:: bash

    $ ih-github config-drift-pr --branch config-drift/production --environment production
    Opened https://github.com/infrahouse/aws-service-example/pull/12

See ``ih-github config-drift-pr --help``.

The ``ih-github runner-app-token`` command prints an installation token of the runner App, the GitHub App that
registers an organization's self-hosted runners, and nothing else. It is for runnerd's ``token_command``, which runs
it for each call to GitHub's API and takes the whole of its stdout as the token. A runnerd host runs it with AWS
credentials that may sign with the App's key in KMS. The token has the permission
``organization_self_hosted_runners: write`` and no other. Nothing is logged while the token is asked for, so the token
is in no log and ``--debug`` adds nothing. A failure is one line on stderr, with no text from GitHub's or AWS's
answers, and exit 1.

.. code-block:: bash

    $ ih-github runner-app-token --app-id 123456 --org example-org \
        --kms-key-arn arn:aws:kms:us-west-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab
    <the installation token>

See ``ih-github runner-app-token --help``.

The ``ih-github runner-slot-image`` command gets a runnerd host its slot image, the disk of a built VM that the host
makes its VMs from. Every host of a pool needs the same image. Building it takes about 4 minutes and downloading it 17
seconds, so the hosts share it through the pool's S3 bucket: if the image is there, the host downloads it. If it isn't,
the one host that gets the image's lock, an object in the bucket too, builds it with runnerd's ``slot-image`` and
uploads it. The others wait, and start their downloads within seconds of the upload's end. If the host that builds
dies, one of the others takes the lock over after its lease, 60 seconds, and builds.

.. code-block:: bash

    $ ih-github runner-slot-image --bucket example-pool-runnerd --region us-west-1 \
        --config /root/runnerd/image.json \
        --output /var/snap/multipass/common/slot-cache/slot.qcow2

It runs as root, because ``slot-image`` needs that, with ``/usr/bin/python3`` for runnerd. The image is
``images/<ID>.qcow2`` in the bucket, and its lock ``locks/<ID>``, with the ID that runnerd's ``slot-image-id`` prints for
the config. The host's role needs, and nothing more:

* ``s3:ListBucket`` on the bucket: without it S3 answers 403, not 404, for an image that isn't there, and the command
  fails;
* ``s3:GetObject``, ``s3:PutObject`` and ``s3:AbortMultipartUpload`` on ``images/*``;
* ``s3:GetObject``, ``s3:PutObject`` and ``s3:DeleteObject`` on ``locks/*``.

The bucket's policy should refuse, to everybody, an image that is finished without ``If-None-Match``, a lock that is
written without ``If-None-Match`` or ``If-Match``, and a lock that is deleted without ``If-Match``. It must let
``CreateMultipartUpload`` and ``UploadPart`` on ``images/*`` through without a condition: of a multipart upload only the
end, ``CompleteMultipartUpload``, has one.

It exits 0 when the output is the image. That another host published first, that the upload failed, or that the lock was
lost doesn't change that, and is in the log. It exits 1, with one line that says what failed, when the host has no
image, and then an output that was there before is untouched. It never builds because S3 gave an error. SIGTERM and
Ctrl-C end runnerd, abort the upload and release the lock.

Two things need a person:

* An object at the image's key that has no SHA-256 in its metadata, or another one than its bytes have, fails every host
  that asks for the image, until the bucket's lifecycle expires it. No host can replace or delete it. Delete it, with
  ``s3:DeleteObject`` on it, and the next host builds the image again.
* A run that was killed, with SIGKILL for example, leaves files that no later run removes. Its unfinished download,
  ``<output>.<8 hex digits>.download``, can be as large as the image: remove it when no run of the command is left on the
  host. If it was building, runnerd goes on, and until that has ended another build on the host fails at once: wait for
  it, or end it with ``kill -INT -- -<its PID>``. If runnerd was killed too, remove its
  ``<output>.<8 hex digits>.partial``. The lock needs nothing: it is free again after its lease.

See ``ih-github runner-slot-image --help``.

The ``ih-github runnerd-host`` command makes an Ubuntu 24.04 host one that runs runnerd. It installs Multipass and
runnerd, loads the slots' firewall rules, gets the pool's slot image, makes the slots, and starts runnerd. A host whose
image came with its slots gets only runnerd's config before the start.

.. code-block:: bash

    $ ih-github runnerd-host --settings /etc/runnerd/host.json

Puppet runs it as root, and a person can. It goes by what the host has: a run with nothing to do changes nothing, and
one after a run that failed goes on from the step that failed. ``--no-start`` leaves runnerd's start out. The settings
are one JSON object, mostly the keys of the host's ``runnerd`` fact; the command's page in the documentation has each
of them.

It starts runnerd only if every slot is there with its snapshot. It never restarts or stops runnerd, and once runnerd
has started on a host, it never makes the slots again. It exits 1, with a last line that says why, when a step fails,
when a slot is gone since runnerd has started, when runnerd is stopping, and when systemd or Multipass doesn't answer.

See ``ih-github runnerd-host --help``.


``ih-plan``: summarize and publish Terraform plan to pull request
-----------------------------------------------------------------

``ih-plan`` is a helper tool to upload/download a Terraform plan.

::

    $ ih-plan --help
    Usage: ih-plan [OPTIONS] COMMAND [ARGS]...

      Terraform plan helpers.

    Options:
      --bucket TEXT               AWS S3 bucket name to upload/download the plan.
                                  By default, parse Terraform backend
                                  configuration (see --tf-backend-file) in the
                                  current directory.
      --aws-assume-role-arn TEXT  ARN of a role the AWS client should assume.
      --tf-backend-file TEXT      File with Terraform backend configuration.
                                  [default: terraform.tf]
      --version                   Show the version and exit.
      --help                      Show this message and exit.

    Commands:
      download         Download a file from an S3 bucket.
      has-changes      Print true if a saved plan has changes, false if not.
      min-permissions  Parse Terraform trace file and produce an action list...
      publish          Publish Terraform plan to GitHub pull request.
      remove           Remove a file from an S3 bucket.
      upload           Upload a plan file to an S3 bucket.

Commands ``upload``, ``download``, ``remove`` manipulate with plan files on S3.

Command ``publish`` prepares a nicely formatted Terraform plan to a pull request so a reviewer
can make an informed decision approving a change.

Command ``min-permissions`` parses a Terraform trace and figures out the minimal set of permissions
needed to execute the plan. Say, you want to reduce permissions of a role running terraform.
That's the use-case.

Command ``has-changes`` says whether a saved plan has changes: see below.

The full comment includes several sections:

    * Title specifies in what Terraform state the changes will be made.
    * "Affected resources counts" is a summary table with counts of how many resources will be added, modified, or destroyed.
      The counts are the ones in the ``Plan:`` line of ``terraform plan``: a replacement is one to add and one to
      destroy.
      When the plan imports resources, the table has an "Import" column, first, as in the ``Plan:`` line.
      When it forgets resources (a ``removed`` block or ``lifecycle { destroy = false }``), the table has a "Forget"
      column, last; Terraform doesn't count forgets in the ``Plan:`` line.
    * "Affected resources by action" is a table that lists resources that are going to be added, modified, or destroyed.
      A resource with more than one action is one row with a marker for each: 🟢🔴 is replaced, 🔵🟡 is imported and
      updated.
    * Finally, a collapsible "STDOUT" block. It includes the output of ``terraform plan``, however it skips progress messages for brevity and convenience.

With ``--tf-plan-file``, publish reads the counts and the affected resources from the plan file: it runs
``terraform show -json`` on the file, in the current directory, which must be the initialized directory the plan was
made in. The JSON plan lists every resource's actions, so nothing is guessed from text. The JSON plan also has every
value of the plan in plaintext, sensitive ones too. Publish reads only the resources' addresses and actions from it,
keeps it in memory, and writes it nowhere.

Without ``--tf-plan-file``, publish reads them from the text of ``terraform plan`` in ``TF_PLAN_STDOUT``, as earlier
versions did. Terraform doesn't promise to keep that text the same, so use ``--tf-plan-file``.

A pull request workflow that runs ``terraform plan -out=tf.plan`` (here, ``make plan``) publishes the plan with:

.. code-block:: yaml

    - name: "Terraform Plan"
      working-directory: "environments/${{ matrix.env }}"
      run: |
        make plan
        ih-plan publish \
          --tf-plan-file tf.plan \
          ${{ github.repository }} \
          ${{ github.event.pull_request.number }} \
          plan.stdout plan.stderr

``terraform`` must be on the ``PATH`` of the step, the same version that made the plan. ``hashicorp/setup-terraform``
puts it there. Its wrapper around ``terraform``, on unless the workflow sets ``terraform_wrapper: false``, would
write the output of ``terraform show -json`` to ``$GITHUB_OUTPUT``. Publish runs ``terraform show`` without
``GITHUB_OUTPUT`` and GitHub's other file-command variables, so the plan doesn't land there.

If ``terraform show`` fails, or its output isn't a plan that publish can interpret, publish fails and posts nothing.
So does a successful plan whose text, without ``--tf-plan-file``, has no ``Plan:`` line with its counts to add, to
change and to destroy, and doesn't say there are no changes.
If ``--tf-exit-code`` isn't 0, publish doesn't read the plan file, and posts the failure.

.. image:: docs/_static/ih-plan-full-comment.png
    :align: center
    :alt: Example of a comment published by ``ih-plan``.

.. image:: docs/_static/ih-plan-stdout-block.png
    :align: center
    :alt: A part of ``terraform plan`` standard output.

``ih-plan has-changes``: whether a saved plan has changes
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``ih-plan has-changes PLAN_FILE`` prints ``true`` if the plan that ``terraform plan -out=PLAN_FILE`` saved would
change anything, ``false`` if not, and a newline: nothing else on stdout. The answer is the JSON plan's
``applyable``, which ``terraform show -json`` prints since Terraform 1.8. A drift workflow keeps it as a step output,
and runs the job that acts on the drift only when it is ``true``:

.. code-block:: yaml

    - name: "Check if any changes are planned"
      id: "check_drift"
      working-directory: "environments/${{ inputs.env }}"
      run: |
        make plan
        drift="$(ih-plan has-changes tf.plan)"
        echo "drift=${drift}" >> "$GITHUB_OUTPUT"

The answer is assigned first, so that a failure fails the step. In one line,
``echo "drift=$(ih-plan has-changes tf.plan)" >> "$GITHUB_OUTPUT"``, a failure doesn't: ``bash -e`` doesn't stop for a
command substitution that fails in ``echo``'s arguments, so the step succeeds and writes ``drift=``.

Run it in the directory where ``terraform plan`` made the plan, after ``terraform init``: ``terraform show`` needs the
providers installed there, and fails anywhere else. It needs none of ``ih-plan``'s options and no backend file.

The JSON plan holds every value of the plan in plaintext, sensitive ones too. ``has-changes`` reads only
``applyable``, and prints or logs nothing else of it. It runs ``terraform`` from ``PATH``, except when
``hashicorp/setup-terraform`` installed its wrapper as ``terraform`` (``TERRAFORM_CLI_PATH`` is set, which
setup-terraform does only then): it runs the real binary, ``$TERRAFORM_CLI_PATH/terraform-bin``, instead. The wrapper
would store what ``terraform show -json`` prints as a step output, which step debug logging prints. If
``TERRAFORM_CLI_PATH`` is set and holds no ``terraform-bin``, ``has-changes`` runs nothing and fails.

It exits 1, with the reason on stderr and nothing on stdout, when ``terraform`` can't be found, when ``terraform show``
fails (its stderr is shown, never its stdout), or when what it prints has no ``applyable`` that is ``true`` or
``false``: a plan from Terraform before 1.8, or a state file. A ``PLAN_FILE`` that doesn't exist is a usage error, and
exits 2.


``ih-puppet``: run master-less puppet
-------------------------------------

``ih-puppet apply`` runs a Puppet client. For instance, all InfraHouse provisioned hosts have a cron job

.. code-block::

    26,56 * * * * ih-puppet  --quiet \
    --environment sandbox \
    --environmentpath {root_directory}/environments \
    --root-directory /opt/puppet-code \
    --hiera-config /opt/infrahouse-puppet-data/environments/sandbox/hiera.yaml \
    --module-path {root_directory}/modules:/opt/infrahouse-puppet-data/modules \
    apply \
    /opt/puppet-code/environments/sandbox/manifests/site.pp

It's just a wrapper that installs Puppet module dependencies and runs the client.

With ``--cancel-instance-refresh-on-error``, a failed Puppet run also cancels the instance refresh of the local
instance's autoscaling group. ``ih-puppet`` runs ``ih-aws autoscaling cancel-instance-refresh`` for that in a new
process, because Puppet may have upgraded infrahouse-toolkit during the run. A failed cancel is logged as a warning
and doesn't change the exit code.

``ih-registry``: publish Terraform modules
------------------------------------------

The ``ih-registry upload`` command can publish a Terraform module to a Tapir_-managed private registry.

.. code-block:: bash

    $ ih-registry
    Usage: ih-registry [OPTIONS] COMMAND [ARGS]...

      InfraHouse Terraform Registry helpers.

    Options:
      --debug    Enable debug logging.
      --version  Show the version and exit.
      --help     Show this message and exit.

    Commands:
      upload  Upload Terraform module to the InfraHouse Terraform Registry

``ih-s3-reprepro``: manage Debian repository in S3
--------------------------------------------------

Manage Debian repository in an S3 bucket.

Basically, it's a cloud version of the good old ``reprepro``.

``ih-s3-reprepro`` uses ``reprepro`` underneath plus it adds wrappers around S3 and GPG.
The Debian repository is stored in an S3 bucket. ``ih-s3-reprepro`` mounts the S3 bucket it locally,
pulls a GPG private key from AWS's secretsmanager and configures the GPG home environment.

::

    $ ih-s3-reprepro --help
    Usage: ih-s3-reprepro [OPTIONS] COMMAND [ARGS]...

      Tool to manage deb packages to a Debian repository hosted in an S3 bucket.

    Options:
      --bucket TEXT                   AWS S3 bucket with a Debian repo  [required]
      --role-arn TEXT                 Assume this role for all AWS operations
      --gpg-key-secret-id TEXT        AWS secrets manager secret name that stores
                                      a GPG private key.
      --gpg-passphrase-secret-id TEXT
                                      AWS secrets manager secret name that stores
                                      a passphrase to the GPG key.
      --help                          Show this message and exit.

    Commands:
      check               Check for all needed files to be registered properly.
      checkpool           Check if all files in the pool are still in proper...
      deleteunreferenced  Remove all known files (and forget them) in the...
      dumpunreferenced    Print a list of all filed believed to be in the...
      includedeb          Include the given binary package.
      list                List all packages by the given name occurring in...
      remove              Delete all packages in the specified distribution,...

``ih-secrets``: access AWS Secrets Manager
------------------------------------------

The ``ih-secrets`` command works with
`AWS Secrets Manager <https://docs.aws.amazon.com/secretsmanager/latest/userguide/intro.html>`_.

You can list secrets.

.. code-block:: bash

    $ ih-secrets list
    +------------------------------------------------------+---------------------------------------------------------------------------------------------------------------------------+
    | Name                                                 | Description                                                                                                               |
    +======================================================+===========================================================================================================================+
    | GITHUB_TOKEN                                         | GitHub token with manage_runners:org permissions. Needed to register self-hosted runners.                                 |
    | flask_secret_key20240705183915732100000013           | Flask secret key                                                                                                          |
    | google_client20240705183915856300000015              | A JSON with Google OAuth Client ID                                                                                        |
    | keycloak_admin_credentials20240302224352142500000001 | A json with username/password keys with keycloak credentials                                                              |
    | keycloak_service20240303174856808900000002           | A JSON with username/password keys - MySQL account used by keycloak service                                               |
    | openvpn_ca_passphrase20240705183916567800000017      | OpenVPN CA Key Passphrase                                                                                                 |
    | packager-key-focal                                   | Signing GPG key for focal                                                                                                 |
    | packager-key-jammy                                   | Signing GPG key for jammy                                                                                                 |
    | packager-passphrase-focal                            | Passphrase for a signing GPG key for focal                                                                                |
    | packager-passphrase-jammy                            | Passphrase for a signing GPG key for jammy                                                                                |
    | rds!db-8b53b28e-6606-43d3-941d-62d6986747f9          | Secret associated with primary RDS DB instance: arn:aws:rds:us-west-1:493370826424:db:keycloak-20240303174857883700000006 |
    | registry_client_secret20240302203708051000000001     | Oauth2 credentials with Google                                                                                            |
    | smtp_credentials20240707192347968700000001           | SMTP credentials for Postfix smarthost                                                                                    |
    +------------------------------------------------------+---------------------------------------------------------------------------------------------------------------------------+


You can get a secret value.

.. code-block:: bash

    $ ih-secrets get keycloak_service20240303174856808900000002 | jq
    {
      "password": "******",
      "username": "keycloak_service"
    }


And, if your credentials allow updating the secret, you can set it's value.

.. code-block:: bash

    $ ih-secrets set --help
    Usage: ih-secrets set [OPTIONS] SECRET [PATH]...

      Set value to a secret.

      Optionally the value may be given via a local file specified by a path
      argument.

      ih-secrets set mysecret /path/to/file_with_value

      if the path is omitted, a user will be prompt for the value.

    Options:
      --help  Show this message and exit.


``ih-skeema``: run Skeema in CI/CD
----------------------------------

The ``ih-skeema`` command is a wrapper around a popular Skeema tool. The wrapper provides intergration with
AWS Secrets Manager to provide database credentials.

.. code-block:: bash

    $ ih-skeema --help
    Usage: ih-skeema [OPTIONS] COMMAND [ARGS]...

      Various Skeema (https://www.skeema.io/) helper commands. See ih-skeema
      --help for details.

    Options:
      --debug                    Enable debug logging.
      --skeema-path TEXT         Path to the skeema executable.  [default: skeema]
      --username TEXT            Username to connect to database host  [default:
                                 root]
      --password TEXT            Password for database user. By default, read from
                                 environment variable $MYSQL_PWD.
      --credentials-secret TEXT  If specified, read username and password from AWS
                                 secrets manager. The secret value must be a JSON
                                 with keys 'username' and 'password'.
      --version                  Show the version and exit.
      --help                     Show this message and exit.

    Commands:
      preflight  Report what a push would do and what it would cost.
      run        Run a skeema command.


``ih-skeema`` is designed to be used in CI/CD workflows. For example, here it runs skeema diff and publishes result
to a pull request.

.. code-block:: yaml

    jobs:
      check:
        runs-on: ["self-hosted", "Linux", "environment:sandbox", "skeema"]
        environment: "continuous-integration"
        steps:
          - uses: "actions/checkout@v4"

          - name: "Configure AWS Credentials"
            uses: "aws-actions/configure-aws-credentials@v2"
            with:
              role-to-assume: "${{ env.ROLE_GITHUB }}"
              role-session-name: "github-actions"
              aws-region: "${{ env.AWS_DEFAULT_REGION }}"

          - name: "Linters"
            run: |
              yamllint .github
              ih-github run ${{ github.repository }} ${{ github.event.pull_request.number }} \
              skeema lint --workspace docker

          - name: "Differences"
            run: |
              ih-github run ${{ github.repository }} ${{ github.event.pull_request.number }} \
              ih-skeema --credentials-secret ${{ env.CREDENTIALS_SECRET }} run diff sandbox || \
                ( RESULT=$? ; if [ $RESULT -gt 1 ]; then echo "Error occured"; exit $RESULT ; fi )

The same DDL can be a metadata-only change or hours of copying a table, depending on whether skeema hands it to
the ``alter-wrapper``, and the diff doesn't say which. ``ih-skeema preflight`` runs the diff and reports, for
every changed table, its size and whether skeema wraps it. It also reports tables and triggers an interrupted
``pt-online-schema-change`` left behind, ``Threads_running`` of every server, and a digest of the pending
changes. The report is Markdown, and exit codes follow ``skeema diff``: 0 for no differences, 1 for differences,
2 or more for errors.

.. code-block:: bash

    $ ih-skeema preflight --help
    Usage: ih-skeema preflight [OPTIONS] ENVIRONMENT

      Report what skeema push to ENVIRONMENT would do and what it would cost.

      Prints a Markdown report to stdout: for every table change, the table size
      and whether skeema hands it to the alter-wrapper; leftovers of an
      interrupted pt-online-schema-change; Threads_running of every server; the
      diff itself and its digest.

      Extra arguments go to skeema diff. Pass the ones the push will get, or the
      digest won't match.

      Exits with the codes skeema diff uses: 0 for no differences, 1 for
      differences, 2 or more for errors. The report is still printed when skeema
      diff fails.

    Options:
      --digest-file TEXT  Also write the digest of the pending changes to this
                          file, for ih-skeema run push --expect-digest.
      --help              Show this message and exit.

Pass the digest to ``ih-skeema run push --expect-digest`` to push only if nothing changed since the report was
approved. The digest detects a change but doesn't pin the changes: the push works out the diff again when it
runs.

.. code-block:: yaml

    jobs:
      preflight:
        runs-on: ["self-hosted", "Linux", "skeema"]
        outputs:
          digest: "${{ steps.preflight.outputs.digest }}"
        steps:
          - uses: "actions/checkout@v4"

          - id: "preflight"
            name: "Preflight"
            run: |
              ih-skeema --credentials-secret ${{ env.CREDENTIALS_SECRET }} \
                preflight production --digest-file digest >> "$GITHUB_STEP_SUMMARY" || \
                ( RESULT=$? ; if [ $RESULT -gt 1 ]; then exit $RESULT ; fi )
              echo "digest=$(cat digest)" >> "$GITHUB_OUTPUT"

      push:
        needs: "preflight"
        runs-on: ["self-hosted", "Linux", "skeema"]
        # Required reviewers of the environment approve the preflight report.
        environment: "production"
        steps:
          - uses: "actions/checkout@v4"

          - name: "Push"
            run: |
              ih-skeema --credentials-secret ${{ env.CREDENTIALS_SECRET }} \
                run push production --expect-digest ${{ needs.preflight.outputs.digest }}


Credits
~~~~~~~

This package was created with Cookiecutter_ and the `audreyr/cookiecutter-pypackage`_ project template.

.. _Cookiecutter: https://github.com/audreyr/cookiecutter
.. _`audreyr/cookiecutter-pypackage`: https://github.com/audreyr/cookiecutter-pypackage
.. _Tapir: https://github.com/PacoVK/tapir
