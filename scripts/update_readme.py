#!/usr/bin/env python3
"""Updates README.md with the current list of supported grill models."""

import re
from pathlib import Path
from sys import path

ME = Path(__file__)
path.append(str(ME.parent.parent))

from pytboss import grills

README = (ME.parent / Path("../README.md")).absolute()
START = "<!-- GRILLS START -->\n"
END = "<!-- GRILLS END -->\n"

_SCHEME_RE = re.compile(r"^(?:ht)?(https?://)", re.IGNORECASE)


def normalize_image_url(url: str | None) -> str | None:
    """Normalizes a vendor image URL, or returns None if it is not HTTP(S).

    Fixes known vendor typos in `grills.json` such as uppercase schemes
    (`Https://`) and duplicated `ht` prefixes (`hthttps://`).
    """
    if not url:
        return None
    cleaned = _SCHEME_RE.sub(lambda m: m.group(1).lower(), url.strip())
    if not cleaned.startswith(("http://", "https://")):
        return None
    return cleaned


def format_grill_entry(name: str, image_url: str | None) -> str:
    """Formats one bullet line for the supported models list."""
    if url := normalize_image_url(image_url):
        return f"*  [{name}]({url})\n"
    return f"*  {name}\n"


def main():
    """Main function."""
    lines = []
    with README.open("r") as f:
        skip = False
        for line in f.readlines():
            if not skip:
                lines.append(line)
            if line == START:
                skip = True
                lines.append("\n")
                for grill in grills.get_grills():
                    lines.append(
                        format_grill_entry(grill.name, grill.json.get("image_url"))
                    )
                lines.append("\n")
                lines.append(END)
            elif line == END:
                skip = False

    with README.open("w") as f:
        f.writelines(lines)


if __name__ == "__main__":
    main()
