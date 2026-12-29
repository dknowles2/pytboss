import asyncio
import time
from asyncio import Event, Queue, create_task, sleep, timeout
from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock, call, patch

from aiohttp import ClientSession
from aiohttp.test_utils import BaseTestServer, TestServer
from aiohttp.web import (
    Application,
    HTTPInternalServerError,
    Request,
    WebSocketResponse,
    get,
)
from pytest import fixture, raises

from pytboss import wss
from pytboss.exceptions import GrillUnavailable, NotConnectedError, Unauthorized


@fixture
def state_payloads() -> Queue:
    return Queue()


@fixture
def command_payloads() -> Queue:
    return Queue()


@fixture
async def fake_server(
    state_payloads: Queue,
    command_payloads: Queue,
) -> TestServer:
    async def handler(request: Request):
        ws = WebSocketResponse()
        await ws.prepare(request)

        async def pump_status():
            while True:
                payload = await state_payloads.get()
                if isinstance(payload, str):
                    # A raw message, to test bad payloads.
                    await ws.send_str(payload)
                else:
                    await ws.send_json(payload)
                state_payloads.task_done()

        task = create_task(pump_status())
        async for _ in ws:
            await ws.send_json(await command_payloads.get())
            command_payloads.task_done()

        task.cancel()
        await task
        return ws

    app = Application()
    app.add_routes([get("/to/_grill_id_", handler)])
    return TestServer(app)


class MockCallback(Event):
    def __init__(self, want_awaits: int = 0):
        super().__init__()
        self.want_awaits = want_awaits
        self.mock = AsyncMock()

    def reset_mock(self):
        self.mock.reset_mock()
        self.clear()

    def assert_awaited_once_with(self, *args, **kwargs):
        return self.mock.assert_awaited_once_with(*args, **kwargs)

    def assert_has_awaits(self, *args, **kwargs):
        return self.mock.assert_has_awaits(*args, **kwargs)

    def assert_not_awaited(self):
        return self.mock.assert_not_awaited()

    async def __call__(self, *args, **kwargs):
        try:
            return await self.mock(*args, **kwargs)
        finally:
            if self.mock.await_count == self.want_awaits:
                self.set()


@fixture
async def session() -> AsyncGenerator[ClientSession, None]:
    # Close the session here. Do not let the test close it. `conn` closes it
    # with `async with`, but a test that uses only `session` left it open.
    # If each run shows "Unclosed client session", nobody will see a real
    # session that stays open later.
    async with ClientSession() as client_session:
        yield client_session


@fixture
async def conn(
    fake_server: TestServer,
    session: ClientSession,
) -> AsyncGenerator[wss.WebSocketConnection, None]:
    async with fake_server, session:
        yield make_conn(fake_server, session)


def make_conn(fake_server: BaseTestServer, session: ClientSession | None):
    return wss.WebSocketConnection(
        "_grill_id_",
        session=session,
        base_url=str(fake_server.make_url("")),
        app_id="_app_id_",
    )


async def test_connect_disconnect(conn: wss.WebSocketConnection) -> None:
    await conn.connect()
    await conn.disconnect()


async def test_connect_server_error(session: ClientSession) -> None:
    async def handler(request: Request):
        raise HTTPInternalServerError

    app = Application()
    app.add_routes([get("/to/_grill_id_", handler)])
    async with TestServer(app) as fake_server, session:
        conn = make_conn(fake_server, session)
        with raises(GrillUnavailable):
            await conn.connect()


@patch.object(wss.WebSocketConnection, "_backoff_wait")
async def test_reconnect_backoff(mock_wait: AsyncMock, session: ClientSession) -> None:
    responses = [True, False, False, False, False, False, False, False, True]

    async def handler(request: Request):
        if responses and not responses.pop(0):
            raise HTTPInternalServerError
        ws = WebSocketResponse()
        await ws.prepare(request)
        if not responses:
            # Send a status update to trigger the done event.
            await ws.send_json({"status": ["state"]})
            async for msg in ws:
                if msg.data == "close":
                    await ws.close()
        return ws

    app = Application()
    app.add_routes([get("/to/_grill_id_", handler)])
    done = Event()

    async def state_cb(
        status_payload: str | None, temperatures_payload: str | None = None
    ) -> None:
        done.set()

    async with TestServer(app) as fake_server, session:
        conn = make_conn(fake_server, session)
        conn.set_state_callback(state_cb)
        await conn.connect()
        await done.wait()
        await conn.disconnect()
    mock_wait.assert_has_awaits(
        [call(1.0), call(2.0), call(4.0), call(8.0), call(16.0), call(30.0), call(30.0)]
    )


async def test_status(conn: wss.WebSocketConnection, state_payloads: Queue):
    state_callback = MockCallback(1)
    vdata_callback = MockCallback(0)
    conn.set_state_callback(state_callback)
    conn.set_vdata_callback(vdata_callback)
    async with conn:
        await state_payloads.put({"status": ["state"]})
        await state_callback.wait()
        state_callback.assert_awaited_once_with("state")

    vdata_callback.assert_not_awaited()


async def test_command(conn: wss.WebSocketConnection, command_payloads: Queue):
    state_callback = MockCallback()
    vdata_callback = MockCallback()
    conn.set_state_callback(state_callback)
    conn.set_vdata_callback(vdata_callback)
    async with conn:
        payload = {"app_id": "_app_id_", "id": 1, "result": "_result_"}
        await command_payloads.put(payload)
        assert await conn.send_command("cmd", {}, timeout=1) == "_result_"
    state_callback.assert_not_awaited()
    vdata_callback.assert_not_awaited()


async def test_command_not_connected(conn: wss.WebSocketConnection):
    with raises(NotConnectedError):
        await conn.send_command("cmd", {}, timeout=1)


