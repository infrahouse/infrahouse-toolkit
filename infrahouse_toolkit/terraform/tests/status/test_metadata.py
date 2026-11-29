import base64
import json

from infrahouse_toolkit.terraform.backends import TFS3Backend
from infrahouse_toolkit.terraform.status import RunOutput, RunResult, TFStatus


def test_metadata():
    backend = TFS3Backend("foo_backet", "path/to/tf.state")
    status = TFStatus(backend, True, RunResult(1, 2, 3), RunOutput("no stdout", "no stderr"))
    assert isinstance(status.metadata, str)
    assert json.loads(base64.b64decode(status.metadata))[backend.id]["add"] == 1
    assert json.loads(base64.b64decode(status.metadata))[backend.id]["change"] == 2
    assert json.loads(base64.b64decode(status.metadata))[backend.id]["destroy"] == 3


def test_metadata_import_forget():
    """The metadata has the import and forget counts."""
    backend = TFS3Backend("foo_backet", "path/to/tf.state")
    status = TFStatus(backend, True, RunResult(2, 3, 4, 1, 5), RunOutput(None, None))
    assert json.loads(base64.b64decode(status.metadata)) == {
        backend.id: {"success": True, "add": 2, "change": 3, "destroy": 4, "import": 1, "forget": 5}
    }
