"""Bluetooth LE connection support for Mongoose OS devices.

Also see:
  https://mongoose-os.com/docs/mongoose-os/api/rpc/rpc-gatts.md
  https://mongoose-os.com/docs/mongoose-os/api/net/bt-service-debug.md
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from uuid import UUID

import bleak_retry_connector
from bleak import BleakClient, BleakGATTCharacteristic, BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache

from .exceptions import NotConnectedError
from .transport import Transport

_LOGGER = logging.getLogger("pytboss")


def _uuid(s: str) -> str:
    return str(UUID(bytes=s.encode()))


# See: https://mongoose-os.com/docs/mongoose-os/api/net/bt-service-debug.md
SERVICE_DEBUG = _uuid("_mOS_DBG_SVC_ID_")
CHAR_DEBUG_LOG = _uuid("0mOS_DBG_log___0")

# See: https://mongoose-os.com/docs/mongoose-os/api/rpc/rpc-gatts.md
SERVICE_RPC = _uuid("_mOS_RPC_SVC_ID_")
CHAR_RPC_DATA = _uuid("_mOS_RPC_data___")
CHAR_RPC_TX_CTL = _uuid("_mOS_RPC_tx_ctl_")
CHAR_RPC_RX_CTL = _uuid("_mOS_RPC_rx_ctl_")

DisconnectCallback = Callable[[BleakClient], None]
"""A callback function called when the BLE connection is disconnected."""

MAX_RPC_RESPONSE_SIZE = 64 * 1024
"""The largest reply, in bytes, that this transport will read.

