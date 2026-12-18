#!/usr/bin/env python3
"""Summarises what a grills.json refresh adds or removes, as markdown.

Used for both the commit message of a local update and the body of the pull
request the sync workflow opens, so that a definitions change says which models
and boards it affects rather than only that something changed.

Run with python3 -m scripts.grills_diff [--fields] <old.json> <new.json>

With --fields, it also gives the definition of each addition and every field
that changed on existing models and boards, grouping the ones that changed
identically. That is the input Claude summarises in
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
    """Returns one section of a definitions file, keyed by name.

    Files predating the split into `grills` and `control_boards` are a flat map
    of models, so treat one as its own grills section and as having no boards.
    """
    with open(path) as f:
        data: dict[str, Any] = json.load(f)
    if "grills" not in data:
        return data if section == "grills" else {}
    return data.get(section, {})


def _names(path: str, section: str) -> set[str]:
    """Returns the names in one section of a definitions file."""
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
    # No surrounding blank lines: the caller decides how this sits in a commit
    # message or a pull request body, and a trailing newline here would be
    # eaten by command substitution anyway, leaving the last bullet to run into
    # whatever follows it.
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
    """Returns the lines showing one field's change."""
    if old is _MISSING:
        return [f"Added: {json.dumps(new)}"]
    if new is _MISSING:
        return [f"Removed, was: {json.dumps(old)}"]
    if isinstance(old, str) and isinstance(new, str) and "\n" in old + new:
        # Parsing routines are whole JavaScript functions; show what moved
        # within one rather than both copies in full.
        diff = difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="")
        return ["````diff", *diff, "````"]
    return [f"Was: {json.dumps(old)}", f"Now: {json.dumps(new)}"]


def summarize_fields(old_path: str, new_path: str) -> str:
    """Returns every name and field changed, as markdown.

    Identical changes are reported once with the names they apply to, since a
    vendor schema change otherwise repeats itself for every model.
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
