"""
.. topic:: ``ih-plan has-changes``

    A ``ih-plan has-changes`` subcommand.

    See ``ih-plan has-changes --help`` for more details.
"""

import click

from infrahouse_toolkit.terraform.exceptions import IHPlanError
from infrahouse_toolkit.terraform.saved_plan import SavedPlan


@click.command(name="has-changes", short_help="Print true if a saved plan has changes, false if not.")
@click.argument("plan_file", type=click.Path(exists=True, dir_okay=False))
def cmd_has_changes(plan_file: str) -> None:
    """
    Print true if a saved Terraform plan has changes, false if not.

    PLAN_FILE is the file that terraform plan -out wrote. ih-plan has-changes reads its applyable with
    terraform show -json (Terraform 1.8 or later), and prints true or false and a newline on stdout, nothing else.
    A drift workflow keeps it as a step output. It assigns it first, so that a failure fails the step: bash -e
    doesn't stop for a command substitution that fails in echo's arguments, and would write drift= instead.

    \b
        drift="$(ih-plan has-changes tf.plan)"
        echo "drift=${drift}" >> "$GITHUB_OUTPUT"

    Run it in the directory where terraform plan made the plan, after terraform init: terraform show needs the
    providers installed there. It needs none of ih-plan's options and no backend file.

    terraform is the one on PATH. When hashicorp/setup-terraform installed its wrapper as terraform (TERRAFORM_CLI_PATH
    is set), it runs the real binary, TERRAFORM_CLI_PATH/terraform-bin, instead: the wrapper would store the plan,
    sensitive values included, as a step output. If TERRAFORM_CLI_PATH is set and holds no terraform-bin, it runs
    nothing and fails.

    The plan's JSON is never printed or logged. ih-plan has-changes exits 1, with the reason on stderr, when terraform
    can't be found or fails (its stderr is shown, never its stdout), or when what it prints has no applyable that is
    true or false.
    """
    try:
        has_changes = SavedPlan(plan_file).has_changes
    except IHPlanError as err:
        raise click.ClickException(str(err)) from err
    click.echo("true" if has_changes else "false")
