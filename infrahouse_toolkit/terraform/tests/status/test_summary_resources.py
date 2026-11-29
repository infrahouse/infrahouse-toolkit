from os import path as osp

from infrahouse_toolkit.terraform import parse_plan
from infrahouse_toolkit.terraform.backends.s3backend import TFS3Backend
from infrahouse_toolkit.terraform.status import RunOutput, RunResult, TFStatus
from infrahouse_toolkit.terraform.tests.markdown import PipeTable


def test_summary_resources():
    counts, resources = parse_plan(
        open(osp.join(osp.dirname(osp.realpath(__file__)), "../plans/plan-0-0-0.stdout")).read(),
    )
    status = TFStatus(
        TFS3Backend("foo_backet", "path/to/tf.state"),
        True,
        counts,
        RunOutput("no stdout", "no stderr"),
        affected_resources=resources,
    )
    print("")
    print(status.summary_resources)


BACKEND = TFS3Backend("foo_backet", "path/to/tf.state")


def test_summary_resources_add_change_destroy():
    """A plan that only adds, changes and destroys renders the table earlier versions did."""
    status = TFStatus(
        BACKEND,
        True,
        RunResult(1, 1, 1),
        RunOutput(None, None),
        affected_resources=RunResult(["a"], ["b"], ["c"]),
    )
    assert status.summary_resources == (
        "|  Action  | Resources   |\n"
        "|:--------:|:------------|\n"
        "|    🟢    | `a`         |\n"
        "|    🟡    | `b`         |\n"
        "|    🔴    | `c`         |"
    )


def test_summary_resources_one_row_per_resource():
    """
    A resource with two actions, replaced or imported and updated, is one row with both markers, in the order of
    Terraform's Plan line. Rows keep the order of the lists: added, changed, destroyed, imported, forgotten.
    """
    status = TFStatus(
        BACKEND,
        True,
        RunResult(2, 2, 2, 2, 1),
        RunOutput(None, None),
        affected_resources=RunResult(
            add=["replaced", "added"],
            change=["imported_and_updated", "changed"],
            destroy=["replaced", "destroyed"],
            import_=["imported_and_updated", "imported"],
            forget=["forgotten"],
        ),
    )
    assert [(row["Action"], row["Resources"]) for row in PipeTable(status.summary_resources).rows] == [
        ("🟢🔴", "`replaced`"),
        ("🟢", "`added`"),
        ("🔵🟡", "`imported_and_updated`"),
        ("🟡", "`changed`"),
        ("🔴", "`destroyed`"),
        ("🔵", "`imported`"),
        ("🟣", "`forgotten`"),
    ]


def test_summary_resources_deposed_objects():
    """Deposed objects at the address of a current object are rows of their own."""
    status = TFStatus(
        BACKEND,
        True,
        RunResult(0, 1, 2, 0, 0),
        RunOutput(None, None),
        affected_resources=RunResult(
            [],
            ["terraform_data.web"],
            ["terraform_data.web (deposed object aaaaaaaa)", "terraform_data.web (deposed object bbbbbbbb)"],
            [],
            [],
        ),
    )
    assert [(row["Action"], row["Resources"]) for row in PipeTable(status.summary_resources).rows] == [
        ("🟡", "`terraform_data.web`"),
        ("🔴", "`terraform_data.web (deposed object aaaaaaaa)`"),
        ("🔴", "`terraform_data.web (deposed object bbbbbbbb)`"),
    ]
