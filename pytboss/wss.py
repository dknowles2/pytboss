"""WebSocket connection support for PitBoss grills."""

import asyncio
import inspect
import logging
import math
from asyncio import AbstractEventLoop, Event, Lock, Queue, Task
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any
from uuid import uuid4

from aiohttp import (
    ClientError,
    ClientSession,
    ClientWebSocketResponse,
    WSMsgType,
)

from .exceptions import GrillUnavailable, NotConnectedError, Unauthorized
from .transport import Transport

_BASE_URL = "wss://socket.dansonscorp.com"
_LOGGER = logging.getLogger("pytboss")
_MAX_BACKOFF_TIME = 30.0
_DEFAULT_AUTH_TIMEOUT = 6.0

AuthTokenProvider = str | Callable[[], Awaitable[str] | str]
"""A static bearer token or callable returning one for `/to-auth/` connections."""


def _validate_positive_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a positive number, not {type(value).__name__}")
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise ValueError(f"{name} must be a finite positive number, got {value}")
    return result


class WebSocketConnection(Transport):
    """WebSocket transport for PitBoss grills.

    If the connection closes, this transport reconnects automatically.
    `pytboss.ble.BleConnection` does not do this. The time between attempts
    doubles each time, up to `_MAX_BACKOFF_TIME` seconds.
    """

    def __init__(
        self,
        grill_id: str,
        session: ClientSession | None = None,
        loop: AbstractEventLoop | None = None,
        app_id: str | None = None,
        base_url: str = _BASE_URL,
        *,
        auth_token: AuthTokenProvider | None = None,
        auth_env: str | None = "prod",
        auth_timeout: float = _DEFAULT_AUTH_TIMEOUT,
        awake_interval: float | None = None,
    ):
        """Initializes a WebSocketConnection.

        :param grill_id: The unique ID of the grill.
        :param session: The aiohttp ClientSession to use. If `None`, the code makes one.
        :param loop: The asyncio loop to use. If `None`, the code uses the default loop.
        :param app_id: A unique ID for this client session. If None, the code
            makes one automatically.
        :param base_url: The base URL for connections.
        :param auth_token: Optional bearer token (or callable returning one) for
            the authenticated `/to-auth/{grill_id}` endpoint. When `None`, uses
            the legacy unauthenticated `/to/{grill_id}` endpoint.
        :param auth_env: Environment tag sent in the auth frame (default `"prod"`).
            Omitted from the frame if `None` or empty.
        :param auth_timeout: Seconds to wait for the auth confirmation frame
            (default `6.0`).
        :param awake_interval: Optional keepalive interval in seconds. When set,
            periodically sends `RPC.Ping` while connected to keep the session
            alive. (For authenticated `PB.WiFiAwakeWDT` fast updates, call
            `PitBoss.request_fast_updates()`.)
        """
        super().__init__(loop=loop)
        if auth_token is not None:
            if isinstance(auth_token, str):
                if not auth_token.strip():
                    raise ValueError("auth_token must not be empty")
            elif not callable(auth_token):
                raise TypeError(
                    "auth_token must be a str, callable, or None, "
                    f"not {type(auth_token).__name__}"
                )
        if auth_env is not None and not isinstance(auth_env, str):
            raise TypeError(
                f"auth_env must be a str or None, not {type(auth_env).__name__}"
            )
        self._auth_token: AuthTokenProvider | None = auth_token
        self._auth_env: str | None = (
            auth_env.strip() or None if auth_env is not None else None
        )
        self._auth_timeout = _validate_positive_float(auth_timeout, "auth_timeout")
        self._awake_interval: float | None = (
            _validate_positive_float(awake_interval, "awake_interval")
            if awake_interval is not None
            else None
        )
        # The caller must close a session that the caller gave. This code
        # closes only a session that it made. `connect()` makes the session
        # again, so you can use this transport again after `disconnect()`.
        self._session = session
        self._session_owned = session is None
        self._sock_lock = Lock()  # Lets only one operation on self._sock run at a time.
        self._sock: ClientWebSocketResponse | None = None
        route = "to-auth" if auth_token is not None else "to"
        self._url = f"{base_url.rstrip('/')}/{route}/{grill_id}"
        self._app_id = app_id or str(uuid4()).split("-")[-1]
        self._subscribe_task: Task | None = None
        # A separate task calls the callbacks. This queue gives the data to
        # that task. Thus, the read loop never waits for user code. If it
        # did, a callback that sends an RPC would wait for a reply that only
        # the read loop can give, but the read loop waits for the callback.
        # The command would wait for its full timeout, and all state updates
        # would wait after it. The code makes a new queue at each connect,
        # so that an old message from a previous session never goes to a new
        # session.
        self._callback_queue: Queue[tuple[str, Any]] = Queue()
        self._dispatch_task: Task | None = None
        self._awake_task: Task | None = None
        self._subscribed = Event()
        self._stopping = Event()
        self._keep_running = False
        self._connect_task: Task | None = None
        # True if this code started the next cancellation. `_keep_running`
        # cannot tell us this. The stop code clears it before it cancels the
        # task. Thus, during a disconnect it is False, whatever code cancelled.
        self._handshake_cancelled = False
        # Lets only one connect or disconnect run at a time. The code awaits
        # while it opens a socket. Without this lock, two callers can both
        # pass the check, and both open a socket. Then the second socket
        # replaces the first. The first socket and its task stay open, and
        # `disconnect()` cannot find them. This lock is different from
        # `_sock_lock`, which lets only one send run at a time.
        self._lifecycle_lock = Lock()

    async def connect(self) -> None:
        """Starts the connection to the device.

        You can call this again after a disconnect. If you call it two times,
        the first subscribe task does not stay open with no reference.

        :raise pytboss.exceptions.NotConnectedError: If the caller gave a
            session, and that session is now closed.
        """
        self._check_not_reentrant()
        async with self._lifecycle_lock:
            await self._connect_locked()

    async def _connect_locked(self) -> None:
        await self._stop_subscribing()
        if self._session is None or self._session.closed:
            if not self._session_owned:
                raise NotConnectedError("The session given to this transport is closed")
            self._session = ClientSession(loop=self._loop)
        # Run this as a task, for the same reason that the reconnect loop
        # uses a task: a flag cannot stop a handshake that is in progress.
        # `disconnect()` cancels `_connect_task` *before* it gets the
        # lifecycle lock (which this call holds). Thus, a caller does not
        # wait for a stopped handshake for the full aiohttp session timeout.
        self._connect_task = self._loop.create_task(self._ws_connect())
        try:
            self._sock = await self._connect_task
            self._keep_running = True
            self._stopping.clear()
            self._callback_queue = Queue()
            self._subscribe_task = self._loop.create_task(self._subscribe())
            self._dispatch_task = self._loop.create_task(self._dispatch_callbacks())
            if self._awake_interval is not None:
                self._awake_task = self._loop.create_task(self._awake_loop())
        except BaseException as ex:
            # Cancel any still-running handshake/auth task (and close any
            # socket it already returned in a same-turn completion race) so an
            # external cancellation does not leak an open WebSocket on a
            # caller-owned session.
            await self._cleanup_connect_task()
            # This is the same cleanup as in `http.connect()`. If a connect
            # fails or is cancelled, the session that this call opened must
            # be closed. If not, a config flow that makes a new transport
            # for each attempt leaves one session open for each retry.
            if self._session_owned and self._session is not None:
                if not self._session.closed:
                    await self._session.close()
                self._session = None
            if isinstance(ex, asyncio.CancelledError) and self._handshake_cancelled:
                raise NotConnectedError(
                    "disconnect() was called while connecting"
                ) from ex
            raise
        finally:
            self._connect_task = None
            self._handshake_cancelled = False
        await self._subscribed.wait()

    def _check_not_reentrant(self) -> None:
        """Refuses a connect or disconnect from a callback that this code is calling.

        If the subscribe task awaits itself, it never returns. Thus, the code
        raises an error, and does not stop. The code checks *before* it gets
        the lifecycle lock. After that point, the caller would wait for the
        lock, while the lock holder waits for the subscribe task that this
        caller runs on. That is a deadlock. This check must prevent it, not
        cause it.
        """
        current = asyncio.current_task()
        if current is not None and (
            current is self._subscribe_task
            or current is self._dispatch_task
            or current is self._awake_task
        ):
            raise RuntimeError(
                "Cannot stop this transport from a callback it is dispatching"
            )

    async def _stop_subscribing(self) -> None:
        """Stops the subscribe, awake, and dispatch tasks, if they run."""
        self._check_not_reentrant()
        self._keep_running = False
        self._stopping.set()
        if self._subscribe_task is not None:
            # A flag cannot stop the handshake, because aiohttp cannot
            # interrupt `ws_connect`. Thus, the code cancels the handshake
            # directly. The code awaits the subscribe task, and does not cancel
            # it. Thus, `_fail_pending_commands()` after its read loop runs, and
            # commands that wait for replies fail now, not after a timeout.
            if self._connect_task is not None:
                self._handshake_cancelled = True
                self._connect_task.cancel()
            if self._sock is not None and not self._sock.closed:
                await self._sock.close()
            try:
                # A task that failed raises its error again here. Before, the
                # code did not catch it. Then `disconnect()` failed the same way
                # on all later calls, and the lines below (which clear the state,
                # and close the session that this code made) never ran.
                await self._subscribe_task
            except asyncio.CancelledError:
                # Other code *cancelled* the subscribe task (for example, a
                # shutdown, or a test harness that stops tasks). Our caller was not
                # cancelled. `except Exception` does not catch this. Before, the
                # error went from `disconnect()` to a caller that did not ask for
                # a cancel. Also, the code below did not cancel the dispatch task
                # or close the session. A cancel of *this* task is different, and
                # the code must still raise it.
                task = asyncio.current_task()
                if task is not None and task.cancelling() > 0:
                    raise
                _LOGGER.debug("Subscribe task was cancelled")
            except Exception:
                _LOGGER.exception("Subscribe task ended with an unhandled error")
            finally:
                self._subscribe_task = None
                # The event means "the loop reads data". If it stays set, the
                # next `connect()` returns before the loop reads again.
                self._subscribed.clear()
        self._subscribed.clear()
        if self._awake_task is not None:
            self._awake_task.cancel()
            try:
                await self._awake_task
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is not None and task.cancelling() > 0:
                    raise
            finally:
                self._awake_task = None
        if self._dispatch_task is not None:
            # Cancel the task. Do not wait for the queue to empty. To empty it,
            # the code must await user callbacks. If a callback stops, then
            # `disconnect()` also stops. This task exists to prevent that.
            self._dispatch_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._dispatch_task
            self._dispatch_task = None

    async def disconnect(self) -> None:
        """Stops the connection to the device.

        If this code made the aiohttp session (you did not give a `session` to
        `__init__`), this also closes it. It also waits until the background
        reconnect and subscribe task stops.
        """
        self._check_not_reentrant()
        # Cancel before the code gets the lock. A `connect()` that waits in
        # its handshake HOLDS the lock. If this code waited for the lock
        # first, it would wait for the full aiohttp session timeout.
        if (handshake := self._connect_task) is not None:
            self._handshake_cancelled = True
            handshake.cancel()
        async with self._lifecycle_lock:
            await self._disconnect_locked()

    async def _disconnect_locked(self) -> None:
        # Wakes the subscribe task if it waits before a reconnect. If not,
        # this call waits until the end of that sleep.
        await self._stop_subscribing()
        # Close only a session that this code made.
        if self._session_owned and self._session is not None:
            if not self._session.closed:
                await self._session.close()
            self._session = None

    async def _resolve_auth_token(self) -> str:
        token_source = self._auth_token
        resolved: Any
        if callable(token_source):
            resolved = token_source()
            if inspect.isawaitable(resolved):
                resolved = await resolved
        else:
            resolved = token_source
        if not isinstance(resolved, str) or not resolved.strip():
            raise Unauthorized("Invalid WebSocket authentication token")
        return resolved

    async def _authenticate_ws(self, sock: ClientWebSocketResponse, token: str) -> None:
        payload: dict[str, Any] = {"type": "auth", "credential": token}
        if self._auth_env:
            payload["env"] = self._auth_env
        async with asyncio.timeout(self._auth_timeout):
            await sock.send_json(payload)
            async for msg in sock:
                if msg.type is not WSMsgType.TEXT:
                    continue
                try:
                    data = msg.json()
                except ValueError:
                    continue
                if (
                    isinstance(data, dict)
                    and data.get("type") == "auth"
                    and isinstance(data.get("success"), bool)
                ):
                    if data["success"]:
                        return
                    detail = data.get("message") or data.get("error")
                    msg_text = (
                        f"Authentication failed for WebSocket: {detail}"
                        if detail
                        else "Authentication failed for WebSocket"
                    )
                    raise Unauthorized(msg_text)
        raise GrillUnavailable("WebSocket closed before authentication completed")

    async def _ws_connect(self) -> ClientWebSocketResponse:
        _LOGGER.debug("Connecting to WebSocket")
        if self._session is None:
            raise NotConnectedError("Not connected")
        token: str | None = None
        if self._auth_token is not None:
            try:
                async with asyncio.timeout(self._auth_timeout):
                    token = await self._resolve_auth_token()
            except (ClientError, OSError, TimeoutError) as ex:
                _LOGGER.debug("Failed to resolve WebSocket auth token: %s", ex)
                raise GrillUnavailable(str(ex)) from ex
        try:
            sock = await self._session.ws_connect(self._url)
        except (ClientError, OSError, TimeoutError) as ex:
            # All network errors here mean the same thing: the code cannot get
            # to the grill now. Before, the code changed only the handshake
            # error. Then `ClientConnectorError` (the error from a server that
            # is offline, or from a network that stops) was not caught by
            # `except GrillUnavailable` in the reconnect loop. This stopped the
            # automatic reconnect that this class must do.
            _LOGGER.debug("Failed to connect: %s", ex)
            raise GrillUnavailable(str(ex)) from ex
        if token is not None:
            try:
                await self._authenticate_ws(sock, token)
            except BaseException as ex:
                if not sock.closed:
                    await sock.close()
                if isinstance(ex, (ClientError, OSError, TimeoutError)):
                    _LOGGER.debug("WebSocket authentication failed: %s", ex)
                    raise GrillUnavailable(str(ex)) from ex
                raise
        return sock

    async def _awake_wait(self, interval: float) -> None:
        """Waits `interval` seconds or until `_stopping` is set."""
        with suppress(TimeoutError):
            async with asyncio.timeout(interval):
                await self._stopping.wait()

    async def _awake_loop(self) -> None:
        """Periodically sends `RPC.Ping` while connected to keep the session active."""
        assert self._awake_interval is not None
        while self._loop.is_running() and self._keep_running:
            await self._awake_wait(self._awake_interval)
            if not self._keep_running:
                break
            if not self.is_connected():
                continue
            try:
                await self.send_command(
                    "RPC.Ping", {}, timeout=min(self._awake_interval, 10.0)
                )
            except Exception as ex:  # noqa: BLE001
                _LOGGER.debug("Keepalive ping failed: %s", ex)

    async def _cleanup_connect_task(self) -> None:
        """Cancels an in-flight `_connect_task` and closes any unclaimed socket."""
        task = self._connect_task
        if task is None:
            return
        if not task.done():
            task.cancel()
            with suppress(BaseException):
                await task
        if task.done() and not task.cancelled() and task.exception() is None:
            sock = task.result()
            if (
                isinstance(sock, ClientWebSocketResponse)
                and sock is not self._sock
                and not sock.closed
            ):
                await sock.close()

    async def _subscribe(self) -> None:
        """Subscribes to WebSocket updates."""
        attempt = 1
        backoff = 1.0
        try:
            while self._loop.is_running() and self._keep_running:
                if self._sock is None:
                    try:
                        _LOGGER.debug("Reconnecting (attempt %d)", attempt)
                        self._connect_task = self._loop.create_task(self._ws_connect())
                        self._sock = await self._connect_task
                    except asyncio.CancelledError:
                        await self._cleanup_connect_task()
                        if not self._handshake_cancelled:
                            # This code did not start this cancel. It is a
                            # timeout of the caller, or a shutdown. If the code
                            # ignored it, the caller would get a normal return,
                            # but its timeout would not work.
                            raise
                        break
                    except Unauthorized as ex:
                        if not callable(self._auth_token):
                            _LOGGER.warning(
                                "Stopping reconnect loop after WebSocket auth failure: %s",
                                ex,
                            )
                            break
                        _LOGGER.warning(
                            "WebSocket auth failed on reconnect (attempt %d): %s; "
                            "retrying in %.2fs",
                            attempt,
                            ex,
                            backoff,
                        )
                        await self._backoff_wait(backoff)
                        attempt += 1
                        backoff = min(_MAX_BACKOFF_TIME, backoff * 2)
                        continue
                    except GrillUnavailable as ex:
                        _LOGGER.debug("Failed to connect (attempt %d): %s", attempt, ex)
                        _LOGGER.debug("Will try again in %.2fs", backoff)
                        await self._backoff_wait(backoff)
                        attempt += 1
                        backoff = min(_MAX_BACKOFF_TIME, backoff * 2)
                        continue
                    finally:
                        self._connect_task = None
                        # Clear the flag here, not in the handler. If a cancel
                        # did not occur (because the handshake completed first),
                        # the next cancel must not look like this code started it.
                        self._handshake_cancelled = False
                    if not self._keep_running:
                        # The handshake completed before the stop code could
                        # cancel it. Without this code, the new socket would be
                        # used as if no stop was requested.
                        if self._sock is not None and not self._sock.closed:
                            await self._sock.close()
                        self._sock = None
                        break

                attempt = 1
                backoff = 1.0

                async with self._sock:
                    _LOGGER.debug("Waiting for payloads")
                    self._subscribed.set()
                    async for msg in self._sock:
                        # One bad payload or subscriber must not stop the
                        # stream. An exception from this loop would stop the
                        # task. Then the automatic reconnects of this class
                        # would stop, and commands that wait for replies would
                        # wait for their full timeout.
                        if msg.type is not WSMsgType.TEXT:
                            _LOGGER.debug("Ignoring %s frame", msg.type.name)
                            continue
                        try:
                            payload = msg.json()
                        except ValueError:
                            _LOGGER.warning("Ignoring malformed payload: %s", msg.data)
                            continue
                        _LOGGER.debug("WSS payload: %s", payload)
                        try:
                            await self._handle_message(payload)
                        except Exception:
                            _LOGGER.exception("Error handling payload: %s", payload)
                    _LOGGER.debug("WebSocket closed")

                self._sock = None
                await self._fail_pending_commands()
        finally:
            self._sock = None
            self._keep_running = False
            self._subscribed.clear()
            if self._awake_task is not None and not self._awake_task.done():
                self._awake_task.cancel()
        _LOGGER.debug(
            "Exiting subscribe loop. is_running=%s, keep_running=%s",
            self._loop.is_running(),
            self._keep_running,
        )

    async def _backoff_wait(self, backoff: float) -> None:
        """Waits for the time before a reconnect.

        `disconnect()` can stop the wait. It sets `_stopping`, so that it does
        not have to wait for the rest of the time. The time can be up to
        `_MAX_BACKOFF_TIME` seconds.
        """
        with suppress(TimeoutError):
            async with asyncio.timeout(backoff):
                await self._stopping.wait()

    async def _dispatch_callbacks(self) -> None:
        """Gives the state and vdata payloads from the read loop queue to the callbacks.

        This runs in a separate task, so that the read loop never waits for
        user code. If it did, a callback that sends an RPC would wait for a
        reply that only the read loop can give, but the read loop waits for
        the callback. The command would wait for its full timeout while the
        reply stays in the socket, and all state updates would wait after it.
        One task gives the payloads in the order that they arrived. The stop
        code cancels this task. If one callback fails, the code logs the
        error, and the other callbacks must still run.
        """
        while True:
            kind, payload = await self._callback_queue.get()
            try:
                if kind == "status":
                    if self._state_callback:
                        await self._state_callback(*payload)
                elif self._vdata_callback:
                    await self._vdata_callback(payload)
            except Exception:
                _LOGGER.exception("Error in %s callback for: %s", kind, payload)
            finally:
                # This lets `join()` wait until the callback is complete, not only
                # until the item is removed from the queue.
                self._callback_queue.task_done()

    async def _handle_message(self, payload: dict[str, Any]) -> None:
        if "app_id" in payload and payload["app_id"] != self._app_id:
            _LOGGER.debug(
                "Ignoring payload. Received app_id %s != %s",
                payload["app_id"],
                self._app_id,
            )
            return

        if "status" in payload:
            # Virtual data comes in the status update. It does not have its
            # own message. The firmware makes one object, and adds the virtual
            # data only when there is data to send::
            #
            #     let data = {id: -1, src: deviceId, status: wsStatus};
            #     if (sendVData === true && vData !== null) { data.data = vData; }
            #
            # Thus, the code must get it here, before it returns.
            if (vdata := payload.get("data")) is not None and self._vdata_callback:
                self._callback_queue.put_nowait(("vdata", vdata))
            if not self._state_callback:
                return
            frames = payload["status"]
            if (
                len(frames) == 1
                and isinstance(frames[0], str)
                and (frames[0][:4] == "FE0C")
            ):
                # The firmware adds a message to this array only if the
                # message is not empty. `sendMCUCommand` clears the two
                # messages at each command, and the firmware sets them again
                # one packet at a time. Thus, an update can contain only the
                # temperatures message, just after a user sends a command.
                # If the code used the position in the array, it would give
                # that message as the *status* payload. But the status code
                # of all boards needs the FE0B prefix, and returns nothing
                # for other data. Thus, the code uses the prefix of each
                # message to sort it, as `ble` does.
                self._callback_queue.put_nowait(("status", (None, frames[0])))
                return
            self._callback_queue.put_nowait(("status", tuple(frames)))
            return

        if "id" in payload:
            await self._on_command_response(payload)
            return

    def is_connected(self) -> bool:
        """Returns True if the device is connected."""
        return self._sock is not None and not self._sock.closed

    async def _send_prepared_command(self, cmd: dict) -> None:
        cmd["app_id"] = self._app_id
        _LOGGER.debug("Sending command: %s", cmd)
        async with self._sock_lock:
            # Read the socket again while the code holds the lock. The
            # subscribe loop clears `_sock` when the stream ends. Thus, a
            # check before the lock can be old when the send occurs.
            sock = self._sock
            if sock is None or sock.closed:
                raise NotConnectedError
            await sock.send_json(cmd)