async def test_command_wrong_app_id(
    conn: wss.WebSocketConnection,
    state_payloads: Queue,
    command_payloads: Queue,
):
    state_callback = AsyncMock()
    vdata_callback = AsyncMock()
    conn.set_state_callback(state_callback)
    conn.set_vdata_callback(vdata_callback)
    async with conn:
        # Start the command, but do not await it, so that we can send payloads first.
        cmd_co = conn.send_command("cmd", {}, timeout=1)
        # Send a bad payload on the state queue. The client gets all payloads in
        # the same loop, so the queue is not important here.
        await state_payloads.put(
            {"app_id": "_WRONG_app_id_", "id": 1, "result": "_WRONG_result_"}
        )
        # Now send the correct payload on the command queue.
        await command_payloads.put(
            {"app_id": "_app_id_", "id": 1, "result": "_result_"}
        )
        # All the payloads are in the queue, so we can await now.
        assert "_result_" == await cmd_co

    state_callback.assert_not_awaited()
    vdata_callback.assert_not_awaited()


async def test_malformed_payload_does_not_kill_the_stream(
    conn: wss.WebSocketConnection, state_payloads: Queue
) -> None:
    state_callback = MockCallback(1)
    conn.set_state_callback(state_callback)
    async with conn:
        await state_payloads.put("this is not json")
        await state_payloads.put({"status": ["state"]})
        async with timeout(5):
            await state_callback.wait()
    state_callback.assert_awaited_once_with("state")


async def test_a_frame_of_the_wrong_shape_does_not_kill_the_stream(
    conn: wss.WebSocketConnection, state_payloads: Queue
) -> None:
    """The JSON is valid, but `status` is not the list that the firmware documents.

    The check for bad payloads above covers only text that does not parse.
    This text parses, and then causes an error in the handler (`len()` on an
    int). A different `except` catches it. Without it, one unusual update
    from the server would close the socket until the next reconnect.
    """
    state_callback = MockCallback(1)
    conn.set_state_callback(state_callback)
    async with conn:
        await state_payloads.put({"status": 5})
        await state_payloads.put({"status": ["state"]})
        async with timeout(5):
            await state_callback.wait()
    state_callback.assert_awaited_once_with("state")


async def test_subscriber_exception_does_not_kill_the_stream(
    conn: wss.WebSocketConnection, state_payloads: Queue
) -> None:
    state_callback = MockCallback(2)
    state_callback.mock.side_effect = [RuntimeError("boom"), None]
    conn.set_state_callback(state_callback)
    async with conn:
        await state_payloads.put({"status": ["first"]})
        await state_payloads.put({"status": ["second"]})
        async with timeout(5):
            await state_callback.wait()
    assert state_callback.mock.await_count == 2


async def test_state_callback_may_send_commands(
    conn: wss.WebSocketConnection,
    state_payloads: Queue,
) -> None:
    """The receive loop must not hold the send lock while it calls the callbacks.

    The send must complete, and must not cause a deadlock. (A callback can
    also await a full request and reply, because callbacks now run in their
    own task. A different test below checks this.)
    """
    done = Event()

    async def state_cb(
        status_payload: str | None, temperatures_payload: str | None = None
    ) -> None:
        await conn.send_command_without_answer("cmd", {})
        done.set()

    conn.set_state_callback(state_cb)
    async with conn:
        await state_payloads.put({"status": ["state"]})
        async with timeout(5):
            await done.wait()


async def test_send_when_the_socket_is_gone_raises_not_connected(
    conn: wss.WebSocketConnection,
) -> None:
    async with conn:
        sock = conn._sock
        # Make it look as if the subscribe loop closed the socket.
        conn._sock = None
        with raises(NotConnectedError):
            await conn.send_command("cmd", {}, timeout=1)
        conn._sock = sock  # So that disconnect() can close it correctly.


async def test_disconnect_does_not_wait_out_the_backoff(
    fake_server: TestServer, session: ClientSession
) -> None:
    async with fake_server, session:
        conn = make_conn(fake_server, session)
        await conn.connect()
        assert conn._sock is not None
        # Make the server unavailable, so that the subscribe loop waits before
        # a reconnect after the socket closes.
        with patch.object(conn, "_ws_connect", side_effect=GrillUnavailable("gone")):
            await conn._sock.close()
            await sleep(0.2)  # Let the loop start its wait.
            # The first wait is 1.0 s. disconnect() must not wait for it.
            async with timeout(0.5):
                await conn.disconnect()


async def test_external_session_not_closed():
    """Test that external sessions are not closed when disconnect is called."""
    # Create an external session
    external_session = ClientSession()

    # Create a connection with the external session
    conn = wss.WebSocketConnection("_grill_id_", session=external_session)

    # Disconnect should not close the external session
    await conn.disconnect()

    # The external session should still be open
    assert not external_session.closed

    # Clean up
    await external_session.close()


async def test_status_no_state_callback(conn: wss.WebSocketConnection) -> None:
    # No state callback is registered. The code must ignore the payload with
    # no error.
    await conn._handle_message({"status": ["state"]})


async def deliver_queued_callbacks(conn: wss.WebSocketConnection) -> None:
    """Runs the dispatcher on the items that `_handle_message` put in the queue.

    Tests that call `_handle_message` directly have no dispatch task. The
    dispatch task calls the callbacks, not the read loop.
    """
    task = create_task(conn._dispatch_callbacks())
    try:
        async with timeout(2):
            await conn._callback_queue.join()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_vdata_arrives_on_the_status_push(
    conn: wss.WebSocketConnection,
) -> None:
    """The format that the firmware really sends.

    `sendWSStatus` makes one object and adds the virtual data to it. Thus,
    `data` comes with `status`. It does not have its own message. The state
    callback must also run for the same payload.
    """
    vdata_callback = AsyncMock()
    state_callback = AsyncMock()
    conn.set_vdata_callback(vdata_callback)
    conn.set_state_callback(state_callback)

    await conn._handle_message(
        {"id": -1, "src": "PBx", "status": ["FE0B00"], "data": {"p1T": 165}}
    )
    await deliver_queued_callbacks(conn)

    vdata_callback.assert_awaited_once_with({"p1T": 165})
    state_callback.assert_awaited_once_with("FE0B00")


