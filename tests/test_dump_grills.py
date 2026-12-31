"""Tests for how the dump script gets grill data and tries again after errors.

The vendor API ends or changes sessions during a run. Thus, these tests
check what occurs for a 401. The script must recover with a new login. But
it must never skip a 401 as it skips a missing ID. If it did, it would
commit model data that is missing the items that the API refused to send.
"""

from contextlib import AbstractContextManager
from unittest import mock
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientConnectionError, ClientResponseError

from pytboss.auth import Auth0Tokens
from pytboss.exceptions import Error, Unauthorized
from scripts.dump_grills import API_URL, GrillApi, fetch_all_grills


@pytest.fixture(autouse=True)
def no_sleep():
    """Removes the wait between retries, so that the tests do not wait."""
    with mock.patch("scripts.dump_grills.sleep", AsyncMock()) as sleep:
        yield sleep


def catalog_response(ids: list[int]) -> MagicMock:
    """A response from GET /grills with the given grill IDs."""
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json = AsyncMock(
        return_value={
            "status": "success",
            "data": {"grills": [{"id": i} for i in ids]},
        }
    )
    return resp


def grill_response(name: str = "PB1000SP1") -> MagicMock:
    """A response with the data for one grill."""
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json = AsyncMock(
        return_value={"status": "success", "data": {"grill": {"name": name}}}
    )
    return resp


def error_response(status: int) -> MagicMock:
    """A response that raises an error on `raise_for_status`, as aiohttp does."""
    resp = MagicMock()
    resp.raise_for_status.side_effect = ClientResponseError(
        request_info=MagicMock(), history=(), status=status
    )
    return resp


def make_api(*responses, max_relogins: int = 3) -> tuple[GrillApi, MagicMock]:
    """Returns an API that is logged in with `token-0`, and returns `responses` in order.

    Each later login returns the next token. Thus, a test can find the
    headers that each request used.
    """
    session = MagicMock()
    session.get = AsyncMock(side_effect=list(responses))
    api = GrillApi(session, "me@example.com", "hunter2", max_relogins=max_relogins)
    return api, session


def auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def logins(*tokens: str) -> AbstractContextManager[AsyncMock]:
    """Patches `async_login` to return `tokens` in order."""
    return mock.patch(
        "scripts.dump_grills.async_login",
        AsyncMock(side_effect=[auth_headers(t) for t in tokens]),
    )


def sent_headers(session: MagicMock) -> list[dict[str, str]]:
    return [call.kwargs["headers"] for call in session.get.call_args_list]


async def test_login_then_fetch():
    api, session = make_api(grill_response())
    with logins("token-0"):
        await api.login()
    assert await api.get_grill_details(1) == {"name": "PB1000SP1"}
    session.get.assert_awaited_once_with(
        f"{API_URL}/grills/1", headers=auth_headers("token-0")
    )


async def test_initial_login_failure_is_fatal():
    # The credentials are really bad. The script gets no data, and reports the
    # error. It does not try again.
    api, session = make_api(grill_response())
    with (
        mock.patch(
            "scripts.dump_grills.async_login",
            AsyncMock(side_effect=Unauthorized("Customer not found")),
        ) as login,
        pytest.raises(Unauthorized, match="Customer not found"),
    ):
        await api.login()
    login.assert_awaited_once()
    session.get.assert_not_awaited()


async def test_401_recovers_after_relogin():
    api, session = make_api(error_response(401), grill_response())
    with logins("token-0", "token-1") as login:
        await api.login()
        assert await api.get_grill_details(1) == {"name": "PB1000SP1"}
    # The script logged in again one time. The retry used the new headers, not
    # the old headers that the API refused.
    assert login.await_count == 2
    assert sent_headers(session) == [auth_headers("token-0"), auth_headers("token-1")]


async def test_401_relogin_budget_is_bounded():
    api, session = make_api(error_response(401), error_response(401), max_relogins=1)
    with logins("token-0", "token-1") as login:
        await api.login()
        with pytest.raises(ClientResponseError) as ex:
            await api.get_grill_details(1)
    assert ex.value.status == 401
    assert login.await_count == 2  # The first login, and one new login.
    assert session.get.await_count == 2


