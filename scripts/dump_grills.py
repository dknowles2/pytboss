#!/usr/bin/env python3
"""Script that writes all grill specifications as JSON to stdout.

Put the application credentials in a file with the name ".pitboss" in your
home directory. Use the INI format, as in this example:

[pitboss]
username = email@address.com
password = my-secret-password

Run with python3 -m scripts.dump_grills
"""

import json
import logging
from asyncio import run, sleep
from configparser import ConfigParser
from pathlib import Path
from typing import Any

from aiohttp import ClientSession
from aiohttp.client_exceptions import ClientConnectionError, ClientResponseError

from pytboss.auth import async_login, async_login_with_refresh_token
from pytboss.exceptions import Error

logging.basicConfig(level=logging.DEBUG)  # Log all HTTP requests to stderr.

_LOGGER = logging.getLogger(__name__)

API_URL = "https://api-prod.dansonscorp.com/api/v1"

# Vendor record data that the library does not use. The script removes it, so
# that the file in the repository stays small. Most of it is timestamps. Each
# grill, board and command has them, and the vendor changes rows without
# changes that affect parsing. `description` is null on all grills and
# commands, except two grills and three commands. Where it is set, it is "N/A"
# or the same text as the slug. The `id` is the vendor's primary key. This
# script uses the IDs to get the grills, but no code reads an ID from the
# file. The file uses the model name as the key, and refers to boards by name.
_DROPPED_FIELDS = frozenset(
    {"created_at", "updated_at", "deleted_at", "description", "id", "site_id"}
)
# The other fields are store data and app display data: how the vendor's app
# shows a grill, and how the vendor's store sells it. These fields do not
# describe the grill protocol. Thus, `Grill` does not have them. Only the
# `json` attribute of `Grill` had them.
#
# The script removed `celsius_temp_increment` one time. Do not remove it
# again. It is null on all grills except PBV30DS and PBV30DX. We thought that
# it was only `temp_increment` in Celsius. That is not correct. Those two
# grills have 40..150 in steps of 5. If you calculate it from the Fahrenheit
# list, you get 37..148 at irregular steps, so almost all entries are
# different. That is probably why the vendor has this field. ha-pitboss uses
# it to find the setpoints that the board accepts. When the field was
# removed, ha-pitboss showed values for those grills that their board ignores.
_DROPPED_GRILL_FIELDS = _DROPPED_FIELDS | {
    "app_layout",
    "control_board_id",
    "friendly_name",
    "has_indicators",
    "has_no_app_indicators",
    "image",
    "manual_url",
    "mpc_type",
    "name_text_color",
    "part_number",
    "screen_orientation",
    "shopify_product_id",
    "sku",
}
# Each command is in its board, so it is not necessary to give the board
# name again in each command. The code finds commands by slug. No code reads
# the `name` field, which is only a different spelling of the slug.
_DROPPED_COMMAND_FIELDS = _DROPPED_FIELDS | {"control_board_id", "name"}
# The code makes a command from a fixed hexadecimal string or from a JS
# function, never from both. Thus, on each command, one of these is null. It
# is important which one is set. It is not necessary to keep the null value.
_EITHER_OR_COMMAND_FIELDS = ("function", "hexadecimal")


def _drop(
    obj: dict[str, Any], fields: frozenset[str], **replace: Any
) -> dict[str, Any]:
    """Copies `obj` without `fields`, and uses the values in `replace`."""
    return {k: v for k, v in obj.items() if k not in fields} | replace


def _trim_command(command: dict[str, Any]) -> dict[str, Any]:
    """Returns the control board command in the form that the script writes."""
    unset = {k for k in _EITHER_OR_COMMAND_FIELDS if command.get(k) is None}
    return _drop(command, _DROPPED_COMMAND_FIELDS | unset)


def _trim_board(board: dict[str, Any]) -> dict[str, Any]:
    """Returns the control board in the form that the script writes."""
    return _drop(
        board,
        _DROPPED_FIELDS,
        control_board_commands=[
            _trim_command(command) for command in board["control_board_commands"]
        ],
    )


# The maximum number of new logins for one full run, not for each request.
# When a session expires or changes, a 401 can occur during the run. A new
# login fixes this. But if the credentials are really bad, the script must not
# log in again for each grill ID.
MAX_RELOGINS = 3

# Always scan at least through ID 149 (matching historical behavior) and
# through the highest ID returned by GET /grills, then probe past that until
# this many consecutive missing IDs (404 or 5xx) occur or MAX_GRILL_ID is
# reached. The Dansons API returns HTTP 500 (not 404) for nonexistent IDs, so
# a trailing 5xx run is verified against a known-good grill ID before stopping.
MIN_SCAN_ID = 150
MAX_GRILL_ID = 1000
MAX_CONSECUTIVE_MISSES = 20
MAX_CONSECUTIVE_SERVER_ERRORS = 5

