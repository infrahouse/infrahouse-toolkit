"""
Read a Terraform state on stdin and write it to stdout with a deposed object added to ``terraform_data.deposed``.

regenerate.sh runs it after the apply of this stage, as ``terraform state pull | edit-state.py | terraform state push``.
"""

import json
import sys

DEPOSED_KEY = "0badc0de"


def main() -> None:
    """Add a deposed copy of the current object of terraform_data.deposed, and bump the serial."""
    state = json.load(sys.stdin)
    for resource in state["resources"]:
        if resource["type"] == "terraform_data" and resource["name"] == "deposed":
            deposed = json.loads(json.dumps(resource["instances"][0]))
            deposed["deposed"] = DEPOSED_KEY
            deposed["attributes"]["id"] = "deposed-object"
            resource["instances"].append(deposed)
    state["serial"] += 1
    json.dump(state, sys.stdout)


if __name__ == "__main__":
    main()
