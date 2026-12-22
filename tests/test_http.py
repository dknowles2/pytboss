"""Tests for the local HTTP transport.

These tests use a real aiohttp server in place of the firmware's `/rpc`
endpoint, not a mock session. Thus, the tests use the JSON format, the status
codes and the content type as the grill sends them.
"""

import asyncio
from typing import Any
from unittest import mock

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from pytboss.config import Config
from pytboss.exceptions import NotConnectedError, RPCError, Unauthorized
from pytboss.http import HttpConnection
from pytboss.transport import Transport


class FakeMongooseRpc:
    """A fake of the firmware's `/rpc` endpoint.

    It does the important things that the firmware does: it sends back the
    request ID, it does not send `result` for handlers that return nothing,
    and it sends `Unauthorized` as `checkPassword` does.
    """

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.password = ""
        self.content_type: str | None = None  # None means text/plain, as in Mongoose.
        self.echo_id: bool = True
        self.status = 200

    async def handle(self, request: web.Request) -> web.Response:
        cmd = await request.json()
        self.requests.append(cmd)
        if self.status != 200:
            return web.Response(status=self.status, text="nope")

        resp: dict[str, Any] = {"id": cmd["id"] if self.echo_id else 9999}
        method = cmd["method"]
        params = cmd.get("params") or {}

        if self.password and method.startswith("PB.") and "psw" not in params:
            resp["error"] = {"code": 401, "message": "Unauthorized"}
        elif method == "RPC.Ping":
            resp["result"] = {}
        elif method == "PB.GetState":
            resp["result"] = {"sc_11": "FE0B", "sc_12": "FE0C"}
        elif method == "PB.WiFiAwakeWDT":
            pass  # Returns null: there is no `result` key.
        elif method == "Boom":
            resp["error"] = {"code": -1, "message": "kaboom"}
        else:
            resp["result"] = {"echo": method}
        return web.json_response(resp, content_type=self.content_type or "text/plain")


@pytest.fixture
async def rpc() -> FakeMongooseRpc:
    return FakeMongooseRpc()


@pytest.fixture
async def server(rpc: FakeMongooseRpc):
    app = web.Application()
    app.router.add_post("/rpc", rpc.handle)
    server = TestServer(app)
    await server.start_server()
    yield server
    await server.close()


@pytest.fixture
def host(server: TestServer) -> str:
    return f"{server.host}:{server.port}"


async def test_connect_pings_and_reports_connected(host, rpc):
    conn = HttpConnection(host)
    assert not conn.is_connected()
    await conn.connect()
    try:
        assert conn.is_connected()
        assert rpc.requests[0]["method"] == "RPC.Ping"
    finally:
        await conn.disconnect()


async def test_send_command_round_trips(host):
    conn = HttpConnection(host)
    await conn.connect()
    try:
        assert await conn.send_command("PB.GetState", {}) == {
            "sc_11": "FE0B",
            "sc_12": "FE0C",
        }
    finally:
        await conn.disconnect()


async def test_result_less_reply_is_not_an_error(host):
    """`PB.WiFiAwakeWDT` returns null. A reply without `result` is a success."""
    conn = HttpConnection(host)
    await conn.connect()
    try:
        assert await conn.send_command("PB.WiFiAwakeWDT", {}) is None
    finally:
        await conn.disconnect()


async def test_error_payload_raises(host):
    conn = HttpConnection(host)
    await conn.connect()
    try:
        with pytest.raises(RPCError, match="kaboom"):
            await conn.send_command("Boom", {})
    finally:
        await conn.disconnect()


async def test_unauthorized_is_raised_as_unauthorized(host, rpc):
    """A method that checks the password fails without `psw`, as in the firmware."""
    rpc.password = "hunter2"
    conn = HttpConnection(host)
    await conn.connect()  # RPC.Ping does not check the password.
    try:
        with pytest.raises(Unauthorized):
            await conn.send_command("PB.GetState", {})
    finally:
        await conn.disconnect()


async def test_a_reply_with_the_wrong_id_still_resolves(host, rpc):
    """An HTTP reply is for its request. Thus, an incorrect ID in the reply must not stop it."""
    rpc.echo_id = False
    conn = HttpConnection(host)
    await conn.connect()
    try:
        async with asyncio.timeout(5):
            assert await conn.send_command("PB.GetState", {}) == {
                "sc_11": "FE0B",
                "sc_12": "FE0C",
            }
    finally:
        await conn.disconnect()