# The script sends this only with the login request, not with the other
# requests. This is intentional. It selects the country of the vendor's store,
# and the data that this script writes must not change with the country.
_LOGIN_HEADERS = {"x-country": "US"}


class GrillApi:
    """Gets the grill data, and logs in again when a session expires.

    This class keeps the auth headers and sends them with each request. They
    are not in the default headers of the `ClientSession`. Thus, a new login
    during the run can replace them. If the script tried a 401 again with the
    same old headers, it would only get another 401.
    """

    def __init__(
        self,
        session: ClientSession,
        username: str = "",
        password: str = "",
        max_relogins: int = MAX_RELOGINS,
        *,
        refresh_token: str | None = None,
    ) -> None:
        self._session = session
        self._username = username
        self._password = password
        self._refresh_token = refresh_token
        self._relogins_left = max_relogins
        self._headers: dict[str, str] = {}
        self.last_status: int | None = None

    async def _login(self) -> dict[str, str]:
        """Logs in on a separate session, and returns the auth headers."""
        async with ClientSession(headers=_LOGIN_HEADERS) as session:
            if self._refresh_token is not None:
                headers, tokens = await async_login_with_refresh_token(
                    session, self._refresh_token
                )
                if tokens.refresh_token is not None:
                    self._refresh_token = tokens.refresh_token
                return headers
            return await async_login(session, self._username, self._password)

    async def login(self) -> None:
        """Logs in before the run starts.

        A failure here means that the credentials are bad. The code does not
        catch the error. No data was downloaded yet, so there is no partial data
        to protect. The run must show clearly that the login with the stored
        credentials failed.
        """
        self._headers = await self._login()

    async def _relogin(self) -> bool:
        """Gets new auth headers, if the run has new logins left.

        Returns False when there are no new logins left. Then the 401 that
        caused this call stops the run. If the new login fails, it raises an
        error, because the credentials stopped working during the run.
        """
        if self._relogins_left <= 0:
            _LOGGER.error(
                "Still unauthorized after %s re-logins; giving up", MAX_RELOGINS
            )
            return False
        self._relogins_left -= 1
        _LOGGER.warning(
            "API returned 401; re-authenticating (%s re-logins left afterwards)",
            self._relogins_left,
        )
        self._headers = await self._login()
        return True

    async def get_catalog_max_id(self, attempts: int = 3) -> int:
        """Returns the highest grill ID in the vendor's grill catalog.

        Calls `GET /grills` to find the current catalog upper bound and to
        confirm that the API is up before scanning individual grill IDs. The
        catalog omits some grills (such as other brands or disabled rows), so
        the caller still scans individual IDs and probes past this value.
        """
        _LOGGER.info("Fetching grill catalog to determine scan floor")
        for attempt in range(1, attempts + 1):
            try:
                resp = await self._session.get(
                    f"{API_URL}/grills", headers=self._headers
                )
                resp.raise_for_status()
                resp_json = await resp.json()
            except ClientResponseError as ex:
                if ex.status == 401:
                    if attempt == attempts or not await self._relogin():
                        raise
                elif ex.status < 500 or attempt == attempts:
                    raise
                else:
                    _LOGGER.warning("Server error %s fetching grill catalog", ex.status)
            except (ClientConnectionError, TimeoutError) as ex:
                if attempt == attempts:
                    raise
                _LOGGER.warning("Connection dropped fetching grill catalog: %s", ex)
            else:
                if resp_json.get("status") != "success":
                    raise Error(resp_json.get("message") or "Catalog request failed")
                grills = (resp_json.get("data") or {}).get("grills") or []
                if not grills:
                    raise Error("Grill catalog returned no grills")
                max_id = max(int(grill["id"]) for grill in grills)
                _LOGGER.info(
                    "Catalog listed %d grills (max grill_id: %d)", len(grills), max_id
                )
                return max_id

            delay = 2**attempt
            _LOGGER.info("Retrying grill catalog in %ss", delay)
            await sleep(delay)

        raise Error("Could not fetch grill catalog")

    async def get_grill_details(
        self,
        grill_id: int,
        attempts: int = 3,
        *,
        retry_server_errors: bool = True,
    ) -> dict[str, Any]:
        """Gets the data for one grill. Returns an empty dict if the API cannot send it.

        Some IDs do not exist, and the API returns HTTP 500 (not 404) for them
        (for example 67, 128, 157, and every ID past the last real grill). Also,
        the API sometimes closes the connection during a full run. These
        problems must not stop the run. Thus, the code tries again after
        connection errors and server errors. When `retry_server_errors` is
        False (used while probing past the catalog upper bound), a 5xx response
        returns an empty dict immediately without backoff, while 401 and
        connection errors still retry normally.

        The code tries a 401 again, but only after a new `async_login()`. The
        vendor ends or changes sessions during the run. Before, one such error
        stopped the update for the full week. The code never skips a 401, as it
        skips a missing ID. If the 401 continues after the last permitted login,
        the run stops. A list of models that is missing data is worse than no
        update.

        The code raises client errors other than 401 and 404 with no change.
        """
        _LOGGER.info("Fetching grill details for grill_id: %s", grill_id)
        self.last_status = None
        for attempt in range(1, attempts + 1):
            try:
                resp = await self._session.get(
                    f"{API_URL}/grills/{grill_id}", headers=self._headers
                )
                resp.raise_for_status()
                resp_json = await resp.json()
            except ClientResponseError as ex:
                if ex.status == 404:
                    _LOGGER.warning("Unknown grill ID: %s", grill_id)
                    self.last_status = 404
                    return {}
                if ex.status == 401:
                    if attempt == attempts or not await self._relogin():
                        raise
                elif ex.status < 500:
                    raise
                elif not retry_server_errors or attempt == attempts:
                    _LOGGER.warning(
                        "Skipping grill ID %s: server returned %s",
                        grill_id,
                        ex.status,
                    )
                    self.last_status = ex.status
                    return {}
                else:
                    _LOGGER.warning(
                        "Server error %s for grill_id %s", ex.status, grill_id
                    )
            except (ClientConnectionError, TimeoutError) as ex:
                if attempt == attempts:
                    raise
                _LOGGER.warning("Connection dropped for grill_id %s: %s", grill_id, ex)
            else:
                if resp_json["status"] != "success":
                    raise Error(resp_json["message"])
                self.last_status = 200
                return resp_json["data"]["grill"]

            delay = 2**attempt
            _LOGGER.info("Retrying grill_id %s in %ss", grill_id, delay)
            await sleep(delay)

        raise Error(f"Could not fetch grill_id {grill_id}")


