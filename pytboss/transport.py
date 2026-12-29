"""Shared request and response code for all transports.

Each transport (for example, `pytboss.ble.BleConnection` and
`pytboss.wss.WebSocketConnection`) is a subclass of `Transport`, and has the
code for its type of connection. This module uses futures to match each
command that the code sends to its response.
"""

import asyncio
from abc import ABC, abstractmethod
from asyncio import AbstractEventLoop, Future, Lock, get_running_loop
from collections.abc import Awaitable, Callable
from types import TracebackType
from typing import Any, Protocol, Self

from mypy_extensions import DefaultNamedArg

from .exceptions import NotConnectedError, RPCError, Unauthorized

DEFAULT_TIMEOUT = 30.0
"""The number of seconds to wait for a reply before the code stops."""


class RawStateCallback(Protocol):
    """A callback that a `Transport` calls with raw state payloads that are not parsed."""

    async def __call__(
        self, status_payload: str | None, temperatures_payload: str | None = None
    ) -> None: ...


RawVDataCallback = Callable[[str | dict], Awaitable[None]]
"""A callback that a `Transport` calls with a raw VData payload that is not parsed."""

RPCResult = dict[Any, Any] | list[Any] | None
"""The `result` of an RPC reply: an object, a list, or nothing.

Lists are real: `RPC.List` returns one. See `Transport.send_command` for
the reason that all three types are necessary.
"""

SendCommandFn = Callable[
    [str, dict[Any, Any], DefaultNamedArg(float | None, "timeout")],
    Awaitable[RPCResult],
]
"""The signature of `Transport.send_command` and `send_command_without_answer`."""


def as_dict(result: RPCResult) -> dict[Any, Any]:
    """Returns the RPC reply if it is a dict. If not, returns an empty dict.

    Use this function, not `result or {}`. `result or {}` returns a list with
    no change, but the type checker thinks that it is a dict. Because of this,
    nobody saw that `RPC.List` returns a list when this type was first made
    more specific.
    """
    return result if isinstance(result, dict) else {}


UNAUTHORIZED_CODE = 401
"""The error code that the firmware sends when the password is incorrect or missing."""

METHOD_NOT_FOUND_CODE = 404
"""The error code that mg_rpc sends for a method that the device does not have.

We checked this on a real grill. For an unknown method, the reply is
``{"code": 404, "message": "No handler for <name>"}``. A method that exists
but *fails* sends a different code. Thus, you can tell "the method does not
exist" from "the method failed"."""


def _rpc_error(error: dict) -> RPCError:
    """Makes the exception for an error payload from the device."""
    message = error.get("message", "Unknown error")
    code = error.get("code")
    if code == UNAUTHORIZED_CODE:
        return Unauthorized(message, code)
    return RPCError(message, code)