async def test_401_budget_spans_the_whole_run():
    # Two IDs, and one new login is permitted. The 401 of the second ID must
    # not get a new count of permitted logins.
    api, _ = make_api(
        error_response(401), grill_response(), error_response(401), max_relogins=1
    )
    with logins("token-0", "token-1") as login:
        await api.login()
        assert await api.get_grill_details(1) == {"name": "PB1000SP1"}
        with pytest.raises(ClientResponseError):
            await api.get_grill_details(2)
    assert login.await_count == 2


async def test_persistent_401_fails_the_run():
    api, session = make_api(*[error_response(401)] * 3)
    with logins("token-0", "token-1", "token-2") as login:
        await api.login()
        with pytest.raises(ClientResponseError) as ex:
            await api.get_grill_details(1)
    assert ex.value.status == 401
    # Each retry used new headers, and the script never returned an empty dict.
    # The script cannot skip a 401 as it skips a 404.
    assert session.get.await_count == 3
    assert login.await_count == 3


async def test_404_is_skipped():
    api, session = make_api(error_response(404))
    with logins("token-0") as login:
        await api.login()
        assert await api.get_grill_details(1) == {}
    # Skipped immediately. For a missing ID, there is no retry and no new login.
    session.get.assert_awaited_once()
    login.assert_awaited_once()


async def test_other_client_error_is_raised():
    api, _ = make_api(error_response(403))
    with logins("token-0"):
        await api.login()
        with pytest.raises(ClientResponseError) as ex:
            await api.get_grill_details(1)
    assert ex.value.status == 403


async def test_server_error_is_retried_then_skipped():
    api, session = make_api(*[error_response(500)] * 3)
    with logins("token-0"):
        await api.login()
        assert await api.get_grill_details(1) == {}
    assert session.get.await_count == 3


async def test_server_error_not_retried_when_disabled():
    api, session = make_api(error_response(500))
    with logins("token-0"):
        await api.login()
        assert await api.get_grill_details(1, retry_server_errors=False) == {}
    assert api.last_status == 500
    assert session.get.await_count == 1


async def test_401_still_retries_when_server_error_retry_disabled():
    api, session = make_api(error_response(401), grill_response())
    with logins("token-0", "token-1") as login:
        await api.login()
        assert await api.get_grill_details(1, retry_server_errors=False) == {
            "name": "PB1000SP1"
        }
    assert login.await_count == 2
    assert sent_headers(session) == [auth_headers("token-0"), auth_headers("token-1")]


async def test_get_catalog_max_id_returns_highest_id():
    api, session = make_api(catalog_response([1, 162, 50]))
    with logins("token-0"):
        await api.login()
        assert await api.get_catalog_max_id() == 162
    session.get.assert_awaited_once_with(
        f"{API_URL}/grills", headers=auth_headers("token-0")
    )


async def test_get_catalog_max_id_relogins_on_401():
    api, session = make_api(error_response(401), catalog_response([1, 10]))
    with logins("token-0", "token-1") as login:
        await api.login()
        assert await api.get_catalog_max_id() == 10
    assert login.await_count == 2
    assert sent_headers(session) == [auth_headers("token-0"), auth_headers("token-1")]


async def test_get_catalog_max_id_retries_500_then_succeeds():
    api, session = make_api(error_response(500), catalog_response([5]))
    with logins("token-0"):
        await api.login()
        assert await api.get_catalog_max_id() == 5
    assert session.get.await_count == 2


async def test_get_catalog_max_id_empty_catalog_raises():
    api, _ = make_api(catalog_response([]))
    with logins("token-0"):
        await api.login()
        with pytest.raises(Error, match="no grills"):
            await api.get_catalog_max_id()


async def test_server_error_recovers():
    api, session = make_api(error_response(500), grill_response())
    with logins("token-0") as login:
        await api.login()
        assert await api.get_grill_details(1) == {"name": "PB1000SP1"}
    assert session.get.await_count == 2
    login.assert_awaited_once()  # A 5xx does not cause a new login.


async def test_connection_drop_is_retried():
    api, session = make_api(ClientConnectionError("closed"), grill_response())
    with logins("token-0"):
        await api.login()
        assert await api.get_grill_details(1) == {"name": "PB1000SP1"}
    assert session.get.await_count == 2