async def test_status_push_without_vdata(conn: wss.WebSocketConnection) -> None:
    """The firmware adds `data` only when there is data to send."""
    vdata_callback = AsyncMock()
    conn.set_vdata_callback(vdata_callback)
    conn.set_state_callback(AsyncMock())

    await conn._handle_message({"id": -1, "status": ["FE0B00"]})

    vdata_callback.assert_not_awaited()


async def test_vdata_with_no_callback_registered(
    conn: wss.WebSocketConnection,
) -> None:
    # No vdata callback. The code must still handle the state part of the
    # payload.
    state_callback = AsyncMock()
    conn.set_state_callback(state_callback)
    await conn._handle_message({"status": ["FE0B00"], "data": {"p1T": 165}})
    await deliver_queued_callbacks(conn)
    state_callback.assert_awaited_once_with("FE0B00")


async def test_internal_session_closed():
    """On disconnect, the code closes the session that it made, and removes it.

    Now `connect()` makes the session, not the constructor. Thus, a transport
    that never connected has no session to close. Also, when you make a
    transport, it does not make an aiohttp session that the caller must close.
    """
    conn = wss.WebSocketConnection("_grill_id_")
    assert conn._session is None

    session = ClientSession()
    conn._session = session
    await conn.disconnect()

    assert session.closed
    assert conn._session is None


async def test_the_transport_is_reusable_after_disconnect(fake_server: TestServer):
    """You can connect a transport again after a disconnect.

    Before, `disconnect()` closed the session that the constructor made, and
    the code did not make it again. Thus, a second `connect()` failed on a
    closed session.
    """
    async with fake_server:
        conn = wss.WebSocketConnection(
            "_grill_id_", base_url=str(fake_server.make_url("")), app_id="_app_id_"
        )
        await conn.connect()
        await conn.disconnect()

        await conn.connect()
        assert conn._session is not None
        assert not conn._session.closed
        await conn.disconnect()


async def test_a_closed_caller_session_is_reported(fake_server: TestServer):
    """The caller manages a session that the caller gave. The code does not make it again."""
    async with fake_server:
        session = ClientSession()
        conn = wss.WebSocketConnection(
            "_grill_id_",
            session=session,
            base_url=str(fake_server.make_url("")),
            app_id="_app_id_",
        )
        await session.close()

        with raises(NotConnectedError):
            await conn.connect()


async def test_connecting_twice_does_not_strand_the_first_task(
    fake_server: TestServer,
):
    """Before, the second `connect()` replaced `_subscribe_task`."""
    async with fake_server:
        conn = wss.WebSocketConnection(
            "_grill_id_", base_url=str(fake_server.make_url("")), app_id="_app_id_"
        )
        await conn.connect()
        first = conn._subscribe_task

        await conn.connect()

        assert first is not None
        assert first.done()
        assert conn._subscribe_task is not first
        await conn.disconnect()


async def test_disconnect_clears_the_subscribed_flag(fake_server: TestServer):
    """The flag means "the loop reads data". After a disconnect, the loop does not read.

    If the flag stays set, the next `connect()` returns before the new
    subscribe task starts to read.
    """
    async with fake_server:
        conn = wss.WebSocketConnection(
            "_grill_id_", base_url=str(fake_server.make_url("")), app_id="_app_id_"
        )
        await conn.connect()
        assert conn._subscribed.is_set()

        await conn.disconnect()

        assert not conn._subscribed.is_set()


async def test_concurrent_connects_leave_one_live_socket(
    session: ClientSession,
) -> None:
    """Two callers both pass the check while the task is still None.

    Without the lock, both open a socket, and the second socket replaces the
    first. The first socket and its task stay open with no reference. Thus,
    `disconnect()` cannot find them, and the session to the server stays open
    until the process stops.
    """
    sockets: list[WebSocketResponse] = []

    async def handler(request: Request):
        ws = WebSocketResponse()
        await ws.prepare(request)
        sockets.append(ws)
        async for _ in ws:
            pass
        return ws

    app = Application()
    app.add_routes([get("/to/_grill_id_", handler)])
    async with TestServer(app) as fake_server, session:
        conn = make_conn(fake_server, session)
        await asyncio.gather(conn.connect(), conn.connect())
        await conn.disconnect()

    assert [ws for ws in sockets if not ws.closed] == []


async def test_disconnect_does_not_wait_out_a_handshake(
    session: ClientSession,
) -> None:
    """`ws_connect` is the only await that the flags cannot stop."""
    conn = wss.WebSocketConnection("_grill_id_", session=session)
    started = Event()

    async def never_finishes():
        started.set()
        await sleep(30)
        raise AssertionError("unreachable")

    conn._ws_connect = never_finishes  # type: ignore[method-assign]
    conn._keep_running = True
    conn._sock = None
    conn._subscribe_task = conn._loop.create_task(conn._subscribe())
    await started.wait()

    started_stopping = time.monotonic()
    async with timeout(5):
        await conn.disconnect()
    # Check the time, not only the timeout above. Code that waits for the
    # handshake to complete also stops at that timeout and returns normally.
    # Thus, the timeout alone cannot show the difference.
    assert time.monotonic() - started_stopping < 1
    assert conn.is_connected() is False


async def test_a_handshake_that_beats_the_wind_down_is_not_served(
    session: ClientSession,
) -> None:
    """Usually the cancel occurs first, but this is not always true.

    The test sets the state directly, and does not run the two at the same
    time. The loop starts with the stop already requested. This is the state
    after a cancel that occurred too late.
    """
    conn = wss.WebSocketConnection("_grill_id_", session=session)
    sock = AsyncMock()
    sock.closed = False

    async def hands_over_a_socket_after_the_stop():
        # The stop request arrives during the handshake, and the cancel occurs
        # too late. Thus, the loop gets an open socket, but it must not use it.
        conn._keep_running = False
        return sock

    conn._ws_connect = hands_over_a_socket_after_the_stop  # type: ignore[method-assign]
    conn._keep_running = True
    conn._sock = None

    await conn._subscribe()

    sock.close.assert_awaited_once()
    assert conn._sock is None


