"""
Module for helper functions to deal with Terraform.
"""

import json
import os
import re
import time
from base64 import b64decode
from contextlib import contextmanager
from logging import getLogger
from subprocess import PIPE, CalledProcessError, Popen

from infrahouse_toolkit import DEFAULT_OPEN_ENCODING
from infrahouse_toolkit.terraform.backends import get_backend
from infrahouse_toolkit.terraform.exceptions import IHParseError
from infrahouse_toolkit.terraform.status import RunOutput, RunResult, TFStatus, decolor

DEFAULT_PROGRESS_INTERVAL = 10
LOG = getLogger()

# How Terraform says a plan has no changes, and prints no Plan line (internal/command/jsonformat/plan.go).
NO_CHANGES = (
    "No changes. Infrastructure is up-to-date.",  # Terraform before 0.15
    "No changes. Your infrastructure matches the configuration.",
    "No changes. Your infrastructure still matches the configuration.",  # terraform plan -refresh-only
    "No changes. No objects need to be destroyed.",  # terraform plan -destroy
)
# What Terraform says instead of a Plan line when only outputs change: no resource has an action. Terraform wraps it
# to the terminal's width.
OUTPUTS_ONLY = (
    "You can apply this plan to save these new output values to the Terraform state, without changing any real"
    " infrastructure."
)
# One of those messages, as Terraform prints it: on lines of its own, unindented. A resource's value that reads like
# one is indented, or has more around it on its line, so it doesn't match.
RE_NO_ACTIONS = re.compile(
    "|".join(
        [f"^{re.escape(message)}$" for message in NO_CHANGES]
        + ["^" + "[ \n]".join(map(re.escape, OUTPUTS_ONLY.split(" "))) + "$"]
    ),
    re.MULTILINE,
)

# The heading of the list of actions, as Terraform prints it: a line of its own, unindented. An output's or a resource's
# value with the same words is indented, or shares its line.
RE_ACTIONS_HEADING = re.compile(r"^Terraform will perform the following actions:$", re.MULTILINE)

# A count in the Plan line, by its label: "Plan: 1 to import, 2 to add, 3 to change, 4 to destroy."
RE_PLAN_COUNT = re.compile(r"(\d+) to (import|add|change|destroy|forget)\b")

# What a resource's header in "Terraform will perform the following actions" says, and the actions Terraform counts it
# in (internal/command/jsonformat/plan.go). A replacement is one to add and one to destroy.
RESOURCE_HEADER_ACTIONS = {
    "will be created": ("add",),
    "will be updated in-place": ("change",),
    "will be destroyed": ("destroy",),
    "must be replaced": ("add", "destroy"),
    "is tainted, so must be replaced": ("add", "destroy"),
    "will be replaced, as requested": ("add", "destroy"),
    "will be replaced due to changes in replace_triggered_by": ("add", "destroy"),
    "will be imported": ("import_",),
    "will no longer be managed by Terraform, but will not be destroyed": ("forget",),
    "will be removed from Terraform state, but will not be destroyed": ("forget",),
    "must be replaced, but the existing object will not be destroyed": ("add", "forget"),
}

# A resource's header, e.g. "  # aws_s3_bucket.logs will be created". Terraform indents most headers by two spaces and
# those of forgotten objects by one; the lines of a resource's body are indented more, so a value that reads like a
# header isn't taken for one.
RE_RESOURCE_HEADER = re.compile(
    r"^ {1,2}# (?P<address>.+?) (?P<action>" + "|".join(map(re.escape, RESOURCE_HEADER_ACTIONS)) + r")$"
)
# A note under a resource's header, e.g. "  # (moved from aws_s3_bucket.old)".
RE_RESOURCE_NOTE = re.compile(r"^ {1,2}# \(")
# The note under the header of a resource that's imported and also updated or replaced.
RE_IMPORTED_FROM = re.compile(r'^  # \((?:imported from ".*"|will be imported first)\)$')