async def test_connection_drop_is_raised_when_persistent():
    api, _ = make_api(*[ClientConnectionError("closed")] * 3)
    with logins("token-0"):
        await api.login()
        with pytest.raises(ClientConnectionError):
            await api.get_grill_details(1)


async def test_unsuccessful_payload_is_raised():
    resp = grill_response()
    resp.json = AsyncMock(return_value={"status": "error", "message": "nope"})
    api, _ = make_api(resp)
    with logins("token-0"):
        await api.login()
        with pytest.raises(Error, match="nope"):
            await api.get_grill_details(1)


def _grill_with_board(name: str, board: str = "PBL") -> dict:
    return {"name": name, "control_board": {"name": board}}


async def test_fetch_all_grills_scans_past_min_scan_id_and_trims_tail_misses():
    api = MagicMock(spec=GrillApi)
    api.last_status = 404
    by_id = {
        1: _grill_with_board("G1"),
        5: _grill_with_board("G5"),
        7: _grill_with_board("G7"),
    }
    api.get_grill_details = AsyncMock(side_effect=lambda i, **_kwargs: by_id.get(i, {}))

    grills, skipped = await fetch_all_grills(
        api, start_id=1, min_scan_id=5, max_grill_id=20, max_consecutive_misses=3
    )

    assert sorted(grills) == ["G1", "G5", "G7"]
    # Stopped at ID 10 (IDs 8, 9, 10 were 3 consecutive misses past min_scan_id=5).
    assert api.get_grill_details.await_count == 10
    # Trailing sentinel misses (8, 9, 10) are excluded; only real gaps remain.
    assert skipped == [2, 3, 4, 6]


async def test_fetch_all_grills_misses_before_min_scan_id_do_not_carry_over():
    """Misses before min_scan_id must not count toward stopping at min_scan_id."""
    api = MagicMock(spec=GrillApi)
    api.last_status = 404
    by_id = {6: _grill_with_board("G6")}
    api.get_grill_details = AsyncMock(side_effect=lambda i, **_kwargs: by_id.get(i, {}))

    grills, skipped = await fetch_all_grills(
        api, start_id=1, min_scan_id=5, max_grill_id=12, max_consecutive_misses=2
    )

    # IDs 1..4 missed before min_scan_id=5; ID 5 missed (count=1 < 2), so ID 6
    # is still fetched, then IDs 7 and 8 miss (count=2) and stop the scan.
    assert list(grills) == ["G6"]
    assert api.get_grill_details.await_count == 8
    assert skipped == [1, 2, 3, 4, 5]


async def test_fetch_all_grills_keeps_both_boards_and_handles_alternating_duplicates():
    api = MagicMock(spec=GrillApi)
    api.last_status = 404
    by_id = {
        1: {**_grill_with_board("PB1150DX", "PBL2"), "id": 1},
        2: {**_grill_with_board("PB1150DX", "PBL3"), "id": 2},
        3: {**_grill_with_board("PB1150DX", "PBL2"), "id": 3},
    }
    api.get_grill_details = AsyncMock(side_effect=lambda i, **_kwargs: by_id.get(i, {}))

    grills, _ = await fetch_all_grills(
        api, start_id=1, min_scan_id=1, max_grill_id=5, max_consecutive_misses=1
    )

    assert sorted(grills) == ["PB1150DX", "PB1150DX (PBL3)"]
    assert grills["PB1150DX (PBL3)"]["id"] == 2
    assert grills["PB1150DX"]["id"] == 3


async def test_fetch_all_grills_skips_disabled_grills():
    api = MagicMock(spec=GrillApi)
    api.last_status = 404
    by_id = {
        1: {**_grill_with_board("PB850DX", "PBL3"), "enabled": True},
        2: {**_grill_with_board("PB850DX (Copy)", "PBL3"), "enabled": False},
    }
    api.get_grill_details = AsyncMock(side_effect=lambda i, **_kwargs: by_id.get(i, {}))

    grills, skipped = await fetch_all_grills(
        api, start_id=1, min_scan_id=1, max_grill_id=5, max_consecutive_misses=1
    )

    assert list(grills) == ["PB850DX"]
    assert skipped == []