async def test_stopping_from_a_dispatched_callback_says_so(
    session: ClientSession,
) -> None:
    """If the subscribe task awaits itself, it never returns.

    asyncio raises an error here itself, but only when the await starts, and
    the message says that a task awaits itself. Our message gives the real
    mistake, so the reader does not have to find it.
    """
    conn = wss.WebSocketConnection("_grill_id_", session=session)
    conn._subscribe_task = asyncio.current_task()

    with raises(RuntimeError, match="Cannot stop this transport"):
        await conn._stop_subscribing()


async def test_disconnect_still_fails_commands_in_flight(
    conn: wss.WebSocketConnection,
) -> None:
    """The reason that the code awaits the subscribe task, and does not cancel it.

    If the code cancelled it, `_fail_pending_commands()` after the read loop
    would not run. Then each command that waits for a reply would wait for
    its full timeout.
    """
    async with conn:
        task = create_task(conn.send_command("PB.GetState", {}, timeout=30))
        await sleep(0.1)  # Let the command be sent.
        await conn.disconnect()
        async with timeout(3):
            with raises(NotConnectedError):
                await task


async def test_a_cancellation_we_did_not_ask_for_is_not_swallowed(
    session: ClientSession,
) -> None:
    """`_keep_running` cannot show which code cancelled the task.

    The stop code clears it before it cancels the task. Thus, during a
    disconnect it is False, whatever code cancelled. If a timeout of the
    caller occurred at that time, the code would return normally. The caller
    asked for a timeout, but would get a result that shows no problem.
    """
    conn = wss.WebSocketConnection("_grill_id_", session=session)
    started = Event()

    async def never_finishes():
        started.set()
        await sleep(30)
        raise AssertionError("unreachable")

    conn._ws_connect = never_finishes  # type: ignore[method-assign]
    conn._keep_running = True
    conn._sock = None
    task = conn._loop.create_task(conn._subscribe())
    await started.wait()

    # The stop code changed the flag, but the stop code did not send the
    # cancel below.
    conn._keep_running = False
    task.cancel()

    with raises(asyncio.CancelledError):
        await task


async def test_an_outside_disconnect_is_not_blocked_by_a_parked_callback(
    conn: wss.WebSocketConnection,
    state_payloads: Queue,
) -> None:
    """A slow subscriber must not stop `disconnect()`.

    The callbacks run in the dispatch task, not in the read loop. Thus, the
    stop code does not wait for user code. The subscribe task stops quickly,
    and the code cancels the waiting callback with the dispatch task.
    """
    in_callback = Event()

    async def on_state(
        status_payload: str | None, temperatures_payload: str | None = None
    ) -> None:
        in_callback.set()
        await sleep(3600)  # A subscriber that never returns.

    conn.set_state_callback(on_state)
    await conn.connect()
    await state_payloads.put({"status": ["FE0B00"]})
    async with timeout(3):
        await in_callback.wait()

    async with timeout(3):
        await conn.disconnect()


async def test_a_callback_calling_disconnect_is_told_no(
    conn: wss.WebSocketConnection,
    state_payloads: Queue,
) -> None:
    """The check for calls from inside a callback also covers the dispatch task.

    `disconnect()` cancels the dispatch task when it stops. From inside a
    callback, that call would cancel its own caller. Thus, the code refuses
    it, as it does from the read loop.
    """
    callback_saw: list[BaseException] = []
    done = Event()

    async def on_state(
        status_payload: str | None, temperatures_payload: str | None = None
    ) -> None:
        if done.is_set():
            return
        try:
            await conn.disconnect()
        except RuntimeError as ex:
            callback_saw.append(ex)
        done.set()

    conn.set_state_callback(on_state)
    await conn.connect()
    await state_payloads.put({"status": ["FE0B00"]})
    async with timeout(3):
        await done.wait()

    assert len(callback_saw) == 1
    with raises(RuntimeError, match="Cannot stop this transport"):
        raise callback_saw[0]
    await conn.disconnect()  # From outside a callback, it works as usual.


@patch.object(wss.WebSocketConnection, "_backoff_wait")
async def test_reconnect_survives_the_grill_vanishing_from_the_network(
    mock_wait: AsyncMock,
    conn: wss.WebSocketConnection,
) -> None:
    """A server that is not available raises `ClientConnectorError`, not a handshake error.

    Before, the code changed only `WSServerHandshakeError`. Thus, in the
    usual case (the network stops fully), `except GrillUnavailable` in the
    reconnect loop did not catch the error. This stopped the automatic
    reconnect that this class must do, and there was no message.
    """
    await conn.connect()
    task = conn._subscribe_task
    assert task is not None

    # The grill leaves the network. The stream ends, and each reconnect now
    # goes to a port where nothing replies.
    conn._url = "ws://127.0.0.1:9/to/_grill_id_"
    assert conn._sock is not None
    await conn._sock.close()

    for _ in range(100):
        await sleep(0.05)
        if mock_wait.await_count >= 2:
            break

    assert not task.done(), (
        f"reconnect loop died: {task.exception()!r}"
        if task.done() and task.exception()
        else "reconnect loop ended"
    )
    assert mock_wait.await_count >= 2  # It really tries again.
    await conn.disconnect()


