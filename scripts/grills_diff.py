#!/usr/bin/env python3
"""Shows, as markdown, the items that an update of grills.json adds or removes.

The commit message of a local update and the description of the pull request
from the update workflow both use this script. Thus, a change to the data
shows which models and boards it changes, not only that something changed.

Run with python3 -m scripts.grills_diff [--fields] <old.json> <new.json>

With --fields, it also shows the data of each new item, and each field that
changed on existing models and boards. Changes that are the same are shown
together. Claude writes a summary of this output in
.github/workflows/describe-grills-pr.yml.
"""

import difflib
import json
import sys
from collections.abc import Iterator
from typing import Any

SECTIONS = (("grill models", "grills"), ("control boards", "control_boards"))


_MISSING = object()


def _section(path: str, section: str) -> dict[str, Any]:
    """Returns one section of a data file, with the name as the key.

    Files from before the split into `grills` and `control_boards` are one flat
    dict of models. For those files, use the full file as the grills section, with
    no boards.
    """
    with open(path) as f:
        data: dict[str, Any] = json.load(f)
    if "grills" not in data:
        return data if section == "grills" else {}
    return data.get(section, {})


def _names(path: str, section: str) -> set[str]:
    """Returns the names in one section of a data file."""
    return set(_section(path, section))


def summarize(old_path: str, new_path: str) -> str:
    """Returns a markdown summary of the names added and removed."""
    lines: list[str] = []
    for title, section in SECTIONS:
        old, new = _names(old_path, section), _names(new_path, section)
        for heading, names in (
            (f"### Adds {title}", sorted(new - old)),
            (f"### Removes {title}", sorted(old - new)),
        ):
            if names:
                lines += [heading, ""]
                lines += [f"* {name}" for name in names]
                lines += [""]
    # Do not add blank lines before or after. The caller decides the layout in
    # a commit message or a pull request description. Also, shell command
    # substitution removes a newline at the end. Then the last list item would
    # join the text after it.
    return "\n".join(lines).strip()


def _changes(old: Any, new: Any, path: str = "") -> Iterator[tuple[str, Any, Any]]:
    """Yields the path, old value and new value of each field that differs."""
    if isinstance(old, dict) and isinstance(new, dict):
        for key in sorted(old.keys() | new.keys()):
            yield from _changes(
                old.get(key, _MISSING),
                new.get(key, _MISSING),
                f"{path}.{key}" if path else key,
            )
    elif old is _MISSING or new is _MISSING or old != new:
        yield path, old, new


def _describe(old: Any, new: Any) -> list[str]:
    """Returns the lines that show the change to one field."""
    if old is _MISSING:
        return [f"Added: {json.dumps(new)}"]
    if new is _MISSING:
        return [f"Removed, was: {json.dumps(old)}"]
    if isinstance(old, str) and isinstance(new, str) and "\n" in old + new:
        # Parsing code is a full JavaScript function. Show only the lines that
        # changed, not the two full copies.
        diff = difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="")
        return ["````diff", *diff, "````"]
    return [f"Was: {json.dumps(old)}", f"Now: {json.dumps(new)}"]


def summarize_fields(old_path: str, new_path: str) -> str:
    """Returns, as markdown, each name and field that changed.

    The code shows each change only one time, with the names that it applies
    to. If not, a change to the vendor's data format would repeat for each
    model.
    """
    lines: list[str] = []
    if names := summarize(old_path, new_path):
        lines += [names, ""]
    for title, section in SECTIONS:
        old, new = _section(old_path, section), _section(new_path, section)
        shared = sorted(old.keys() & new.keys())
        for name in sorted(new.keys() - old.keys()):
            definition = json.dumps(new[name], indent=2)
            lines += [f"### Definition of added `{name}`", ""]
            lines += ["````json", definition, "````", ""]
        groups: dict[tuple[str, ...], list[str]] = {}
        for name in shared:
            for path, before, after in _changes(old[name], new[name]):
                groups.setdefault((path, *_describe(before, after)), []).append(name)
        if not groups:
            continue
        lines += [f"### Changes {title}", ""]
        for (path, *description), affected in groups.items():
            count = f"{len(affected)} of the {len(shared)} in both versions"
            lines += [f"#### `{path}` ({count})", "", *description, ""]
            if len(affected) < len(shared):
                lines += [f"Affects: {', '.join(affected)}", ""]
    return "\n".join(lines).strip()


if __name__ == "__main__":
    args = sys.argv[1:]
    render = summarize
    if args and args[0] == "--fields":
        render = summarize_fields
        args = args[1:]
    if len(args) != 2:
        sys.exit(f"usage: {sys.argv[0]} [--fields] <old.json> <new.json>")
    if summary := render(*args):
        print(summary)