async def test_fetch_all_grills_stops_on_500_tail_after_health_check_passes():
    """Trailing 500s in the tail stop cleanly once the last found ID still returns 200."""
    api = MagicMock(spec=GrillApi)
    calls: list[tuple[int, bool]] = []
    outcomes = {
        1: (200, _grill_with_board("G1")),
        2: (500, {}),
        3: (500, {}),
    }

    async def get_details(i: int, *, retry_server_errors: bool = True) -> dict:
        calls.append((i, retry_server_errors))
        status, payload = outcomes.get(i, (500, {}))
        api.last_status = status
        return payload

    api.get_grill_details = AsyncMock(side_effect=get_details)

    grills, skipped = await fetch_all_grills(
        api,
        start_id=1,
        min_scan_id=2,
        max_grill_id=10,
        max_consecutive_misses=2,
        max_consecutive_server_errors=2,
    )

    assert list(grills) == ["G1"]
    assert skipped == []
    # ID 1 fetched with retries, IDs 2 & 3 probed without 5xx retries, then ID 1 health-checked.
    assert calls == [(1, True), (2, False), (3, False), (1, True)]


async def test_fetch_all_grills_aborts_on_500_tail_when_health_check_fails():
    """If the API goes down during tail probing, the health check catches it and raises."""
    api = MagicMock(spec=GrillApi)
    call_count = 0

    async def get_details(i: int, *, retry_server_errors: bool = True) -> dict:
        nonlocal call_count
        call_count += 1
        if call_count == 1 and i == 1:
            api.last_status = 200
            return _grill_with_board("G1")
        api.last_status = 500
        return {}

    api.get_grill_details = AsyncMock(side_effect=get_details)

    with pytest.raises(Error, match="API health check failed for grill_id 1"):
        await fetch_all_grills(
            api,
            start_id=1,
            min_scan_id=2,
            max_grill_id=10,
            max_consecutive_misses=2,
        )


async def test_fetch_all_grills_uses_catalog_max_id_as_scan_floor():
    """catalog_max_id extends the mandatory scan range past min_scan_id."""
    api = MagicMock(spec=GrillApi)
    outcomes = {
        1: (200, _grill_with_board("G1")),
        2: (500, {}),
        3: (500, {}),
        4: (200, _grill_with_board("G4")),
    }

    async def get_details(i: int, *, retry_server_errors: bool = True) -> dict:
        status, payload = outcomes.get(i, (500, {}))
        api.last_status = status
        return payload

    api.get_grill_details = AsyncMock(side_effect=get_details)

    grills, skipped = await fetch_all_grills(
        api,
        start_id=1,
        min_scan_id=2,
        catalog_max_id=4,
        max_grill_id=10,
        max_consecutive_misses=2,
        max_consecutive_server_errors=5,
    )

    assert sorted(grills) == ["G1", "G4"]
    assert skipped == [2, 3]


async def test_fetch_all_grills_resets_server_error_counter_on_404():
    """Non-consecutive 500s below max_consecutive_server_errors do not abort."""
    api = MagicMock(spec=GrillApi)
    outcomes = {
        1: (500, {}),
        2: (404, {}),
        3: (500, {}),
        4: (200, _grill_with_board("G4")),
        5: (404, {}),
        6: (404, {}),
    }

    async def get_details(i: int, *, retry_server_errors: bool = True) -> dict:
        status, payload = outcomes.get(i, (404, {}))
        api.last_status = status
        return payload

    api.get_grill_details = AsyncMock(side_effect=get_details)

    grills, skipped = await fetch_all_grills(
        api,
        start_id=1,
        min_scan_id=5,
        max_grill_id=10,
        max_consecutive_misses=2,
        max_consecutive_server_errors=2,
    )

    assert list(grills) == ["G4"]
    assert skipped == [1, 2, 3]


async def test_last_status_resets_on_exception():
    api, _ = make_api(grill_response(), error_response(403))
    with logins("token-0"):
        await api.login()
        await api.get_grill_details(1)
        assert api.last_status == 200
        with pytest.raises(ClientResponseError):
            await api.get_grill_details(2)
        assert api.last_status is None


