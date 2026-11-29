import pytest

from infrahouse_toolkit.terraform.backends.s3backend import TFS3Backend
from infrahouse_toolkit.terraform.status import RunOutput, RunResult, TFStatus
from infrahouse_toolkit.terraform.tests.markdown import PipeTable


def test_summary_counts():
    status = TFStatus(
        TFS3Backend("foo_backet", "path/to/tf.state"),
        True,
        RunResult(1, 1, 1),
        RunOutput("no stdout", "no stderr"),
        affected_resources=RunResult(["a"], ["b"], ["c"]),
    )
    print("")
    print(status.summary_counts)
    status.success = False
    print("")
    print(status.summary_counts)


def test_summary_counts_none():
    status = TFStatus(
        TFS3Backend("foo_backet", "path/to/tf.state"),
        True,
        RunResult(None, None, None),
        RunOutput("no stdout", "no stderr"),
        affected_resources=RunResult(None, None, None),
    )
    assert status.success is True
    print("")
    print(status.summary_counts)


BACKEND = TFS3Backend("foo_backet", "path/to/tf.state")


@pytest.mark.parametrize("import_, forget", [(None, None), (0, 0)])
def test_summary_counts_without_imports_or_forgets(import_, forget):
    """A plan that imports and forgets nothing renders the table earlier versions did."""
    status = TFStatus(BACKEND, True, RunResult(1, 2, 3, import_, forget), RunOutput(None, None))
    assert status.summary_counts == TFStatus(BACKEND, True, RunResult(1, 2, 3), RunOutput(None, None)).summary_counts
    table = PipeTable(status.summary_counts)
    assert table.headers == ["Success", "🟢 Add", "🟡 Change", "🔴 Destroy"]
    assert table.rows == [{"Success": "✅", "🟢 Add": "1", "🟡 Change": "2", "🔴 Destroy": "3"}]


def test_summary_counts_imports():
    """
    Imports get a column, first, as in Terraform's Plan line, and every count stays under its own label
    (infrahouse/infrahouse-toolkit#250).
    """
    table = PipeTable(TFStatus(BACKEND, True, RunResult(2, 3, 4, 1, 0), RunOutput(None, None)).summary_counts)
    assert table.headers == ["Success", "🔵 Import", "🟢 Add", "🟡 Change", "🔴 Destroy"]
    assert table.rows == [{"Success": "✅", "🔵 Import": "1", "🟢 Add": "2", "🟡 Change": "3", "🔴 Destroy": "4"}]


def test_summary_counts_forgets():
    """Forgets get a column, last, as in OpenTofu's Plan line."""
    table = PipeTable(TFStatus(BACKEND, True, RunResult(1, 0, 0, 0, 2), RunOutput(None, None)).summary_counts)
    assert table.headers == ["Success", "🟢 Add", "Change", "Destroy", "🟣 Forget"]
    assert table.rows == [{"Success": "✅", "🟢 Add": "1", "Change": "0", "Destroy": "0", "🟣 Forget": "2"}]


def test_summary_counts_imports_failed_plan():
    """When the plan failed, no count is shown, the import count neither."""
    table = PipeTable(TFStatus(BACKEND, False, RunResult(2, 3, 4, 1, 0), RunOutput(None, None)).summary_counts)
    assert table.headers == ["Success", "Import", "Add", "Change", "Destroy"]
    assert table.rows == [{"Success": "❌", "Import": "❔", "Add": "❔", "Change": "❔", "Destroy": "❔"}]
