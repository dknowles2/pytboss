# Reviewing changes to pytboss

`pytboss` is the layer that talks to the grill. The Home Assistant
integration, [ha-pitboss](https://github.com/dknowles2/ha-pitboss), uses it.
ha-pitboss sets the version of pytboss in its `requirements.txt` file. That
repository also has a `REVIEW.md`. It describes the same division of work
from the other side.

[AGENTS.md](AGENTS.md) tells you how to set up the environment, which files
are generated, and which checks to run before you commit. This document tells
you *where* a change goes, not how to make it.

## What goes in this repository

All the work from the grill to a Python value:

- The Bluetooth LE and WebSocket transports, the Mongoose OS RPC message
  format, and the password encoding.
- The parsing of status and temperature messages (`FE0B` and `FE0C`).
- The building of commands.
- The list of models, the control board that each model has, and the features
  of each model. This data is in `pytboss/grills.json`.
- The typed classes for that data: `Grill`, `ControlBoard` and `Command`.

No code in this repository must know about Home Assistant.

## What does not go in this repository

Entity names, units of measurement, device registry entries, config flows,
polling intervals, and all requests of the form "in Home Assistant it
should…". These go in ha-pitboss.

## How to find the correct repository for a bug

| Symptom | Repository |
| --- | --- |
| A model is missing, or you cannot select it during setup | pytboss: model data |
| Temperatures are incorrect, doubled, or changed by a constant value | pytboss: board parsing |
| A command does not work, or causes an error | pytboss |
| A field is missing from the state for only one board | pytboss |
| An entity is missing, has an incorrect name, or uses an incorrect unit | ha-pitboss |
| Setup screens, options flow, reauthentication | ha-pitboss |

Ask this question: *is this still incorrect if the caller is not Home
Assistant?* If the answer is yes, the fix goes in this repository.

## The most important rule

**Fix differences between control boards in this repository. Do not map one
board to a different board in ha-pitboss.**

Two real examples:

- ha-pitboss#258 tried to treat the Bluetooth prefix `LBL` as the board `PBL`,
  so that users could select those grills during setup. Setup worked. But the
  code then read `LBL` messages at the `PBL` positions. `LBL` messages are
  three bytes shorter because they have no smoker field. The `powerStatusPos`
  table in the vendor firmware shows this: the position is 21 for `LBL` and
  `LFS`, and 24 for `PBL`.
- ha-pitboss had the code `if control_board == "PBL2": control_board = "PBL3"`
  for the same reason. `PBL3` changes Fahrenheit to Celsius, but in `PBL2`
  that change is commented out. Thus, when a `PBL2` grill was set to Celsius,
  the value was changed two times. A temperature of 225°F showed as 107.

In both examples, the code made a model work by using the wrong board for it.
If a fix renames a control board, or maps one board to a different board, and
the fix is not in this repository, the fix is in the wrong repository.

## grills.json is generated. Do not edit it manually

`scripts/dump_grills.py` gets the model data from the Dansons API. It reads
the credentials from `~/.pitboss`. CI uses the `PITBOSS_USERNAME` and
`PITBOSS_PASSWORD` secrets. `.github/workflows/update-grills.yml` runs the
script each week, on Thursday at 00:00 UTC, and opens a PR.

- To change **which data is kept**, edit the field sets in `dump_grills.py`
  (`_DROPPED_FIELDS`, `_DROPPED_GRILL_FIELDS`, `_DROPPED_COMMAND_FIELDS`).
  Then run the script again. Do not edit the JSON directly, because the next
  update replaces it.
- To change **how the code uses a value**, make the change in
  `Grill.from_dict`, `ControlBoard.from_dict` or `Command.from_dict`. Do not
  change the shape of the stored data. `has_lights` is an example: the file
  keeps the `lights` count from the vendor, and the parser changes it to a
  `bool`.
- The typed classes do not have all the fields. You can get the other fields
  from the untyped `Grill.json`. Before you remove a field, search for it in
  **both repositories**. For example, `image_url` looks like store data, but
  `scripts/update_readme.py` uses it.
- **A 401 error in the middle of a run means that the session expired. It
  does not mean that the credentials are bad.** The vendor ends or changes
  sessions. Five of twelve weekly runs stopped because of this. `GrillApi`
  logs in again and tries the request again. `MAX_RELOGINS` sets the maximum
  number of new logins for the full run. Keep these two behaviors:
  - A 401 error on the first login stops the run, because then the
    credentials are bad.
  - A 401 error that continues after the last permitted login stops the run.
    The run does not skip it as it skips a 404 error. A list of models that is
    missing data is worse than no update.

Read the automated PR carefully before you approve it. Sometimes a new model
has parsing code that causes tests to fail. For this reason, the PR
description lists the models that were added and removed.

## Do not change the vendor's JavaScript

The parsing code in `grills.json` is the logic from the control board
firmware. `dukpy` runs it. Because we do not change it, our results are the
same as the results of the firmware.

Sometimes the code for a board reads fields that are not in its messages. In
that case, **remove the fields after parsing**. Use `DROPPED_STATUS_FIELDS`
and `DROPPED_TEMPERATURE_FIELDS` in `grills.py`. They use the board name as
the key. We tried to edit the JavaScript, and we stopped. Those edits can
fail with no error. One time, the vendor data used CRLF line endings, so a
regular expression found no matches, but it looked like it worked.

`_COMMAND_SLUG_OVERRIDES` uses the same method for a spelling mistake from the
vendor (`set-prove-1-temperature`). The code corrects the name when it reads
the data. It does not change the data.

## Models that have two control boards

Seven models are sold with two different board generations. `grills.json`
keeps both. It keeps the older one under a second key with the form
`NAME (BOARD)`.

- `get_grills()` with no filter gives each model **one time**. Thus, a list
  of models for the user to select from does not show duplicates.
- `get_grills(board)` gives the models for that board.
- `get_grill(name, control_board=...)` gives one specific model and board.

A caller that knows the board can use `PitBoss(..., control_board=...)` to
select the correct one. The board is the prefix that the grill sends over
Bluetooth. If you do not give a board, the code selects the board that the
vendor added most recently. This is not always correct. Tests must cover each
pair of model and board, not only one entry for each model. Use
`all_variants()` in `tests/test_grills.py` for this.

## Releasing

A change gets to ha-pitboss only after a release:

1. Merge the PR here and publish a release. Put a label on the PR, because
   `release-drafter` uses labels to sort the release notes. Be careful with
   the `breaking` label. The dataclasses in `grills.py` are public. Thus, if
   you remove an attribute or change the order of constructor arguments, it
   is a breaking change, even if no code in the two repositories uses it.
2. ha-pitboss gets the new version from Dependabot, or from a manual update.
   That update must change **two** files in ha-pitboss:
   - `requirements.txt`. CI installs from this file.
   - `custom_components/pitboss/manifest.json`. Home Assistant installs from
     this file for users.

   Dependabot changes only the first file.
3. That update starts `update-grill-docs.yml` in ha-pitboss. This workflow
   generates `docs/SUPPORTED_GRILLS.md` again.

Thus, a change to the list of supported models gets to the user
documentation only after a release. Do not edit the ha-pitboss document
manually to make up for this.

Problems have occurred at step 2. Version 2026.8.2 was added to
`requirements.txt` only. Thus, ha-pitboss CI tested the new release, but
users continued to use the old one. A new public attribute in this repository
is not available in ha-pitboss until *both* files change. `Grill.has_mpc` is
an example. CI in the two repositories does not find this problem, because
each one installs from the file that it knows. It is easy to add an
attribute. But you must expect that ha-pitboss code will use it before the
manifest changes. That delay is part of the release, and you must plan for it.