async def test_fetch_all_grills_aborts_on_consecutive_server_errors():
    """Sustained 5xx errors must raise instead of silently truncating grills.json."""
    api, _ = make_api(*[error_response(500)] * 9)
    with logins("token-0"):
        await api.login()
        with pytest.raises(Error, match="consecutive server errors"):
            await fetch_all_grills(
                api,
                start_id=1,
                min_scan_id=1,
                max_grill_id=10,
                max_consecutive_misses=5,
                max_consecutive_server_errors=3,
            )


async def test_fetch_all_grills_warns_when_hitting_max_grill_id(caplog):
    api = MagicMock(spec=GrillApi)
    api.last_status = 200
    api.get_grill_details = AsyncMock(
        side_effect=lambda i, **_kwargs: _grill_with_board(f"G{i}")
    )

    with caplog.at_level("WARNING"):
        grills, skipped = await fetch_all_grills(
            api, start_id=1, min_scan_id=1, max_grill_id=3, max_consecutive_misses=2
        )

    assert sorted(grills) == ["G1", "G2", "G3"]
    assert skipped == []
    assert "Reached max_grill_id (3)" in caplog.text


async def test_fetch_all_grills_empty_range_does_not_warn(caplog):
    api = MagicMock(spec=GrillApi)
    with caplog.at_level("WARNING"):
        grills, skipped = await fetch_all_grills(
            api, start_id=5, min_scan_id=5, max_grill_id=3
        )
    assert grills == {}
    assert skipped == []
    assert "Reached max_grill_id" not in caplog.text


async def test_fetch_all_grills_keeps_skipped_sorted_across_404_and_500():
    """A 404 followed by a 500 and a later hit must preserve ascending skipped order."""
    api = MagicMock(spec=GrillApi)
    outcomes = {
        1: (200, _grill_with_board("G1")),
        2: (404, {}),
        3: (500, {}),
        4: (200, _grill_with_board("G4")),
        5: (404, {}),
        6: (404, {}),
    }

    async def get_details(i: int, *, retry_server_errors: bool = True) -> dict:
        status, payload = outcomes.get(i, (404, {}))
        api.last_status = status
        return payload

    api.get_grill_details = AsyncMock(side_effect=get_details)

    grills, skipped = await fetch_all_grills(
        api, start_id=1, min_scan_id=2, max_grill_id=10, max_consecutive_misses=3
    )

    assert sorted(grills) == ["G1", "G4"]
    assert skipped == [2, 3]


async def test_fetch_all_grills_empty_200_flushes_trailing_misses():
    """An unexpected empty 200 payload flushes prior trailing misses into skipped."""
    api = MagicMock(spec=GrillApi)
    outcomes = {
        1: (200, _grill_with_board("G1")),
        2: (404, {}),
        3: (200, {}),
        4: (404, {}),
        5: (404, {}),
    }

    async def get_details(i: int, *, retry_server_errors: bool = True) -> dict:
        status, payload = outcomes.get(i, (404, {}))
        api.last_status = status
        return payload

    api.get_grill_details = AsyncMock(side_effect=get_details)

    grills, skipped = await fetch_all_grills(
        api, start_id=1, min_scan_id=2, max_grill_id=10, max_consecutive_misses=2
    )

    assert list(grills) == ["G1"]
    assert skipped == [2, 3]


async def test_refresh_token_login_and_rotation_on_401():
    session = MagicMock()
    session.get = AsyncMock(side_effect=[error_response(401), grill_response()])
    api = GrillApi(session, refresh_token="refresh-0")
    with mock.patch(
        "scripts.dump_grills.async_login_with_refresh_token",
        AsyncMock(
            side_effect=[
                (
                    auth_headers("token-0"),
                    Auth0Tokens(access_token="a0", refresh_token="refresh-1"),
                ),
                (
                    auth_headers("token-1"),
                    Auth0Tokens(access_token="a1", refresh_token="refresh-2"),
                ),
            ]
        ),
    ) as login:
        await api.login()
        assert await api.get_grill_details(1) == {"name": "PB1000SP1"}
    assert [call.args[1] for call in login.call_args_list] == ["refresh-0", "refresh-1"]
    assert sent_headers(session) == [auth_headers("token-0"), auth_headers("token-1")]
