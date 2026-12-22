#!/usr/bin/env python3
"""Prepares the Release Drafter notes for Claude, and makes the final notes.

The Release Drafter output is the correct list of the merged changes. Thus,
the script keeps it with no changes (also the credits), below the summary
that Claude writes.
"""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

# Dependabot puts full changelogs from other projects into its descriptions.
MAX_BODY_CHARS = 4000

_PR_RE = re.compile(r"^\* .*\(#(\d+)\)", re.MULTILINE)
_TITLE_RE = re.compile(r"\A\s*## What.s Changed\s*")


def pr_numbers(notes: str) -> list[int]:
    """Returns the pull requests in the Release Drafter notes, in order."""
    return [int(n) for n in _PR_RE.findall(notes)]


def describe_pr(pr: dict[str, Any]) -> str:
    """Formats one pull request (from `gh pr view`) for Claude."""
    labels = ", ".join(label["name"] for label in pr["labels"]) or "none"
    files = "\n".join(f"- {f['path']}" for f in pr["files"])
    body = pr["body"].strip()
    if pr["author"]["login"] == "app/dependabot":
        body = "(dependency update; description omitted)"
    elif len(body) > MAX_BODY_CHARS:
        body = body[:MAX_BODY_CHARS] + "\n(truncated)"
    return (
        f"# #{pr['number']}: {pr['title']}\n\n"
        f"Labels: {labels}\n\nFiles:\n{files}\n\nDescription:\n\n{body}\n"
    )


def assemble(summary: str, notes: str) -> str:
    """Puts the Claude summary above the list of pull requests (which is collapsed)."""
    changes = _TITLE_RE.sub("", notes.replace("\r\n", "\n")).strip()
    return (
        f"{summary.strip()}\n\n"
        "<details>\n<summary>Merged pull requests</summary>\n\n"
        f"{changes}\n\n</details>\n"
    )


def _fetch_pr(number: int) -> dict[str, Any]:
    fields = "number,title,author,labels,files,body"
    result = subprocess.run(
        ["gh", "pr", "view", str(number), "--json", fields],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    )
    pr: dict[str, Any] = json.loads(result.stdout)
    return pr


def main() -> None:
    """Script entrypoint."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    collect = commands.add_parser("collect", help="describe the merged pull requests")
    collect.add_argument("notes", type=Path)
    build = commands.add_parser("assemble", help="combine the summary and the notes")
    build.add_argument("summary", type=Path)
    build.add_argument("notes", type=Path)
    args = parser.parse_args()

    notes = args.notes.read_text()
    if args.command == "collect":
        prs = (describe_pr(_fetch_pr(n)) for n in pr_numbers(notes))
        sys.stdout.write("\n".join(prs))
    else:
        sys.stdout.write(assemble(args.summary.read_text(), notes))


if __name__ == "__main__":
    main()