async def test_json_content_type_is_also_accepted(host, rpc):
    rpc.content_type = "application/json"
    conn = HttpConnection(host)
    await conn.connect()
    try:
        # The same value as in the text/plain test. The test checks that the
        # body decodes in the same way. `is not None` would not find a failure.
        assert await conn.send_command("PB.GetState", {}) == {
            "sc_11": "FE0B",
            "sc_12": "FE0C",
        }
    finally:
        await conn.disconnect()


async def test_http_error_status_raises_rpc_error(host, rpc):
    conn = HttpConnection(host)
    await conn.connect()
    rpc.status = 404
    try:
        with pytest.raises(RPCError, match="HTTP 404"):
            await conn.send_command("PB.GetState", {})
    finally:
        await conn.disconnect()


async def test_connect_fails_when_nothing_answers(server):
    """A grill with `http.enable` off looks like this: nothing replies on the port."""
    port = server.port
    await server.close()
    conn = HttpConnection(f"127.0.0.1:{port}")
    with pytest.raises(NotConnectedError):
        await conn.connect()
    assert not conn.is_connected()


async def test_an_unreachable_grill_reports_not_connected(host, server):
    conn = HttpConnection(host)
    await conn.connect()
    assert conn.is_connected()
    await server.close()
    with pytest.raises(NotConnectedError):
        await conn.send_command("PB.GetState", {})
    assert not conn.is_connected()
    await conn.disconnect()


async def test_the_transport_is_reusable_after_disconnect(host):
    """A reconnect must work. The code makes a new session, and does not use the old one."""
    conn = HttpConnection(host)
    await conn.connect()
    await conn.disconnect()
    assert not conn.is_connected()
    await conn.connect()
    try:
        assert conn.is_connected()
        assert await conn.send_command("PB.GetState", {}) is not None
    finally:
        await conn.disconnect()


async def test_a_caller_supplied_session_is_left_open(host):
    session = ClientSession()
    try:
        conn = HttpConnection(host, session=session)
        await conn.connect()
        await conn.disconnect()
        assert not session.closed
        # And the transport still works after that.
        await conn.connect()
        assert await conn.send_command("PB.GetState", {}) is not None
        await conn.disconnect()
    finally:
        await session.close()


async def test_state_callbacks_never_fire(host):
    """The grill cannot send updates. The callbacks exist, but the code never calls them."""
    seen: list = []

    async def on_state(status=None, temperatures=None):
        seen.append((status, temperatures))

    conn = HttpConnection(host)
    conn.set_state_callback(on_state)
    await conn.connect()
    try:
        await conn.send_command("PB.GetState", {})
        assert seen == []
    finally:
        await conn.disconnect()


async def test_a_silent_grill_is_reported_as_not_connected():
    """For a caller, a refused connection and no reply are the same thing.

    A refused connection raises `ClientError`. A host that does not reply
    causes a timeout, and `ClientTimeout` raises `asyncio.TimeoutError` for
    it. That is not a `ClientError`. No reply is the most usual case. A grill
    that has no power, is in sleep mode, or is on a different network does not
    send a reset.
    """

    async def never_answers(request: web.Request) -> web.Response:
        await asyncio.sleep(30)
        raise AssertionError("unreachable")

    app = web.Application()
    app.router.add_post("/rpc", never_answers)
    server = TestServer(app)
    await server.start_server()
    try:
        conn = HttpConnection(f"{server.host}:{server.port}", timeout=0.1)
        with pytest.raises(NotConnectedError):
            await conn.connect()
        assert conn.is_connected() is False
    finally:
        await server.close()


async def _documented_discovery(config: Config) -> bool:
    """The example from the docstring of this module, with no changes.

    We run it as a test, because callers use it to decide if they show the
    local option. Thus, it must work on grills without an `http` section, and
    on grills with one.
    """
    try:
        http = await config.get_config("http")
    except RPCError:
        http = {}
    return bool(http.get("enable"))


@pytest.mark.parametrize(
    "reply,want",
    [
        ({"enable": True}, True),
        ({"enable": False}, False),
        ({}, False),  # The reply is empty: there is no section.
    ],
)
async def test_documented_discovery_answers_for_every_grill(reply, want):
    conn = mock.AsyncMock(spec=Transport)
    conn.send_command.return_value = reply
    assert await _documented_discovery(Config(conn)) is want


async def test_documented_discovery_survives_a_missing_section():
    """A grill that returns an error for an unknown key must not cause an error for the caller.

    The ESP-IDF firmware replies to `Config.Get`, but it has no `http`
    section. Thus, this is the other way that the same check can fail.
    """
    conn = mock.AsyncMock(spec=Transport)
    conn.send_command.side_effect = RPCError("No such key", -1)
    assert await _documented_discovery(Config(conn)) is False


