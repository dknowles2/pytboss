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
from pytboss.exceptions import Error, InvalidGrill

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
# log in again for each of the 149 IDs.
MAX_RELOGINS = 3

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

    async def get_grill_details(
        self, grill_id: int, attempts: int = 3
    ) -> dict[str, Any]:
        """Gets the data for one grill. Returns an empty dict if the API cannot send it.

        Some IDs do not exist, and the API does not report them in the same way.
        Most return 404, but some always return 500 (67 and 128 when this was
        written, checked with many requests). Also, the API sometimes closes the
        connection during a full run. These problems must not stop the run. Thus,
        the code tries again after connection errors and server errors. If an ID
        still does not load, the code skips it, as for a 404.

        The code tries a 401 again, but only after a new `async_login()`. The
        vendor ends or changes sessions during the run. Before, one such error
        stopped the update for the full week. The code never skips a 401, as it
        skips a 404. If the 401 continues after the last permitted login, the run
        stops. A list of models that is missing data is worse than no update.

        The code raises client errors other than 401 and 404 with no change.
        """
        _LOGGER.info("Fetching grill details for grill_id: %s", grill_id)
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
                    return {}
                if ex.status == 401:
                    if attempt == attempts or not await self._relogin():
                        raise
                elif ex.status < 500:
                    raise
                elif attempt == attempts:
                    _LOGGER.warning(
                        "Skipping grill ID %s: server returned %s on all %s attempts",
                        grill_id,
                        ex.status,
                        attempts,
                    )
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
                return resp_json["data"]["grill"]

            delay = 2**attempt
            _LOGGER.info("Retrying grill_id %s in %ss", grill_id, delay)
            await sleep(delay)

        raise Error(f"Could not fetch grill_id {grill_id}")


async def main():
    cfg = ConfigParser()
    cfg.read(str(Path.home() / ".pitboss"))
    grills = {}
    skipped = []
    refresh_token = cfg.get("pitboss", "refresh_token", fallback=None)
    async with ClientSession() as session:
        if refresh_token:
            api = GrillApi(session, refresh_token=refresh_token)
        else:
            api = GrillApi(
                session, cfg["pitboss"]["username"], cfg["pitboss"]["password"]
            )
        await api.login()
        for i in range(1, 150):
            try:
                grill = await api.get_grill_details(i)
                if not grill:
                    skipped.append(i)
                    continue
            except InvalidGrill:
                break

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
                    _LOGGER.info(
                        "%s is served on boards %s and %s; keeping both",
                        name,
                        prev_board,
                        board,
                    )
                    grills[f"{name} ({prev_board})"] = prev
            grills[name] = grill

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
