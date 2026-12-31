"""Tests for scripts/update_readme.py."""

import pytest

from pytboss import grills
from scripts.update_readme import format_grill_entry, normalize_image_url


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://example.com/a.png", "https://example.com/a.png"),
        ("http://example.com/a.png", "http://example.com/a.png"),
        ("Https://example.com/a.png", "https://example.com/a.png"),
        ("hthttps://example.com/a.png", "https://example.com/a.png"),
        ("  HTHTTPS://example.com/a.png  ", "https://example.com/a.png"),
        ("", None),
        (None, None),
        ("ftp://example.com/a.png", None),
        ("not-a-url", None),
    ],
)
def test_normalize_image_url(raw: str | None, expected: str | None):
    assert normalize_image_url(raw) == expected


def test_format_grill_entry_links_valid_url():
    assert (
        format_grill_entry("PB0820SPW", "hthttps://example.com/PB820SPW.png")
        == "*  [PB0820SPW](https://example.com/PB820SPW.png)\n"
    )


def test_format_grill_entry_omits_invalid_url():
    assert format_grill_entry("PB0820SPW", None) == "*  PB0820SPW\n"
    assert format_grill_entry("PB0820SPW", "invalid") == "*  PB0820SPW\n"


def test_all_supported_grills_normalize_to_http_urls():
    for grill in grills.get_grills():
        url = normalize_image_url(grill.json.get("image_url"))
        assert url is not None and url.startswith(("http://", "https://")), (
            f"{grill.name} has unrecoverable image_url: {grill.json.get('image_url')!r}"
        )
