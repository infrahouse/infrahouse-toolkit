"""
Output of ``ih-aws resources list``: the resources that
:func:`~infrahouse_toolkit.aws.resource_discovery.find_resources_by_tags` found, as a table, JSON or bare ARNs.

A resource no class can check (``has_resource_class`` ``False``) may already be deleted: :data:`NOT_CHECKED_NOTE`
says so wherever such resources are listed, here and in ``ih-aws resources delete``.
"""

import json
from typing import Dict, List

from tabulate import tabulate

from infrahouse_toolkit.aws.resource_discovery import parse_arn

# What ``ih-aws resources`` says of the resources no class can check: the Tagging API may return them after they
# are deleted, so they aren't reported as left over.
NOT_CHECKED_NOTE = (
    "They may already be deleted: the Resource Groups Tagging API keeps returning some resources after they are gone."
)


def _parse_service_and_type(arn: str) -> str:
    """
    Extract a short ``service/type`` label from an ARN.

    :param arn: Amazon Resource Name.
    :return: Human-readable service/type string (e.g. ``ec2/instance``).
    """
    parsed = parse_arn(arn)
    if not parsed:
        return "unknown"
    service = parsed["service"]
    resource_type = parsed["resource_type"]
    if resource_type:
        return f"{service}/{resource_type}"
    return service


def format_resources_table(resources: List[Dict], show_deleted: bool = False, show_tags: bool = True) -> str:
    """
    Format discovered resources as ``tabulate`` grid tables.

    When *show_tags* is ``True`` the output includes a Tags column with
    JSON-formatted tag key/value pairs, similar to ``ih-ec2 list --tags``.

    The resources no class can check (``has_resource_class`` ``False``)
    come last, in a table of their own, under a heading that says they
    may already be deleted.

    :param resources: List of resource dicts from :func:`find_resources_by_tags`.
    :param show_deleted: Include stale/deleted resources in the output.
    :param show_tags: Include a Tags column in the table.
    :return: Formatted string ready for printing.
    """
    selected = resources if show_deleted else [r for r in resources if r["exists"]]
    if not selected:
        return "No resources found."

    headers = ["Service/Type", "ARN"]
    if show_tags:
        headers.append("Tags")

    not_checked = [r for r in selected if not r.get("has_resource_class", True)]
    groups = [
        ("", [r for r in selected if r.get("has_resource_class", True)]),
        (
            f"Not checked ({len(not_checked)}): no resource class to check whether they exist.\n{NOT_CHECKED_NOTE}\n",
            not_checked,
        ),
    ]
    parts: List[str] = []
    for heading, group in groups:
        if not group:
            continue
        rows: List[list] = []
        for resource in sorted(group, key=lambda r: r["arn"]):
            row = [
                _parse_service_and_type(resource["arn"]),
                resource["arn"],
            ]
            if show_tags:
                row.append(
                    json.dumps(dict(sorted(resource["tags"].items())), indent=4),
                )
            rows.append(row)
        parts.append(heading + tabulate(rows, headers=headers, tablefmt="grid" if show_tags else "outline"))
    return "\n\n".join(parts)


def format_resources_json(resources: List[Dict], show_deleted: bool = False) -> str:
    """
    Format discovered resources as JSON.

    Each resource keeps its ``has_resource_class``: ``False`` for one no
    class can check, which may already be deleted.

    :param resources: List of resource dicts from :func:`find_resources_by_tags`.
    :param show_deleted: Include stale/deleted resources in the output.
    :return: JSON string.
    """
    if show_deleted:
        return json.dumps(resources, indent=2)
    return json.dumps([r for r in resources if r["exists"]], indent=2)


def format_resources_arns(resources: List[Dict], show_deleted: bool = False) -> str:
    """
    Format discovered resources as bare ARNs, one per line.

    The resources no class can check are listed too: they may exist.

    :param resources: List of resource dicts from :func:`find_resources_by_tags`.
    :param show_deleted: Include stale/deleted resources in the output.
    :return: Newline-separated ARN string.
    """
    selected = resources if show_deleted else [r for r in resources if r["exists"]]
    return "\n".join(r["arn"] for r in selected)