async def fetch_all_grills(
    api: GrillApi,
    *,
    start_id: int = 1,
    min_scan_id: int = MIN_SCAN_ID,
    catalog_max_id: int | None = None,
    max_grill_id: int = MAX_GRILL_ID,
    max_consecutive_misses: int = MAX_CONSECUTIVE_MISSES,
    max_consecutive_server_errors: int = MAX_CONSECUTIVE_SERVER_ERRORS,
) -> tuple[dict[str, dict[str, Any]], list[int]]:
    """Fetches grill definitions by ID, scanning past the known range until misses stop.

    Always scans IDs `start_id` through `tail_start_id - 1` (where
    `tail_start_id = max(min_scan_id, (catalog_max_id or 0) + 1)`) so gaps in
    known IDs never stop the scan early. Before `tail_start_id` (or before any
    grill is found), `max_consecutive_server_errors` consecutive 5xx responses
    abort the scan.

    Starting at `tail_start_id`, the Dansons API returns HTTP 500 (not 404) for
    nonexistent IDs, so both 404 and 5xx responses count as trailing probe
    misses without per-ID 5xx retry backoff. Once `max_consecutive_misses`
    trailing misses occur, if any of them was a 5xx response, the function
    re-fetches the last found grill ID to confirm that the API is still healthy
    before stopping. Trailing probe misses are excluded from `skipped`.
    """
    tail_start_id = max(min_scan_id, (catalog_max_id or 0) + 1)
    grills: dict[str, dict[str, Any]] = {}
    skipped: list[int] = []
    trailing_misses: list[int] = []
    trailing_had_server_error = False
    consecutive_server_errors = 0
    last_found_id: int | None = None
    stopped_on_misses = False

    for i in range(start_id, max_grill_id + 1):
        in_tail = i >= tail_start_id
        grill = await api.get_grill_details(i, retry_server_errors=not in_tail)
        if not grill:
            status = getattr(api, "last_status", None)
            is_server_error = isinstance(status, int) and status >= 500
            if (
                in_tail
                and last_found_id is not None
                and (status == 404 or is_server_error)
            ):
                trailing_misses.append(i)
                if is_server_error:
                    trailing_had_server_error = True
                if len(trailing_misses) >= max_consecutive_misses:
                    if trailing_had_server_error:
                        _LOGGER.info(
                            "Verifying API health with grill_id %d after %d trailing misses",
                            last_found_id,
                            len(trailing_misses),
                        )
                        if not await api.get_grill_details(last_found_id):
                            raise Error(
                                f"Aborting grill scan at grill_id {i}: API health "
                                f"check failed for grill_id {last_found_id}"
                            )
                    _LOGGER.info(
                        "Stopping scan at grill_id %d after %d consecutive misses",
                        i,
                        len(trailing_misses),
                    )
                    stopped_on_misses = True
                    break
                continue

            if trailing_misses:
                skipped.extend(trailing_misses)
                trailing_misses.clear()
                trailing_had_server_error = False

            skipped.append(i)
            if is_server_error:
                consecutive_server_errors += 1
                if consecutive_server_errors >= max_consecutive_server_errors:
                    raise Error(
                        f"Aborting grill scan at grill_id {i} after "
                        f"{consecutive_server_errors} consecutive server errors"
                    )
            else:
                consecutive_server_errors = 0
            continue

        if trailing_misses:
            skipped.extend(trailing_misses)
            trailing_misses.clear()
            trailing_had_server_error = False
        consecutive_server_errors = 0
        last_found_id = i

        if grill.get("enabled") is False:
            _LOGGER.info(
                "Skipping disabled grill %s (grill_id %d)", grill.get("name"), i
            )
            continue

        # Some models occur two times, with two control board generations.
        # If the key was only the name, the higher ID would replace the
        # data of the other board, with no error. Then grills with the
        # older board could not find that model. For PBL2, this removed
        # the only rows that have that board. Keep the two. The higher ID
        # uses the model name as its key.
        name = grill["name"]
        board = grill["control_board"]["name"]
        if (prev := grills.get(name)) is not None:
            prev_board = prev["control_board"]["name"]
            if prev_board == board:
                _LOGGER.warning("Duplicate row for %s on board %s", name, board)
            else:
                stale_key = f"{name} ({board})"
                if stale_key in grills:
                    _LOGGER.warning(
                        "Replacing earlier %s entry for %s on board %s",
                        stale_key,
                        name,
                        board,
                    )
                    del grills[stale_key]
                _LOGGER.info(
                    "%s is served on boards %s and %s; keeping both",
                    name,
                    prev_board,
                    board,
                )
                grills[f"{name} ({prev_board})"] = prev
        grills[name] = grill

    if not stopped_on_misses:
        skipped.extend(trailing_misses)
        if max_grill_id >= start_id:
            _LOGGER.warning(
                "Reached max_grill_id (%d) without observing %d consecutive misses",
                max_grill_id,
                max_consecutive_misses,
            )

    skipped.sort()
    return grills, skipped


