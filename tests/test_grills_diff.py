import json
from pathlib import Path
from typing import Any

import pytest

from scripts.grills_diff import summarize, summarize_fields


@pytest.fixture
def write(tmp_path: Path):
    def _write(name: str, grills: dict[str, Any], boards: dict[str, Any]) -> str:
        path = tmp_path / name
        path.write_text(json.dumps({"grills": grills, "control_boards": boards}))
        return str(path)

    return _write


def test_fields_groups_identical_changes(write):
    old = write("old", {"A": {"x": 1}, "B": {"x": 1}}, {})
    new = write("new", {"A": {"x": 1, "y": None}, "B": {"x": 1, "y": None}}, {})

    assert summarize(old, new) == ""
    assert summarize_fields(old, new) == (
        "### Changes grill models\n\n"
        "#### `y` (2 of the 2 in both versions)\n\n"
        "Added: null"
    )


def test_fields_names_the_models_when_only_some_change(write):
    old = write("old", {"A": {"x": 1}, "B": {"x": 1}}, {})
    new = write("new", {"A": {"x": 2}, "B": {"x": 1}}, {})

    result = summarize_fields(old, new)
    assert "Was: 1\nNow: 2" in result
    assert "Affects: A" in result


def test_fields_distinguishes_removed_from_null(write):
    old = write("old", {"A": {"x": None, "y": 1}}, {})
    new = write("new", {"A": {"y": None}}, {})

    result = summarize_fields(old, new)
    assert "Removed, was: null" in result
    assert "Was: 1\nNow: null" in result


def test_fields_diffs_nested_javascript(write):
    old = write("old", {}, {"PBL": {"cmds": {"f": "a;\nb;\n"}}})
    new = write("new", {}, {"PBL": {"cmds": {"f": "a;\nc;\n"}}})

    result = summarize_fields(old, new)
    assert "#### `cmds.f`" in result
    assert "-b;\n+c;" in result


def test_fields_includes_added_and_removed_names(write):
    old = write("old", {"A": {}}, {})
    new = write("new", {"B": {"min_temp": "180"}}, {})

    result = summarize_fields(old, new)
    assert "### Adds grill models\n\n* B" in result
    assert "### Removes grill models\n\n* A" in result
    assert '"min_temp": "180"' in result


def test_fields_is_empty_without_changes(write):
    old = write("old", {"A": {"x": 1}}, {})
    assert summarize_fields(old, old) == ""