async def test_a_dead_subscribe_task_does_not_poison_disconnect(
    fake_server: TestServer,
) -> None:
    """`disconnect()` must complete also when the subscribe task failed.

    Before, the code raised the error of the failed task again. Thus, all
    later calls to `disconnect()` failed in the same way, and the code never
    closed its session after the await.
    """
    async with fake_server:
        conn = make_conn(fake_server, session=None)
        await conn.connect()
        task = conn._subscribe_task
        assert task is not None
        owned_session = conn._session
        assert owned_session is not None

        # An error that the reconnect code does not expect stops the task.
        with patch.object(
            conn, "_ws_connect", AsyncMock(side_effect=RuntimeError("boom"))
        ):
            assert conn._sock is not None
            await conn._sock.close()
            async with timeout(5):
                with raises(RuntimeError):
                    await task

            await conn.disconnect()

        assert conn._subscribe_task is None
        assert owned_session.closed
        await conn.disconnect()  # A second call also has no error.


async def test_a_temperatures_only_push_reaches_the_callback_as_temperatures(
    conn: wss.WebSocketConnection, state_payloads: Queue
) -> None:
    """The firmware adds items to the status array only in some conditions, so `["FE0C..."]` can occur.

    `sendMCUCommand` clears the two messages at each command, and the
    firmware sets them again one packet at a time. Thus, an update just
    after a user sends a command can contain only the temperatures message.
    Before, the code used the position in the array, and gave it as the
    *status* payload. The status code of all boards needs the FE0B prefix,
    and returns nothing for other data. Thus, the temperatures were lost
    with no error.
    """
    temps_frame = "FE0C0107000105"
    state_callback = MockCallback(2)
    conn.set_state_callback(state_callback)
    async with conn:
        await state_payloads.put({"status": [temps_frame]})
        await state_payloads.put({"status": ["FE0B00", temps_frame]})
        async with timeout(5):
            await state_callback.wait()
    state_callback.assert_has_awaits(
        [
            call(None, temps_frame),  # Sorted by its own prefix.
            call("FE0B00", temps_frame),  # The case with two messages does not change.
        ]
    )


async def test_a_failed_connect_does_not_leak_the_owned_session() -> None:
    """`http.connect()` cleans up after a failure. This one left its session open.

    A config flow that makes a new transport for each attempt left one
    `ClientSession` open for each retry. aiohttp showed "Unclosed client
    session" for each one.
    """
    conn = wss.WebSocketConnection("_grill_id_", base_url="ws://127.0.0.1:9")
    with raises(GrillUnavailable):
        await conn.connect()
    assert conn._session is None  # Closed and removed. It did not stay open.


async def test_disconnect_interrupts_a_connect_stuck_in_its_handshake() -> None:
    """`connect()` holds the lifecycle lock during its handshake.

    The handshake of the reconnect loop could be cancelled, but the
    handshake of `connect()` could not. `disconnect()` waits for the lock
    that `connect()` holds. Thus, it waited for the full aiohttp session
    timeout (some minutes), for a handshake to a host that never replies.
    """
    conn = wss.WebSocketConnection("_grill_id_", base_url="ws://127.0.0.1:9")
    hang = Event()

    async def hung_handshake():
        await hang.wait()
        raise AssertionError("unreachable")

    with patch.object(conn, "_ws_connect", hung_handshake):
        connect_task = create_task(conn.connect())
        await sleep(0.1)  # Let it get the lock and wait in the handshake.

        async with timeout(3):
            await conn.disconnect()

        with raises(NotConnectedError, match="disconnect"):
            async with timeout(3):
                await connect_task
    hang.set()


async def test_a_callback_can_await_a_full_round_trip(
    conn: wss.WebSocketConnection,
    state_payloads: Queue,
    command_payloads: Queue,
) -> None:
    """An RPC that a state callback sends must complete quickly.

    Before, the read loop awaited the callbacks itself. Thus, a callback that
    awaited a command waited for a reply that only the read loop could give,
    but the read loop waited for the callback. The command waited for its
    full timeout while the reply stayed in the socket, and all state updates
    waited after it.
    """
    import time

    outcome: dict = {}
    done = Event()

    async def on_state(
        status_payload: str | None, temperatures_payload: str | None = None
    ) -> None:
        if done.is_set():
            return
        start = time.monotonic()
        outcome["result"] = await conn.send_command("RPC.Ping", {}, timeout=5)
        outcome["elapsed"] = time.monotonic() - start
        done.set()

    conn.set_state_callback(on_state)
    async with conn:
        await command_payloads.put({"app_id": "_app_id_", "id": 1, "result": "pong"})
        await state_payloads.put({"status": ["FE0B00"]})
        async with timeout(4):
            await done.wait()

    assert outcome["result"] == "pong"
    assert outcome["elapsed"] < 2  # It got a reply. It did not wait for the timeout.


async def test_a_cancel_that_never_landed_does_not_mark_the_next_one(
    conn: wss.WebSocketConnection,
) -> None:
    """The `finally` of the reconnect loop must clear `_handshake_cancelled`.

    The flag means "this code started the next cancel". If the handshake
    completes before the cancel, no cancel occurs to clear the flag. If the
    flag stays set, the code thinks that the *next* cancel (from the caller)
    came from this code, and ignores it. Then a shutdown is lost. A mutation
    test found this: without the reset, all tests passed.
    """
    await conn.connect()

    # A cancel that did not occur.
    conn._handshake_cancelled = True

    # The stream ends. The loop reconnects, and the handshake of the
    # reconnect must clear the flag in its finally.
    assert conn._sock is not None
    await conn._sock.close()
    async with timeout(5):
        while conn._sock is None or conn._sock.closed:
            await sleep(0.01)

    assert conn._handshake_cancelled is False
    await conn.disconnect()