class Transport(ABC):
    """Abstract base class with the RPC request and response protocol that all
    connection types use."""

    def __init__(self, loop: AbstractEventLoop | None = None) -> None:
        self._lock = Lock()
        self._last_command_id = 0
        self._rpc_futures: dict[int, Future[Any]] = {}
        self._state_callback: RawStateCallback | None = None
        self._vdata_callback: RawVDataCallback | None = None
        self._loop = loop or get_running_loop()

    async def __aenter__(self) -> Self:
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.disconnect()

    def set_state_callback(self, state_callback: RawStateCallback) -> None:
        self._state_callback = state_callback

    def set_vdata_callback(self, vdata_callback: RawVDataCallback) -> None:
        self._vdata_callback = vdata_callback

    @abstractmethod
    async def connect(self) -> None:
        """Starts the connection to the device."""

    @abstractmethod
    async def disconnect(self) -> None:
        """Stops the connection to the device."""

    @abstractmethod
    def is_connected(self) -> bool:
        """Returns True if the connection to the device is open."""

    @abstractmethod
    async def _send_prepared_command(self, cmd: dict) -> None: ...

    async def send_command(
        self, method: str, params: dict, *, timeout: float | None = DEFAULT_TIMEOUT
    ) -> RPCResult:
        """Sends a command to the device.

        Returns the `result` of the reply. This can be any JSON value:

        * `None` for handlers that return nothing. All vendor firmware
          versions return `null` for the RPCs that set values
          (`PB.SendMCUCommand`, `PB.SetVirtualData`, and others).
        * An object for the `PB.*` RPCs that the grill app registers to read
          values.
        * A **list** for some core Mongoose RPCs. `RPC.List` returns a list of
          method names (we saw this on a PB1600PS1). The documentation says
          that `FS.List` also returns a list.

        Because of the last case, the type is not only `dict | None`. The
        `PB.*` handlers are in `fake_firmware/init.js`, and we examined them
        when this type was first made more specific. The core Mongoose
        services are not in that file, so we did not examine them. Use
        `as_dict()`, not `or {}`. The type checker understands `as_dict()`.
        `or {}` returns a list with no change and no error.

        :param method: The method to call.
        :param params: Parameters to send with the command.
        :param timeout: Timeout for the call. Use `None` to wait forever.
        :raise pytboss.exceptions.RPCError: If the device returns an error response.
        :raise pytboss.exceptions.Unauthorized: If the device refuses the
            password. This is an `RPCError`, so code that catches `RPCError`
            also catches it.
        :raise TimeoutError: If `timeout` expires before the response arrives.
        """
        cmd = await self._prepare_command(method, params)
        future = self._loop.create_future()
        async with self._lock:
            self._rpc_futures[cmd["id"]] = future
        try:
            async with asyncio.timeout(timeout):
                await self._send_prepared_command(cmd)
                return await future
        finally:
            # If the reply does not arrive, the future would stay in the
            # dict forever. Remove it.
            async with self._lock:
                self._rpc_futures.pop(cmd["id"], None)
            if future.done() and not future.cancelled():
                future.exception()

    async def _fail_pending_commands(self, ex: Exception | None = None) -> None:
        """Fails the commands that wait for a reply that cannot arrive now.

        A subclass calls this when it finds that the connection closed. This
        is usually in its receive loop, not in `disconnect()`, because a
        connection that closes is usually not a disconnect that the code
        started. Without this call, a caller waits for the full `timeout` for
        a reply that the device cannot send.

        :param ex: The exception for the failed commands. The default is
            `NotConnectedError`.
        """
        async with self._lock:
            futures = list(self._rpc_futures.values())
            self._rpc_futures.clear()
        for future in futures:
            if not future.done():
                future.set_exception(ex or NotConnectedError())

    async def send_command_without_answer(
        self, method: str, params: dict, *, timeout: float | None = None
    ) -> None:
        """Sends a command to the device, and does not wait for the response.

        :param method: The method to call.
        :param params: Parameters to send with the command.
        :param timeout: Timeout for the call.
        :raise TimeoutError: If `timeout` expires before the command is sent.
        """
        async with asyncio.timeout(timeout):
            await self._send_prepared_command(
                await self._prepare_command(method, params)
            )

    async def _next_command_id(self) -> int:
        async with self._lock:
            self._last_command_id = self._last_command_id + 1 & 2047
            return self._last_command_id

    async def _prepare_command(self, method: str, params: dict) -> dict:
        return {"id": await self._next_command_id(), "method": method, "params": params}

    async def _on_command_response(self, payload: dict) -> bool:
        async with self._lock:
            future = self._rpc_futures.pop(payload["id"], None)
        if not future:
            return False
        if not future.cancelled():
            if "error" in payload:
                future.set_exception(_rpc_error(payload["error"]))
            else:
                # Mongoose OS does not send `result` when a handler returns
                # nothing. Thus, a reply without `result` is a successful empty
                # reply, not an error.
                future.set_result(payload.get("result"))
        return True