async def main():
    cfg = ConfigParser()
    cfg.read(str(Path.home() / ".pitboss"))
    refresh_token = cfg.get("pitboss", "refresh_token", fallback=None)
    async with ClientSession() as session:
        if refresh_token:
            api = GrillApi(session, refresh_token=refresh_token)
        else:
            api = GrillApi(
                session, cfg["pitboss"]["username"], cfg["pitboss"]["password"]
            )
        await api.login()
        catalog_max_id = await api.get_catalog_max_id()
        grills, skipped = await fetch_all_grills(api, catalog_max_id=catalog_max_id)

    # Log a summary. Then, if a run got less data than usual, you can see
    # it in the run output, not only in the diff.
    if skipped:
        _LOGGER.warning("Skipped %d grill IDs: %s", len(skipped), skipped)
    _LOGGER.info("Collected %d grill definitions", len(grills))

    # Keep each control board one time, and refer to it by name. All models
    # share twenty boards. When each model had a copy, the file was more than
    # three times larger.
    control_boards: dict[str, Any] = {}
    for grill in grills.values():
        # Compare the data after the script removes fields, not the raw row.
        # If two rows are different only in a field that this script
        # removes, they are the same data. A failure of the run for this
        # would be a false alarm.
        board = _trim_board(grill["control_board"])
        name = board["name"]
        if name in control_boards and control_boards[name] != board:
            raise Error(
                f"Control board {name} has two different definitions. Storing "
                "boards once by name would discard one of them."
            )
        control_boards[name] = board
    _LOGGER.info("Collected %d control boards", len(control_boards))

    print(
        json.dumps(
            {
                "control_boards": control_boards,
                "grills": {
                    name: _drop(
                        grill,
                        _DROPPED_GRILL_FIELDS,
                        control_board=grill["control_board"]["name"],
                    )
                    for name, grill in grills.items()
                },
            },
            indent=2,
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    run(main())
