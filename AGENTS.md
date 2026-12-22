# Agent instructions for pytboss

`pytboss` is a Python 3.12+ library. It controls PitBoss/Dansons grills over
Bluetooth LE or WebSocket. We learned how the grills work from the cloud API
of the PitBoss app, and from the Mongoose OS RPC protocol that the grills use.
For how to use the library, see [README.md](README.md). For how to set up the
environment and run tests, ruff and mypy, see its
[Development](README.md#development) section.

## Things to know

- **Python version**: This project needs Python 3.12 or later (see
  `pyproject.toml`). The system `python3` can be older. To set up the
  environment, use `uv sync --group test` (or `--group dev`). `uv` finds or
  downloads a correct Python version, so the system `python3` version is not
  important.
- **Generated files. Edit the script that makes the file, not the file**:
  - `scripts/dump_grills.py` makes `pytboss/grills.json` again each week (see
    `.github/workflows/update-grills.yml`). The script gets the grill data
    from the PitBoss cloud API. Do not edit the JSON manually.
  - `scripts/update_readme.py` makes the "Supported Models" list in
    `README.md` again at each release. The list is between
    `<!-- GRILLS START -->` and `<!-- GRILLS END -->`. Do not edit that list
    manually.
- **The code that parses status and temperature is JavaScript**:
  `pytboss/grills.py` uses `dukpy` to run JavaScript code. This code comes
  directly from the firmware of the grill's control board. It parses status
  and temperature data and makes commands. We do this on purpose: the results
  are then the same as the results of the firmware, and we do not have to
  write the logic again in Python. Do not change the JavaScript templates
  unless you know why they are there.
- **`fake_firmware/` and `mos.yml`**: `fake_firmware/` and the `mos.yml` file
  at the top of the repository make a fake Mongoose OS firmware image. You
  can install this image on an ESP32 board. Then you can test the library
  without a real grill. `mos.yml` must stay at the top of the repository. Do
  not move it into `fake_firmware/`, because the Mongoose OS VSCode plugin
  must find it there.
- **A release gets to ha-pitboss only when two files change there**: A new
  public attribute in this repository is not available in ha-pitboss until
  both `requirements.txt` and `custom_components/pitboss/manifest.json`
  change. Dependabot changes only the first file. CI in the two repositories
  does not find this problem. ha-pitboss CI installs from `requirements.txt`,
  but users install from the manifest. Thus, code that reads the new
  attribute passes all checks, but fails for users. See
  [REVIEW.md](REVIEW.md#releasing).

## Before you commit

Run the same checks that CI runs. Make sure that all three pass with no
errors:

```sh
uv run pytest
uv run ruff check .
uv run mypy .
```

## Opening PRs

Put one of the GitHub labels on each PR (`bug`, `enhancement`,
`documentation`, `breaking`, `dependencies`, `cleanup`, and others).
`release-drafter` uses these labels to sort the notes for the next release
(see `.github/release-drafter.yml`).