def parse_comment(comment_text: str) -> TFStatus:
    """
    Given a text comment try to instantiate a Terraform status out of it.
    Not any comment can yield a status, obviously.
    A comment with the status will have a metadata in its content::

        <details><summary><i>metadata</i></summary>

    If parser failed because the comment doesn't have the status
    then the function will raise an exception.

    :param comment_text: Comment text.
    :return: Terraform status.
    :rtype: TFStatus
    :raise IHParseError: When the comment text doesn't contain a status.
    """
    try:
        comment_as_lines = [line.strip() for line in comment_text.split("\n")]
        metadata_index = comment_as_lines.index("<details><summary><i>metadata</i></summary>")
        for idx in range(metadata_index, len(comment_as_lines)):
            if comment_as_lines[idx].startswith("```"):
                metadata = json.loads(b64decode(comment_as_lines[idx + 1].strip("`")))
                backend_url = list(metadata)[0]
                return TFStatus(
                    get_backend(backend_url),
                    success=metadata[backend_url]["success"],
                    run_result=RunResult(
                        metadata[backend_url]["add"],
                        metadata[backend_url]["change"],
                        metadata[backend_url]["destroy"],
                        # A comment that ih-plan 2.70.0 or earlier posted has neither: they're unknown.
                        metadata[backend_url].get("import"),
                        metadata[backend_url].get("forget"),
                    ),
                    run_output=RunOutput(None, None),
                )
    except (ValueError, AttributeError) as err:
        raise IHParseError(f"Failed to parse comment: {comment_text}") from err

    raise IHParseError(f"Failed to parse comment: {comment_text}")


def parse_plan(output) -> (RunResult, RunResult):
    """
    Parse a string given by output and return a tuple with execution plan.

    This reads the text of ``terraform plan``, which Terraform doesn't promise to keep the same. ``ih-plan publish
    --tf-plan-file`` reads ``terraform show -json`` instead, see :py:class:`TFJSONPlan`; this is its fallback.

    Credit for a regexp removing colors from text:
    https://stackoverflow.com/questions/14693701/how-can-i-remove-the-ansi-escape-sequences-from-a-string-in-python

    :param output: Output of terraform plan command.
    :type output: str
    :return: Two tuples. One tuple with number of changes (add, change, destroy, import, forget).
        Another - with list of to be added/changed/destroyed/imported/forgotten resources.
        A replaced resource is in both add and destroy, as Terraform counts it.
    :rtype: RunResult, RunResult
    :raise IHParseError: If the output has a Plan line without its add, change and destroy counts.

    The counts and the lists are None, unknown, when the output has no Plan line and doesn't say there are no changes:
    when planning failed, for one.
    """
    counts = RunResult(None, None, None)
    resources = RunResult(None, None, None)

    if output is None:
        return counts, resources

    # Every check below is of a line as Terraform prints it, so the line endings are made "\n".
    output = "\n".join(decolor(output).splitlines())

    heading = RE_ACTIONS_HEADING.search(output)
    if heading is None:
        # Terraform lists the actions with a Plan line, or says there are none. Its list, when it prints one, comes
        # first: a value in it can read like "No changes."
        if RE_NO_ACTIONS.search(output):
            return RunResult(0, 0, 0, 0, 0), RunResult([], [], [], [], [])
        return counts, resources

    affected = {action: [] for action in RunResult._fields}
    printed_counts = None
    # The resource whose header was the last line, but for its notes: "(imported from ...)" follows it.
    address = None
    for line in output[heading.end() :].splitlines():
        if line.startswith("::debug::"):
            continue

        header = RE_RESOURCE_HEADER.match(line)
        if line.startswith("Plan: "):
            printed_counts = {action: int(count) for count, action in RE_PLAN_COUNT.findall(line)}
            if not {"add", "change", "destroy"} <= set(printed_counts):
                raise IHParseError(
                    f"The Plan line {line.strip()!r} doesn't have the counts to add, to change and to destroy."
                )
            # The list of actions ends with it. Outputs and warnings follow.
            break
        if header:
            # A deposed object's address keeps its key, "aws_instance.web (deposed object 1a2b3c4d)", as Terraform
            # prints it, so two deposed objects at one address stay two.
            address = header["address"]
            for action in RESOURCE_HEADER_ACTIONS[header["action"]]:
                affected[action].append(address)
        elif RE_IMPORTED_FROM.match(line) and address:
            affected["import_"].append(address)
        elif not RE_RESOURCE_NOTE.match(line):
            address = None

    if printed_counts is None:
        # The output stops before the Plan line: what it lists may not be all.
        return counts, resources

    counts = RunResult(
        printed_counts["add"],
        printed_counts["change"],
        printed_counts["destroy"],
        # Terraform prints "N to import" only when N isn't 0.
        printed_counts.get("import", 0),
        # Terraform never prints forgets, OpenTofu prints "N to forget" when N isn't 0.
        printed_counts.get("forget", len(affected["forget"])),
    )
    return counts, RunResult(**affected)