The length comes from the device. Thus, a bad control notification, or one
that is out of sequence, can ask for up to 4 GiB. No command from this library
gets a reply that is near this limit. The largest replies are from `FS.Get`
(512 bytes of content at most) and `RPC.List` (about 1.4 kB on a grill with 56
methods)."""


class BleConnection(Transport):
    """Bluetooth LE protocol transport for Mongoose OS devices."""

    _ble_device: BLEDevice | None = None
    _ble_client: BleakClient | None = None

    def __init__(
        self,
        ble_device: BLEDevice,
        disconnect_callback: DisconnectCallback | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        """Initializes a BleConnection.

        :param ble_device: The BLE device for the transport.
        :param disconnect_callback: The function to call when the BLE connection closes.
        :param loop: The asyncio loop to use. If `None`, the code uses the default loop.
        """
        super().__init__(loop=loop)
        self._ble_device: BLEDevice = ble_device
        self._disconnect_callback = disconnect_callback
        self._is_connected = False
        self._reconnecting = False
        # Lets only one connect, disconnect or reset_device run at a time. A
        # connection takes some seconds. During that time, a caller that
        # reconnects from discovery can start many more. For example, Home
        # Assistant starts a reset for each advertisement while
        # `is_connected()` is False. Without this lock, their disconnect and
        # connect steps mix on the same object, and one `establish_connection`
        # leaves a connected client that nothing uses. This lock is different
        # from `self._lock`, which lets only one GATT read or write run at a
        # time. If a connect held `self._lock`, the code could not receive data.
        self._lifecycle_lock = asyncio.Lock()

    async def connect(self) -> None:
        """Starts the connection to the device.

        Does nothing if the connection is already open, or if there is no BLE
        device.
        """
        async with self._lifecycle_lock:
            await self._connect_locked()

    async def _connect_locked(self) -> None:
        if self._is_connected:
            # Use debug, not warning. The docstring says that this case does
            # nothing, and it occurs during normal use. Home Assistant connects
            # through `reset_device` during discovery, and then calls
            # `PitBoss.start`. That `connect()` comes here at each Bluetooth
            # setup.
            _LOGGER.debug("Already connected. Ignoring call to connect().")
            return
        if self._ble_device is None:
            return
        self._ble_client = await bleak_retry_connector.establish_connection(
            client_class=BleakClientWithServiceCache,
            device=self._ble_device,
            name=self._ble_device.name or "<unknown>",
            disconnected_callback=self._on_disconnected,
        )
        # Do this only after the notifications are registered. Before that,
        # the code cannot receive data. A command would get no reply, but
        # `is_connected()` would return True.
        try:
            await self._ble_client.start_notify(
                CHAR_RPC_RX_CTL, self._on_rpc_data_received
            )
            await self._ble_client.start_notify(
                CHAR_DEBUG_LOG, self._on_debug_log_received
            )
        except Exception:
            # The connection was made. If the code did not close it, it would
            # use one of the few connection slots on the adapter. Also, the
            # next `connect()` would replace the only reference to it.
            client, self._ble_client = self._ble_client, None
            try:
                await client.disconnect()
            except Exception as ex:  # noqa: BLE001
                _LOGGER.debug("Failed to release the client: %s", ex)
            raise
        self._is_connected = True

    def _on_disconnected(self, client: BleakClient) -> None:
        """Called when the Bluetooth client disconnects."""
        _LOGGER.debug("Bluetooth disconnected.")
        self._is_connected = False
        # Clear the client here, and also in `_disconnect_locked`, for the
        # same reason. `_send_prepared_command` uses only this reference to
        # decide if it can send. If the old client stays, a connection that
        # closes unexpectedly causes `BleakError`. A disconnect that the code
        # starts causes `NotConnectedError`. The code compares identity,
        # because a reconnect can already have put a new client here.
        if self._ble_client is client:
            self._ble_client = None
        # Bleak calls this function synchronously, so the code must schedule
        # the cleanup as a task. Bleak also calls it while the loop stops.
        # Then, the schedule step raises an error in the bleak callback, so
        # the code catches it.
        if not self._loop.is_closed():
            # The code makes the coroutine before it calls `create_task`. If
            # the schedule step fails, the code must close the coroutine.
            # If not, nothing awaits it, and Python shows a warning later.
            coro = self._fail_pending_commands()
            try:
                self._loop.create_task(coro)
            except RuntimeError:  # pragma: no cover - loop shutting down
                coro.close()
                _LOGGER.debug("Loop is closing; not failing pending commands.")
        if not self._reconnecting and self._disconnect_callback is not None:
            self._disconnect_callback(client)

    async def disconnect(self) -> None:
        """Stops the connection to the device."""
        async with self._lifecycle_lock:
            await self._disconnect_locked()

    async def _disconnect_locked(self) -> None:
        _LOGGER.debug("Disconnecting from device.")
        if self._ble_client:
            try:
                await self._ble_client.disconnect()
            except Exception as ex:  # noqa: BLE001
                # Bluetooth is not reliable. Sometimes a disconnect also fails.
                _LOGGER.debug("Failed to disconnect: %s", ex)
            # Clear the client in all cases. If the client stays after a
            # disconnect, a later command raises `BleakError`. All the other
            # transports raise `NotConnectedError`.
            self._ble_client = None
        self._is_connected = False
        # Do not let the bleak disconnect callback do this. If
        # `disconnect()` raised an error above, or if the backend does not
        # call the callback for a disconnect that this code starts, no other
        # code fails the commands that wait for replies. Their callers then
        # wait for the full timeout. It is safe if the callback also does it.
        await self._fail_pending_commands()

    async def reset_device(self, ble_device: BLEDevice):
        """Changes the BLE device for the transport.

        If the connection is already open to the same device (the same
        address), the code only uses the newer `BLEDevice` and keeps the
        connection. Callers that use discovery start a reset for each
        advertisement while they are disconnected. When the later resets
        run, the first reset has already connected. It is not useful to
        close that connection and open it again to the same grill.

        :param ble_device: The BLE device for the transport.
        """
        async with self._lifecycle_lock:
            if (
                self._is_connected
                and self._ble_device is not None
                and self._ble_device.address == ble_device.address
            ):
                _LOGGER.debug("Already connected to %s; keeping it", ble_device)
                self._ble_device = ble_device
                return
            self._reconnecting = True
            _LOGGER.debug("Resetting device to: %s", ble_device)
            try:
                await self._disconnect_locked()
                self._ble_device = ble_device
                await self._connect_locked()
            finally:
                self._reconnecting = False

    def is_connected(self) -> bool:
        """Returns True if the device is connected."""
        return self._is_connected

    async def _send_prepared_command(self, cmd: dict):
        if self._ble_client is None:
            # Raise an error. Do not only return. Before, the code returned
            # with no error. Then the caller waited for a reply to a command
            # that was not sent, until the full timeout expired.
            raise NotConnectedError("Not connected")
        payload = json.dumps(cmd)
        async with self._lock:
            # Read the client again while the code holds the lock.
            # `_on_disconnected` clears `_ble_client`, so the check above can be
            # old when the writes occur. The client can change at each `await`
            # between chunks. Keep the client in a local variable. Then, if the
            # connection closes during the payload, bleak raises its own error.
            # If not, the code raises `AttributeError` on `None`.
            client = self._ble_client
            if client is None:
                raise NotConnectedError("Not connected")
            await client.write_gatt_char(CHAR_RPC_TX_CTL, _encode_len(len(payload)))
            for i in range(0, len(payload), 20):
                chunk = bytearray(payload[i : i + 20].encode("utf-8"))
                await client.write_gatt_char(CHAR_RPC_DATA, chunk)

    async def _on_rpc_data_received(
        self, unused_char: BleakGATTCharacteristic, data: bytearray
    ):
        if self._ble_client is None:
            return
        resp_len = _decode_len(data)
        if resp_len > MAX_RPC_RESPONSE_SIZE:
            # The length comes from the notification. If the notification is
            # bad, this loop would try to read gigabytes that will not arrive.
            # That would take hours of GATT reads, and the code would hold the
            # lock that a send needs. Thus, the code stops and ignores the
            # reply. The caller gets a timeout, as it does when a reply is
            # missing.
            _LOGGER.warning(
                "Ignoring implausible RPC response length: %d bytes", resp_len
            )
            return
        resp = bytearray()
        async with self._lock:
            # Read the client again while the code holds the lock, as in
            # `_send_prepared_command`. A disconnect between chunks clears
            # `_ble_client`. This callback runs in the bleak notification
            # handler. There, an `AttributeError` shows as an unhandled task
            # traceback, and no caller gets it. The `return` is the same as
            # for a short response below. `_on_disconnected` fails the
            # commands that wait for replies.
            client = self._ble_client
            if client is None:
                return
            while len(resp) < resp_len:
                try:
                    chunk = await client.read_gatt_char(CHAR_RPC_DATA)
                except BleakError:
                    # The connection closed during the reply. Ignore the reply,
                    # as for a short response below. `_on_disconnected` fails
                    # the command of the caller.
                    _LOGGER.warning(
                        "Abandoning RPC response after a disconnect: "
                        "got %d of %d bytes",
                        len(resp),
                        resp_len,
                    )
                    return
                if not chunk:
                    # There is no more data, but the length says that there
                    # is more. Without this check, the loop reads empty data
                    # forever. It never waits, so no other task on the loop
                    # can run.
                    _LOGGER.warning(
                        "Abandoning truncated RPC response: got %d of %d bytes",
                        len(resp),
                        resp_len,
                    )
                    return
                resp += chunk

        payload = json.loads(resp.decode("utf-8"))
        await self._on_command_response(payload)

    async def _on_debug_log_received(
        self, unused_char: BleakGATTCharacteristic, data: bytearray
    ):
        _LOGGER.debug("Debug log received: %s", data)
        # Split off only the first word and an optional "[len]" at the end.
        # Do not split at each space. A virtual data payload is JSON. If a
        # string value in it contains a space, the code would lose part of it,
        # or read it as the length. Both can occur through `set_virtual_data`,
        # because the grill sends back the data that was written.
        head, _, rest = data.decode("utf-8").strip().partition(" ")
        payload = rest.strip()
        if not payload:
            # The payload is unknown. Ignore it.
            return
        if payload.endswith("]"):
            body, _, tail = payload.rpartition("[")
            if body and tail[:-1].isdigit():
                payload = body.strip()
                checksum = int(tail[:-1])
                if len(payload) != checksum:
                    # The payload is not valid. Ignore it.
                    _LOGGER.debug(
                        "Ignoring message with bad checksum (%d != %d)",
                        len(payload),
                        checksum,
                    )
                    return
        if head == "<==PB:" and self._state_callback:
            status_payload = temperatures_payload = None
            match payload[:4]:
                case "FE0B":
                    status_payload = payload
                case "FE0C":
                    temperatures_payload = payload
            await self._state_callback(status_payload, temperatures_payload)
        elif head == "<==PBD:" and self._vdata_callback:
            # Send the text that the firmware printed. Do not parse it. The
            # WebSocket transport gets virtual data that is already decoded, as
            # part of a status message. `PitBoss._on_vdata_received` accepts the
            # two types, and parses only a string.
            await self._vdata_callback(payload)


def _encode_len(n: int) -> bytearray:
    ret = bytearray([0, 0, 0, 0])
    for i in range(4):
        ret[3 - i] = 255 & n
        n >>= 8
    return ret


def _decode_len(n: bytearray) -> int:
    return n[0] << 24 | n[1] << 16 | n[2] << 8 | n[3]
