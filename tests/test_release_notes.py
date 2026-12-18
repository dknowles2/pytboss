"""Tests for scripts/release_notes.py."""

from typing import Any

from scripts import release_notes

NOTES = """## What’s Changed
## 🐞 Bug fixes

* Revert "Fix a thing (#12)" (#34) @someone
* Fix another thing (#35) @someone, @claude

## 🧩 Dependency updates

* Bump ruff from 1 to 2 (#36) [@dependabot[bot]](https://github.com/apps/dependabot)
"""


def _pr(**overrides: Any) -> dict[str, Any]:
    return {
        "number": 35,
        "title": "Fix another thing",
        "author": {"login": "someone"},
        "labels": [{"name": "bug"}],
        "files": [{"path": "pytboss/api.py"}],
        "body": "Why it broke.",
    } | overrides


def test_pr_numbers_ignores_numbers_quoted_in_titles() -> None:
    assert release_notes.pr_numbers(NOTES) == [34, 35, 36]


def test_pr_numbers_no_changes() -> None:
    assert release_notes.pr_numbers("## What’s Changed\n* No changes\n") == []


def test_describe_pr() -> None:
    text = release_notes.describe_pr(_pr())
    assert "#35: Fix another thing" in text
    assert "Labels: bug" in text
    assert "- pytboss/api.py" in text
    assert "Why it broke." in text


def test_describe_pr_omits_dependabot_changelogs() -> None:
    pr = _pr(author={"login": "app/dependabot"}, body="upstream changelog")
    assert "upstream changelog" not in release_notes.describe_pr(pr)


def test_describe_pr_truncates_long_bodies() -> None:
    text = release_notes.describe_pr(_pr(body="x" * 10_000))
    assert text.count("x") <= release_notes.MAX_BODY_CHARS + 1
    assert "(truncated)" in text


def test_assemble_keeps_every_entry_and_drops_the_title() -> None:
    body = release_notes.assemble("All better.\n", NOTES.replace("\n", "\r\n"))
    assert body.startswith("All better.\n\n<details>\n")
    assert body.endswith("\n\n</details>\n")
    assert "What’s Changed" not in body
    for line in NOTES.splitlines()[1:]:
        assert line in body