@contextmanager
def terraform_apply(
    path,
    destroy_after=True,
    json_output=False,
    var_file="terraform.tfvars",
    enable_trace=False,
):
    """
    Run terraform init and apply, then return a generator.
    If destroy_after is True, run terraform destroy afterward.

    :param path: Path to directory with terraform module.
    :type path: str
    :param destroy_after: Run terraform destroy after context it returned back.
    :type destroy_after: bool
    :param json_output: Yield terraform output result as a dict (available in the context)
    :type json_output: bool
    :param var_file: Path to a file with terraform variables.
    :type var_file: str
    :param enable_trace: If True, it will run ``terraform`` with ``TF_LOG=JSON`` and
        save the terraform trace in ``tf-apply-trace.txt`` and ``tf-destroy-trace.txt``.
        Useful if you want to find out what API calls terraform makes and for other
        debugging.
    :type enable_trace: bool
    :return: If json_output is true then yield the result from terraform_output otherwise nothing.
        Use it in the ``with`` block.
    :raise CalledProcessError: if either of terraform commands (except ``terraform destroy``)
        exits with non-zero.
    """
    cmds = [
        ["terraform", "init", "-no-color"],
        ["terraform", "get", "-update=true", "-no-color"],
        [
            "terraform",
            "apply",
            f"-var-file={var_file}",
            "-input=false",
            "-auto-approve",
        ],
    ]
    env = dict(os.environ)
    if enable_trace:
        env["TF_LOG"] = "JSON"
    try:
        for cmd in cmds:
            stderr = open("tf-apply-trace.txt", "w", encoding=DEFAULT_OPEN_ENCODING) if enable_trace else None
            ret, cout, cerr = execute(cmd, stdout=None, stderr=stderr, cwd=path, env=env)
            if ret:
                raise CalledProcessError(returncode=ret, cmd=" ".join(cmd), output=cout, stderr=cerr)
        if json_output:
            yield terraform_output(path)
        else:
            yield

    finally:
        if destroy_after:
            stderr = open("tf-destroy-trace.txt", "w", encoding=DEFAULT_OPEN_ENCODING) if enable_trace else None
            execute(
                [
                    "terraform",
                    "destroy",
                    f"-var-file={var_file}",
                    "-input=false",
                    "-auto-approve",
                ],
                stdout=None,
                stderr=stderr,
                cwd=path,
                env=env,
            )


def terraform_output(path):
    """
    Run terraform output and return the json results as a dict.

    :param path: Path to directory with terraform module.
    :type path: str
    :return: dict from terraform output
    :rtype: dict
    """
    cmd = ["terraform", "output", "-json"]
    ret, cout, cerr = execute(cmd, stdout=PIPE, stderr=None, cwd=path)
    if ret:
        raise CalledProcessError(returncode=ret, cmd=" ".join(cmd), output=cout, stderr=cerr)
    return json.loads(cout)


def execute(
    cmd,
    stdout=PIPE,
    stderr=PIPE,
    cwd=None,
    env=None,
):
    """
    Execute a command and return a tuple with return code, STDOUT and STDERR.

    :param cmd: Command.
    :type cmd: list
    :param stdout: Where to send stdout. Default PIPE.
    :type stdout: int, None
    :param stderr: Where to send stdout. Default PIPE.
    :type stderr: int, None
    :param cwd: Working directory.
    :type cwd: str
    :param env: Dictionary with environment for the process.
    :type env: dict
    :return: Tuple (return code, STDOUT, STDERR)
    :rtype: tuple
    """
    LOG.info("Executing: %s", " ".join(cmd))
    with Popen(cmd, stdout=stdout, stderr=stderr, cwd=cwd, env=env) as proc:
        last_checking = time.time()
        while True:
            if proc.poll() is not None:
                break
            if time.time() - last_checking > DEFAULT_PROGRESS_INTERVAL:
                LOG.info("Still waiting for process to complete.")
                last_checking = time.time()
            time.sleep(1)

        cout, cerr = proc.communicate()
        return proc.returncode, cout, cerr