async def test_a_command_after_disconnect_is_refused(host, rpc):
    """The session of the caller stays open, so only the transport can stop the request.

    Home Assistant always gives a session, so this is the usual case. If not,
    an update that is in progress when the entry unloads would continue to
    send requests to the grill with no error.
    """
    async with ClientSession() as session:
        conn = HttpConnection(host, session=session)
        await conn.connect()
        sent = len(rpc.requests)
        await conn.disconnect()

        with pytest.raises(NotConnectedError):
            await conn.send_command("PB.GetState", {})

        assert len(rpc.requests) == sent
        assert conn.is_connected() is False


async def test_a_command_before_connect_is_refused(host, rpc):
    """`connect()` checks that the grill is available."""
    async with ClientSession() as session:
        conn = HttpConnection(host, session=session)
        with pytest.raises(NotConnectedError):
            await conn.send_command("PB.GetState", {})
        assert rpc.requests == []


async def test_a_failed_request_does_not_end_the_transport(host, rpc):
    """A grill that becomes unavailable must work again later. A disconnect is different.

    The class documentation says this. There is no reconnect loop, because
    each call is separate. If one call fails, the next call can still work.
    """
    conn = HttpConnection(host)
    await conn.connect()
    try:
        rpc.status = 503
        with pytest.raises(RPCError):
            await conn.send_command("PB.GetState", {})

        rpc.status = 200
        assert await conn.send_command("PB.GetState", {}) == {
            "sc_11": "FE0B",
            "sc_12": "FE0C",
        }
        assert conn.is_connected() is True
    finally:
        await conn.disconnect()


async def test_send_command_without_answer_does_not_wait(host, rpc):
    """`reboot()` uses this method, because the board cannot reply.

    Here, a request is complete only after the code reads the response.
    Thus, if the code waited, it would wait for the full timeout, and then
    raise an exception to a caller that does not expect it.
    """
    hung = asyncio.Event()

    async def never_answers(request: web.Request) -> web.Response:
        hung.set()
        await asyncio.sleep(30)
        raise AssertionError("unreachable")

    app = web.Application()
    app.router.add_post("/rpc", never_answers)
    server = TestServer(app)
    await server.start_server()
    try:
        conn = HttpConnection(f"{server.host}:{server.port}", timeout=5)
        # Connect manually. `connect()` sends a ping, and this server never
        # replies. That is the purpose of this server.
        conn._session = ClientSession()
        conn._started = True
        try:
            async with asyncio.timeout(2):
                await conn.send_command_without_answer("Sys.Reboot", {})
            # The request was sent, but the code did not wait for it.
            async with asyncio.timeout(2):
                await hung.wait()
        finally:
            # Here the transport owns the session, so this also closes it.
            await conn.disconnect()
    finally:
        await server.close()


async def test_disconnect_stops_a_request_still_in_flight():
    """The code must really stop the request, not only remove it from the set.

    The old version checked `_pending == set()`. The `clear()` in
    `disconnect()` made this pass, also if no task was cancelled. A mutation
    test showed this: with no `task.cancel()`, the test still passed. Now the
    request really waits on the server, and the test checks how the task
    ends.
    """
    in_flight = asyncio.Event()

    async def handler(request: web.Request) -> web.Response:
        cmd = await request.json()
        if cmd["method"] == "RPC.Ping":
            return web.json_response(
                {"id": cmd["id"], "result": {}}, content_type="text/plain"
            )
        in_flight.set()
        await asyncio.sleep(30)
        raise AssertionError("unreachable")

    app = web.Application()
    app.router.add_post("/rpc", handler)
    server = TestServer(app)
    await server.start_server()
    try:
        conn = HttpConnection(f"{server.host}:{server.port}")
        await conn.connect()
        await conn.send_command_without_answer("Sys.Reboot", {})
        async with asyncio.timeout(3):
            await in_flight.wait()  # The request was really sent.
        task = next(iter(conn._pending))

        await conn.disconnect()

        async with asyncio.timeout(3):
            await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
        assert conn._pending == set()
    finally:
        await server.close()


async def test_a_non_json_body_is_reported_as_an_rpc_error():
    """An incorrect address that goes to a different server gives this reply.

    `JSONDecodeError` is a `ValueError`. Thus, the `except (ClientError,
    TimeoutError)` in the transport does not catch it, and the caller gets
    an error that is not documented.
    """

    async def html(request: web.Request) -> web.Response:
        return web.Response(text="<html>router admin</html>", content_type="text/html")

    app = web.Application()
    app.router.add_post("/rpc", html)
    server = TestServer(app)
    await server.start_server()
    try:
        conn = HttpConnection(f"{server.host}:{server.port}")
        with pytest.raises(RPCError):
            await conn.connect()
    finally:
        await server.close()