async def test_disconnect_survives_an_externally_cancelled_subscribe_task(
    fake_server: TestServer,
) -> None:
    """A cancel of the subscribe task from other code must not break disconnect().

    A shutdown or a test harness can cancel the subscribe task. If the code
    awaits a cancelled task, `CancelledError` occurs again, and
    `except Exception` does not catch it. Before, the error went from
    `disconnect()` to a caller that did not ask for a cancel. Also, the
    session stayed open, and the dispatch task continued with no reference.
    """
    async with fake_server:
        conn = make_conn(fake_server, session=None)  # The transport makes the session.
        await conn.connect()
        owned = conn._session
        assert owned is not None
        sub, disp = conn._subscribe_task, conn._dispatch_task
        assert sub is not None and disp is not None

        sub.cancel()
        with raises(asyncio.CancelledError):
            await sub

        # A normal disconnect from a caller that is NOT cancelled.
        async with timeout(3):
            await conn.disconnect()

        assert owned.closed  # The session did not stay open.
        assert disp.done()  # The dispatch task stopped.
        assert conn._subscribe_task is None


async def test_a_cancellation_aimed_at_the_caller_is_still_honoured(
    fake_server: TestServer,
) -> None:
    """The catch for a failed task must not ignore a cancel of our own task.

    If the task that runs `disconnect()` is cancelled while it waits for the
    stop, the code must raise that cancel. The code ignores only a cancel of
    the *subscribe task*.
    """
    async with fake_server:
        conn = make_conn(fake_server, session=None)
        await conn.connect()

        # A subscribe task that never returns from the await. Thus, the
        # disconnect waits for it, and we can cancel the disconnect.
        never = asyncio.Event()

        async def hang() -> None:
            await never.wait()

        hang_task = asyncio.get_running_loop().create_task(hang())
        conn._subscribe_task = hang_task

        stopper = asyncio.create_task(conn.disconnect())
        await sleep(0.1)  # Let it get to `await self._subscribe_task`.
        stopper.cancel()
        with raises(asyncio.CancelledError):
            await stopper  # The cancel of the caller was raised, not ignored.

        never.set()
        hang_task.cancel()
        await asyncio.gather(hang_task, return_exceptions=True)


async def test_auth_websocket_connects_and_sends_auth_frame(
    session: ClientSession,
) -> None:
    received_auth: list[dict] = []

    async def handler(request: Request):
        ws = WebSocketResponse()
        await ws.prepare(request)
        msg = await ws.receive_json()
        received_auth.append(msg)
        await ws.send_json({"type": "auth", "success": True})
        async for req in ws:
            payload = req.json()
            await ws.send_json({"id": payload["id"], "result": {"ok": True}})
        return ws

    app = Application()
    app.add_routes([get("/to-auth/_grill_id_", handler)])
    async with TestServer(app) as server, session:
        conn = wss.WebSocketConnection(
            "_grill_id_",
            session=session,
            base_url=str(server.make_url("")),
            auth_token="secret-jwt",
            auth_env="prod",
        )
        await conn.connect()
        try:
            assert received_auth == [
                {"type": "auth", "credential": "secret-jwt", "env": "prod"}
            ]
            assert await conn.send_command("RPC.Ping", {}) == {"ok": True}
        finally:
            await conn.disconnect()


async def test_auth_websocket_omits_env_when_none(session: ClientSession) -> None:
    received_auth: list[dict] = []

    async def handler(request: Request):
        ws = WebSocketResponse()
        await ws.prepare(request)
        received_auth.append(await ws.receive_json())
        await ws.send_json({"type": "auth", "success": True})
        async for _ in ws:
            pass
        return ws

    app = Application()
    app.add_routes([get("/to-auth/_grill_id_", handler)])
    async with TestServer(app) as server, session:
        conn = wss.WebSocketConnection(
            "_grill_id_",
            session=session,
            base_url=str(server.make_url("")),
            auth_token="secret-jwt",
            auth_env=None,
        )
        await conn.connect()
        await conn.disconnect()
    assert received_auth == [{"type": "auth", "credential": "secret-jwt"}]


async def test_auth_websocket_raises_unauthorized_on_rejected_auth(
    session: ClientSession,
) -> None:
    async def handler(request: Request):
        ws = WebSocketResponse()
        await ws.prepare(request)
        await ws.receive_json()
        await ws.send_json({"type": "auth", "success": False})
        await ws.close()
        return ws

    app = Application()
    app.add_routes([get("/to-auth/_grill_id_", handler)])
    async with TestServer(app) as server, session:
        conn = wss.WebSocketConnection(
            "_grill_id_",
            session=session,
            base_url=str(server.make_url("")),
            auth_token="bad-token",
        )
        with raises(Unauthorized):
            await conn.connect()
        assert not conn.is_connected()


async def test_auth_websocket_raises_unavailable_on_timeout_or_early_close(
    session: ClientSession,
) -> None:
    async def hang_handler(request: Request):
        ws = WebSocketResponse()
        await ws.prepare(request)
        await ws.receive_json()
        await sleep(5)
        return ws

    async def close_handler(request: Request):
        ws = WebSocketResponse()
        await ws.prepare(request)
        await ws.receive_json()
        await ws.close()
        return ws

    app = Application()
    app.add_routes(
        [
            get("/to-auth/hang", hang_handler),
            get("/to-auth/close", close_handler),
        ]
    )
    async with TestServer(app) as server, session:
        conn_hang = wss.WebSocketConnection(
            "hang",
            session=session,
            base_url=str(server.make_url("")),
            auth_token="tok",
            auth_timeout=0.1,
        )
        with raises(GrillUnavailable):
            await conn_hang.connect()

        conn_close = wss.WebSocketConnection(
            "close",
            session=session,
            base_url=str(server.make_url("")),
            auth_token="tok",
        )
        with raises(GrillUnavailable):
            await conn_close.connect()


