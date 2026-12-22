"""HTTP connection support for PitBoss grills on the local network.

Mongoose OS accepts RPCs at `http://<grill-ip>/rpc`. These are the same RPCs
that the Dansons WebSocket server sends to the grill. Thus, this library can
use them with no changes, and the vendor's cloud is not used.

**Some grills do not accept HTTP connections.** Firmware version `16.x` (on
the PBC2, PBD, PBE, PBL2 and PBT boards) has no HTTP server. Mongoose grills
accept HTTP only when the `http.enable` setting is on. This setting is
different on each grill. You cannot know it from the model or the firmware
version.

This module does not turn the setting on. If it is off, `connect()` fails.
Callers must check first, over a transport that already works::

    try:
        http = await boss.config.get_config("http")
    except RPCError:
        http = {}  # The grill does not run Mongoose OS.
    if http.get("enable"):
        ...  # You can use an HttpConnection with this grill.

See https://github.com/dknowles2/pytboss/issues/505.
"""

import asyncio
import logging
from asyncio import AbstractEventLoop
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout

from .exceptions import NotConnectedError, RPCError
from .transport import DEFAULT_TIMEOUT, Transport, _rpc_error

_LOGGER = logging.getLogger("pytboss")


class HttpConnection(Transport):
    """Local network transport for PitBoss grills, with the Mongoose OS HTTP RPC.

    **The grill cannot send updates over HTTP.** With HTTP, the grill only
    replies to requests. Thus, this transport never calls the state or VData
    callbacks, as `pytboss.ble.BleConnection` and
    `pytboss.wss.WebSocketConnection` do. Callbacks that you give to
    `subscribe_state()` and `subscribe_vdata()` do not run. To get the state,
    call `PitBoss.get_state()` at regular intervals. Each call sends an RPC and
    updates the stored state that the other methods of the API read. Thus, the
    other methods work the same.

    Also, there is no reconnect loop, as in the WebSocket transport. Each call
    is a separate request. There is no connection to lose or to open again. If
    the grill is not available, the next call raises `NotConnectedError`. When
    the grill is available again, calls work again automatically.
    """

    def __init__(
        self,
        host: str,
        *,
        session: ClientSession | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        loop: AbstractEventLoop | None = None,
    ) -> None:
        """Initializes an HttpConnection.

        :param host: The address of the grill on the local network. Use a host
            name or `host:port`. The code always uses plain HTTP, because the
            firmware has no TLS certificate.
        :param session: The aiohttp ClientSession to use. If `None`,
            `connect()` makes a session and `disconnect()` closes it.
        :param timeout: The number of seconds to wait for the reply to one
            request.
        :param loop: The asyncio loop to use. If `None`, the code uses the
            running loop.
        """
        super().__init__(loop=loop)
        self._url = f"http://{host}/rpc"
        self._timeout = ClientTimeout(total=timeout)
        self._session = session
        # The caller must close a session that the caller gave. This code
        # closes only a session that it made. `connect()` makes the session
        # again, so you can use this transport again after `disconnect()`.
        self._session_owned = session is None
        # These two flags are different. `_started` is True after `connect()`
        # and before `disconnect()`. `_connected` is True if the grill replied
        # to the last request.
        self._started = False
        self._connected = False
        self._pending: set[asyncio.Task] = set()

    async def connect(self) -> None:
        """Checks that the grill replies to RPCs at this address.

        HTTP has no connection to open. Thus, this method sends an `RPC.Ping`
        (with no password) to make sure that the grill replies. If the address
        is incorrect, or if `http.enable` is off on the grill, the error occurs
        here, not on a later call.

        :raise pytboss.exceptions.NotConnectedError: If there is no reply.
        """
        if self._session is None or self._session.closed:
            if not self._session_owned:
                raise NotConnectedError("The session given to this transport is closed")
            self._session = ClientSession(loop=self._loop)
        # Set these before the ping, so that `_send_prepared_command` sends
        # it. If the ping fails, the code below clears them.
        self._started = True
        self._connected = True
        try:
            await self.send_command("RPC.Ping", {})
        except BaseException as ex:
            # Catch `BaseException`, not `Exception`. If a caller cancels the
            # task (for example, a config flow with a timeout on `connect()`),
            # `Exception` does not catch it. Then this cleanup does not run.
            # The transport says that it is connected, and the session that
            # it opened stays open. This occurs again at each retry.
            self._started = False
            self._connected = False
            await self._close_session()
            if isinstance(ex, TimeoutError):
                # With the default timeout of `send_command`, the RPC timeout
                # occurs before the aiohttp timeout. Thus, the code in
                # `_send_prepared_command` that changes the error for a grill
                # that does not reply does not run. Change the error here
                # also. If not, this method raises `TimeoutError`, not the
                # documented error.
                raise NotConnectedError(
                    f"Could not reach {self._url}: no answer"
                ) from ex
            raise

    async def disconnect(self) -> None:
        """Stops the use of the grill, and closes the session if this code made it.

        The transport stays stopped until you call `connect()` again. A
        session that the caller gave stays open, because it belongs to the
        caller. Thus, only this flag stops a command from being sent on it.
        """
        self._started = False
        self._connected = False
        for task in list(self._pending):
            task.cancel()
        self._pending.clear()
        await self._close_session()

    async def _close_session(self) -> None:
        if self._session_owned and self._session is not None:
            if not self._session.closed:
                await self._session.close()
            self._session = None

    def is_connected(self) -> bool:
        """Returns True if the grill replied to the last request.

        There is no connection that stays open. Thus, this returns the result
        of the last request. It is `True` after a successful `connect()`,
        until a request cannot get to the grill.
        """
        return (
            self._started
            and self._connected
            and self._session is not None
            and not self._session.closed
        )

    async def send_command_without_answer(
        self, method: str, params: dict, *, timeout: float | None = None
    ) -> None:
        """Sends a command, and does not wait for the reply.

        The code sends the request in a background task. The other
        transports only write to the socket. Here, a request is complete only
        after the code reads the response. Callers use this method for
        commands that the board cannot reply to. For example, after
        `Sys.Reboot`, the board reboots before it can reply. If the code
        waited, it would wait for the full timeout, and then raise
        `NotConnectedError` to a caller that does not expect it.

        :param method: The method to call.
        :param params: Parameters to send with the command.
        :param timeout: Not used. The code does not wait, so no timeout can
            occur.
        :raise pytboss.exceptions.NotConnectedError: If the transport is not
            connected. The code raises it here, and not in the background
            task. "The board rebooted before it replied" and "the code sent
            nothing" are different results. The other transports raise an
            error for the second result. `reboot()` must not show success on a
            transport that was never connected.
        """
        if not self._started or self._session is None or self._session.closed:
            raise NotConnectedError("Not connected")
        cmd = await self._prepare_command(method, params)
        task = self._loop.create_task(self._send_and_forget(cmd))
        # Keep a reference to the task, so that Python does not delete it
        # while it runs, and so that `disconnect()` can stop it.
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _send_and_forget(self, cmd: dict) -> None:
        try:
            await self._send_prepared_command(cmd)
        except Exception as ex:  # noqa: BLE001
            # No caller waits for the result. For a command that the board
            # cannot reply to, this is the expected result.
            _LOGGER.debug("No answer to %s, as expected: %s", cmd["method"], ex)

    async def _send_prepared_command(self, cmd: dict) -> None:
        # Use `_started`, not `_connected`. A failed request sets
        # `_connected` to false, but this transport must recover
        # automatically on the next call. Only `disconnect()` must stop all
        # later calls.
        if not self._started or self._session is None or self._session.closed:
            raise NotConnectedError("Not connected")
        _LOGGER.debug("--> %s", cmd)
        try:
            async with self._session.post(
                self._url, json=cmd, timeout=self._timeout
            ) as resp:
                if resp.status != 200:
                    # Use `_rpc_error`, so that a 401 becomes
                    # `Unauthorized`. A caller that asks the user for the
                    # password again catches this error. Mongoose sends a
                    # 401 when `rpc.auth_file` is set.
                    raise _rpc_error(
                        {
                            "code": resp.status,
                            "message": f"{self._url} answered HTTP {resp.status}",
                        }
                    )
                # Mongoose does not always set the JSON content type.
                try:
                    payload: Any = await resp.json(content_type=None)
                except ValueError as ex:
                    # A 200 reply that is not JSON is not from this
                    # protocol. For example, an incorrect address can go to
                    # the admin page of a router. Without this code, the
                    # error is `JSONDecodeError`. That error is not
                    # documented here, and callers do not catch it.
                    raise RPCError(
                        f"{self._url} answered with something that is not JSON"
                    ) from ex
        except (ClientError, TimeoutError) as ex:
            # The code cannot get to the grill. (The grill did not refuse the
            # call.) Raise a lost connection error, so that callers do the
            # same as for a WebSocket that closed.
            #
            # Catch `TimeoutError` and `ClientError`. A refused connection
            # raises `ClientError`. A host that does not reply (it has no
            # power, it is in sleep mode, or it is on a different network)
            # causes a timeout. `ClientTimeout` raises `asyncio.TimeoutError`
            # for that, which is not a `ClientError`. No reply is the most
            # usual case.
            self._connected = False
            raise NotConnectedError(f"Could not reach {self._url}: {ex}") from ex
        except asyncio.CancelledError:
            # The RPC timeout of the caller (`asyncio.timeout` in
            # `Transport.send_command`) expired during the request. With the
            # default settings, that timeout occurs before the aiohttp
            # timeout. Without this code, the branch above does not run, and
            # `is_connected()` continues to return `True` for a grill that
            # does not reply.
            self._connected = False
            raise
        _LOGGER.debug("<-- %s", payload)
        if not isinstance(payload, dict):
            raise RPCError(f"Expected a JSON object, got {type(payload).__name__}")
        self._connected = True
        # An HTTP reply is always for the request that caused it, whatever
        # ID the firmware sent back. Set the ID to the request ID. If not,
        # a firmware that sends no ID (or a different ID) makes the caller
        # wait until its timeout expires.
        if payload.get("id") != cmd["id"]:
            _LOGGER.debug("Reply id %r != request id %r", payload.get("id"), cmd["id"])
            payload["id"] = cmd["id"]
        await self._on_command_response(payload)