async def test_http_401_arrives_as_unauthorized(host, rpc):
    """Firmware with `rpc.auth_file` set refuses the request in the HTTP layer.

    Callers catch `Unauthorized` to ask for the password again. An
    `RPCError` looks like a general failure.
    """
    conn = HttpConnection(host)
    await conn.connect()
    try:
        rpc.status = 401
        with pytest.raises(Unauthorized):
            await conn.send_command("PB.GetState", {})
    finally:
        await conn.disconnect()


async def test_is_connected_stops_lying_when_the_grill_goes_silent():
    """A grill that replied one time and then stopped must show as not connected.

    With the default settings, the RPC timeout occurs before the aiohttp
    timeout. Thus, the request is cancelled. It does not get a timeout in
    the `except` that clears `_connected`. Before, `is_connected()`
    continued to return `True` forever for a grill that stopped replying.
    """
    calls = 0

    async def handler(request: web.Request) -> web.Response:
        nonlocal calls
        calls += 1
        cmd = await request.json()
        if calls == 1:
            return web.json_response(
                {"id": cmd["id"], "result": {}}, content_type="text/plain"
            )
        await asyncio.sleep(30)
        raise AssertionError("unreachable")

    app = web.Application()
    app.router.add_post("/rpc", handler)
    server = TestServer(app)
    await server.start_server()
    try:
        # The aiohttp timeout is high, so that the RPC timeout below occurs
        # first. The default values give the same order (30.0 and 30.0, rounded
        # up).
        conn = HttpConnection(f"{server.host}:{server.port}", timeout=5)
        await conn.connect()
        assert conn.is_connected()

        with pytest.raises(TimeoutError):
            await conn.send_command("PB.GetState", {}, timeout=0.1)

        assert not conn.is_connected()
        await conn.disconnect()
    finally:
        await server.close()


async def test_a_cancelled_connect_rolls_back():
    """A config flow with a timeout on `connect()` cancels it.

    `except Exception` does not catch `CancelledError`. Thus, the cleanup did
    not run. The transport continued to say that it was connected, and the
    session that it opened stayed open. This occurred again at each retry.
    """

    async def never_answers(request: web.Request) -> web.Response:
        await asyncio.sleep(30)
        raise AssertionError("unreachable")

    app = web.Application()
    app.router.add_post("/rpc", never_answers)
    server = TestServer(app)
    await server.start_server()
    try:
        conn = HttpConnection(f"{server.host}:{server.port}")
        task = asyncio.create_task(conn.connect())
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert not conn.is_connected()
        assert conn._session is None  # The session was closed. It did not stay open.
    finally:
        await server.close()


async def test_connect_maps_a_bare_timeout_to_the_documented_error(host):
    """`connect()` must raise `NotConnectedError` when there is no reply.

    With the default timeout of `send_command`, the RPC timeout occurs before
    the aiohttp timeout. Thus, the code in `_send_prepared_command` that
    changes the error did not run, and the caller got `TimeoutError`.
    """
    conn = HttpConnection(host)
    with (
        mock.patch.object(
            conn, "send_command", mock.AsyncMock(side_effect=TimeoutError)
        ),
        pytest.raises(NotConnectedError),
    ):
        await conn.connect()
    assert not conn.is_connected()


async def test_fire_and_forget_on_a_dead_transport_says_so(host):
    """The three transports must do the same thing for a send that cannot work.

    BLE and WSS raise `NotConnectedError` synchronously from
    `send_command_without_answer`. Here, the check was in the background
    task, where `_send_and_forget` ignored it. Thus, `PitBoss.reboot()` over
    HTTP showed success on a transport that never connected, or that was
    disconnected.
    """
    conn = HttpConnection(host)

    # The transport never connected.
    with pytest.raises(NotConnectedError):
        await conn.send_command_without_answer("Sys.Reboot", {})

    # The transport connected, and then `disconnect()` was called.
    await conn.connect()
    await conn.disconnect()
    with pytest.raises(NotConnectedError):
        await conn.send_command_without_answer("Sys.Reboot", {})


async def test_fire_and_forget_still_swallows_the_expected_silence(rpc, host):
    """A board that reboots before it replies does not cause an error."""
    conn = HttpConnection(host)
    await conn.connect()
    rpc.status = 500  # The request fails. No caller waits for it.
    await conn.send_command_without_answer("Sys.Reboot", {})
    for task in list(conn._pending):
        await asyncio.gather(task, return_exceptions=True)
    await conn.disconnect()