async def test_auth_websocket_supports_async_token_provider_on_reconnect(
    session: ClientSession,
) -> None:
    tokens = iter(["tok-1", "tok-2"])
    received: list[str] = []
    reconnected = Event()

    async def get_token() -> str:
        return next(tokens)

    async def handler(request: Request):
        ws = WebSocketResponse()
        await ws.prepare(request)
        msg = await ws.receive_json()
        received.append(msg["credential"])
        await ws.send_json({"type": "auth", "success": True})
        if len(received) == 1:
            await ws.close()
        else:
            reconnected.set()
            async for _ in ws:
                pass
        return ws

    app = Application()
    app.add_routes([get("/to-auth/_grill_id_", handler)])
    async with TestServer(app) as server, session:
        conn = wss.WebSocketConnection(
            "_grill_id_",
            session=session,
            base_url=str(server.make_url("")),
            auth_token=get_token,
        )
        with patch.object(wss.WebSocketConnection, "_backoff_wait", AsyncMock()):
            await conn.connect()
            try:
                async with timeout(3):
                    await reconnected.wait()
            finally:
                await conn.disconnect()

    assert received == ["tok-1", "tok-2"]


async def test_awake_interval_sends_periodic_pings(session: ClientSession) -> None:
    pings = 0
    got_two = Event()

    async def handler(request: Request):
        nonlocal pings
        ws = WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            payload = msg.json()
            if payload.get("method") == "RPC.Ping":
                pings += 1
                if pings >= 2:
                    got_two.set()
            await ws.send_json({"id": payload["id"], "result": None})
        return ws

    app = Application()
    app.add_routes([get("/to/_grill_id_", handler)])
    async with TestServer(app) as server, session:
        conn = wss.WebSocketConnection(
            "_grill_id_",
            session=session,
            base_url=str(server.make_url("")),
            awake_interval=0.05,
        )
        await conn.connect()
        try:
            async with timeout(3):
                await got_two.wait()
        finally:
            await conn.disconnect()
    assert pings >= 2


async def test_wss_init_validates_auth_and_awake_params() -> None:
    with raises(ValueError):
        wss.WebSocketConnection("g1", auth_token="")
    with raises(ValueError):
        wss.WebSocketConnection("g1", auth_token="   ")
    with raises(TypeError):
        wss.WebSocketConnection("g1", auth_token=123)  # type: ignore[arg-type]
    with raises(TypeError):
        wss.WebSocketConnection("g1", auth_env=123)  # type: ignore[arg-type]
    with raises(TypeError):
        wss.WebSocketConnection("g1", auth_timeout=True)
    with raises(TypeError):
        wss.WebSocketConnection("g1", auth_timeout="1")  # type: ignore[arg-type]
    with raises(ValueError):
        wss.WebSocketConnection("g1", auth_timeout=0)
    with raises(ValueError):
        wss.WebSocketConnection("g1", auth_timeout=-1)
    with raises(ValueError):
        wss.WebSocketConnection("g1", auth_timeout=float("nan"))
    with raises(ValueError):
        wss.WebSocketConnection("g1", auth_timeout=float("inf"))
    with raises(TypeError):
        wss.WebSocketConnection("g1", awake_interval=False)
    with raises(TypeError):
        wss.WebSocketConnection("g1", awake_interval="5")  # type: ignore[arg-type]
    with raises(ValueError):
        wss.WebSocketConnection("g1", awake_interval=0)
    with raises(ValueError):
        wss.WebSocketConnection("g1", awake_interval=-1)
    with raises(ValueError):
        wss.WebSocketConnection("g1", awake_interval=float("nan"))
    with raises(ValueError):
        wss.WebSocketConnection("g1", awake_interval=float("inf"))

    # Trailing slash on base_url and whitespace on auth_env are normalized.
    conn = wss.WebSocketConnection(
        "g1", base_url="wss://example.com/", auth_token="tok", auth_env="   "
    )
    assert conn._url == "wss://example.com/to-auth/g1"
    assert conn._auth_env is None

    conn_stage = wss.WebSocketConnection("g1", auth_token="tok", auth_env="  stage  ")
    assert conn_stage._auth_env == "stage"


async def test_auth_ignores_pre_auth_noise_and_non_bool_success(
    session: ClientSession,
) -> None:
    async def handler(request: Request):
        ws = WebSocketResponse()
        await ws.prepare(request)
        await ws.receive_json()
        await ws.send_bytes(b"\x00\x01")
        await ws.send_str("not-json")
        await ws.send_json([1, 2, 3])
        await ws.send_json({"status": ["FE0B"]})
        await ws.send_json({"type": "auth", "success": "true"})
        await ws.send_json({"type": "auth", "success": 1})
        await ws.send_json({"type": "auth", "success": True})
        async for _ in ws:
            pass
        return ws

    app = Application()
    app.add_routes([get("/to-auth/_grill_id_", handler)])
    async with TestServer(app) as server, session:
        conn = wss.WebSocketConnection(
            "_grill_id_",
            session=session,
            base_url=str(server.make_url("")),
            auth_token=lambda: "sync-token",
        )
        await conn.connect()
        assert conn.is_connected()
        await conn.disconnect()


async def test_auth_resolves_token_before_opening_socket_and_enforces_timeout(
    session: ClientSession,
) -> None:
    ws_opened = False

    async def handler(request: Request):
        nonlocal ws_opened
        ws_opened = True
        ws = WebSocketResponse()
        await ws.prepare(request)
        return ws

    async def hanging_token() -> str:
        await sleep(5)
        return "never"

    app = Application()
    app.add_routes([get("/to-auth/_grill_id_", handler)])
    async with TestServer(app) as server, session:
        conn_hang = wss.WebSocketConnection(
            "_grill_id_",
            session=session,
            base_url=str(server.make_url("")),
            auth_token=hanging_token,
            auth_timeout=0.05,
        )
        with raises(GrillUnavailable):
            await conn_hang.connect()
        assert not ws_opened

        conn_empty = wss.WebSocketConnection(
            "_grill_id_",
            session=session,
            base_url=str(server.make_url("")),
            auth_token=lambda: "   ",
        )
        with raises(Unauthorized):
            await conn_empty.connect()
        assert not ws_opened


async def test_auth_failure_closes_owned_session() -> None:
    async def handler(request: Request):
        ws = WebSocketResponse()
        await ws.prepare(request)
        await ws.receive_json()
        await ws.send_json({"type": "auth", "success": False, "message": "expired"})
        async for _ in ws:
            pass
        return ws

    app = Application()
    app.add_routes([get("/to-auth/_grill_id_", handler)])
    async with TestServer(app) as server:
        conn = wss.WebSocketConnection(
            "_grill_id_",
            session=None,
            base_url=str(server.make_url("")),
            auth_token="expired-tok",
        )
        with raises(Unauthorized, match="expired"):
            await conn.connect()
        assert conn._session is None


async def test_static_token_unauthorized_on_reconnect_stops_subscribe_and_awake(
    session: ClientSession,
) -> None:
    attempts = 0

    async def handler(request: Request):
        nonlocal attempts
        attempts += 1
        ws = WebSocketResponse()
        await ws.prepare(request)
        await ws.receive_json()
        if attempts == 1:
            await ws.send_json({"type": "auth", "success": True})
            await ws.close()
        else:
            await ws.send_json({"type": "auth", "success": False, "error": "revoked"})
            await ws.close()
        return ws

    app = Application()
    app.add_routes([get("/to-auth/_grill_id_", handler)])
    async with TestServer(app) as server, session:
        conn = wss.WebSocketConnection(
            "_grill_id_",
            session=session,
            base_url=str(server.make_url("")),
            auth_token="static-tok",
            # Long interval proves _awake_task was cancelled, not naturally exited.
            awake_interval=30.0,
        )
        with patch.object(wss.WebSocketConnection, "_backoff_wait", AsyncMock()):
            await conn.connect()
            assert conn._subscribe_task is not None
            assert conn._awake_task is not None
            async with timeout(3):
                await conn._subscribe_task
            assert not conn._keep_running
            assert not conn._subscribed.is_set()
            await asyncio.gather(conn._awake_task, return_exceptions=True)
            assert conn._awake_task.cancelled()
            await conn.disconnect()
            assert conn._awake_task is None
    assert attempts == 2


async def test_callable_token_retries_after_unauthorized_on_reconnect(
    session: ClientSession, caplog
) -> None:
    tokens = iter(["tok-1", "bad-tok", "tok-2"])
    reconnected = Event()
    received: list[str] = []

    async def handler(request: Request):
        ws = WebSocketResponse()
        await ws.prepare(request)
        msg = await ws.receive_json()
        cred = msg["credential"]
        received.append(cred)
        if cred == "bad-tok":
            await ws.send_json({"type": "auth", "success": False, "error": "bad jwt"})
            await ws.close()
            return ws
        await ws.send_json({"type": "auth", "success": True})
        if cred == "tok-1":
            await ws.close()
        else:
            reconnected.set()
            async for _ in ws:
                pass
        return ws

    app = Application()
    app.add_routes([get("/to-auth/_grill_id_", handler)])
    async with TestServer(app) as server, session:
        conn = wss.WebSocketConnection(
            "_grill_id_",
            session=session,
            base_url=str(server.make_url("")),
            auth_token=lambda: next(tokens),
        )
        with (
            caplog.at_level("WARNING"),
            patch.object(
                wss.WebSocketConnection, "_backoff_wait", AsyncMock()
            ) as mock_wait,
        ):
            await conn.connect()
            try:
                async with timeout(3):
                    await reconnected.wait()
            finally:
                await conn.disconnect()
    assert received == ["tok-1", "bad-tok", "tok-2"]
    mock_wait.assert_awaited_once_with(1.0)
    assert any(
        r.levelname == "WARNING" and "bad jwt" in r.message and "1.00s" in r.message
        for r in caplog.records
    )


async def test_external_cancellation_of_connect_cancels_auth_task_and_closes_socket(
    session: ClientSession,
) -> None:
    auth_received = Event()
    server_closed = Event()

    async def handler(request: Request):
        ws = WebSocketResponse()
        await ws.prepare(request)
        await ws.receive_json()
        auth_received.set()
        async for _ in ws:
            pass
        server_closed.set()
        return ws

    app = Application()
    app.add_routes([get("/to-auth/_grill_id_", handler)])
    async with TestServer(app) as server, session:
        conn = wss.WebSocketConnection(
            "_grill_id_",
            session=session,
            base_url=str(server.make_url("")),
            auth_token="tok",
            auth_timeout=5.0,
        )
        connect_task = create_task(conn.connect())
        async with timeout(3):
            await auth_received.wait()
        connect_task.cancel()
        with raises(asyncio.CancelledError):
            await connect_task
        async with timeout(3):
            await server_closed.wait()
        assert conn._connect_task is None
        assert not conn.is_connected()


async def test_stop_subscribing_cleans_awake_and_dispatch_when_subscribe_is_none(
    session: ClientSession,
) -> None:
    conn = wss.WebSocketConnection("_grill_id_", session=session, awake_interval=30.0)
    never = Event()
    conn._awake_task = create_task(never.wait())
    conn._dispatch_task = create_task(never.wait())
    conn._subscribed.set()
    await conn._stop_subscribing()
    assert conn._awake_task is None
    assert conn._dispatch_task is None
    assert not conn._subscribed.is_set()


async def test_disconnect_during_auth_handshake_cancels_cleanly(
    session: ClientSession,
) -> None:
    auth_received = Event()

    async def handler(request: Request):
        ws = WebSocketResponse()
        await ws.prepare(request)
        await ws.receive_json()
        auth_received.set()
        await sleep(5)
        return ws

    app = Application()
    app.add_routes([get("/to-auth/_grill_id_", handler)])
    async with TestServer(app) as server, session:
        conn = wss.WebSocketConnection(
            "_grill_id_",
            session=session,
            base_url=str(server.make_url("")),
            auth_token="tok",
            auth_timeout=5.0,
        )
        connect_task = create_task(conn.connect())
        async with timeout(3):
            await auth_received.wait()
        await conn.disconnect()
        with raises(NotConnectedError):
            await connect_task
        assert not conn.is_connected()
