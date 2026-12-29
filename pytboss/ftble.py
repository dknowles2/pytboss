"""Bluetooth LE connection support for FlameTec (`FTBLEProtocol`) grills.

FlameTec-based Pit Boss grills expose four custom GATT services (`000000aa`
through `000000dd`) instead of the Mongoose OS RPC/debug GATT services used by
`BleConnection`. This transport translates standard `pytboss` JSON-RPC commands
into FlameTec GATT reads/writes and polls the status and temperature
characteristics on a fixed interval, mirroring `FTBLEProtocol` in the Pit Boss
app.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable

import bleak_retry_connector
from bleak import BleakClient, BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache

from .exceptions import NotConnectedError
from .transport import METHOD_NOT_FOUND_CODE, Transport

_LOGGER = logging.getLogger("pytboss")

SERVICE_WIFI_SETUP = "000000aa-0000-1000-8000-00805f9b34fb"
CHAR_WIFI_SETUP = "0000aa01-0000-1000-8000-00805f9b34fb"

SERVICE_WIFI_IP = "000000bb-0000-1000-8000-00805f9b34fb"
CHAR_WIFI_IP = "0000bb01-0000-1000-8000-00805f9b34fb"

SERVICE_MCU_DATA = "000000cc-0000-1000-8000-00805f9b34fb"
CHAR_MCU_DATA = "0000cc01-0000-1000-8000-00805f9b34fb"

SERVICE_MCU_TEMP = "000000dd-0000-1000-8000-00805f9b34fb"
CHAR_MCU_TEMP = "0000dd01-0000-1000-8000-00805f9b34fb"

_REQUIRED_SERVICE_CHARS = (
    (SERVICE_WIFI_SETUP, CHAR_WIFI_SETUP),
    (SERVICE_WIFI_IP, CHAR_WIFI_IP),
    (SERVICE_MCU_DATA, CHAR_MCU_DATA),
    (SERVICE_MCU_TEMP, CHAR_MCU_TEMP),
)

DEFAULT_POLL_INTERVAL = 2.0
"""Seconds between FlameTec status/temperature characteristic polls."""

DEFAULT_WRITE_CHUNK_SIZE = 500
"""Maximum bytes per FlameTec GATT characteristic write."""

MAX_WRITE_CHUNK_SIZE = 512
"""Upper bound on BLE GATT attribute write chunk size."""

_MIN_ATT_PAYLOAD_SIZE = 20
"""Minimum BLE ATT write payload size (ATT MTU 23 minus 3-byte header)."""

_MAX_WIFI_SCAN_READS = 256
"""Upper bound on consecutive characteristic reads during a WiFi scan."""

_MAX_SSID_BYTES = 99
"""Maximum SSID byte length representable in the 2-digit FlameTec prefix."""

_UNSUPPORTED_MESSAGE = "Unsupported command for this firmware"

DisconnectCallback = Callable[[BleakClient], None]
"""A callback function called when the BLE connection is disconnected."""


def _decode_cstr(raw: bytes | bytearray) -> str:
    """Decodes UTF-8 bytes up to the first NUL byte."""
    data = bytes(raw)
    nul = data.find(0)
    if nul >= 0:
        data = data[:nul]
    return data.decode("utf-8", errors="replace")


def _convert_mcu_command(hex_command: str) -> bytes | None:
    """Translates a standard `FE...` hex MCU command to FlameTec ASCII bytes.

    Returns `None` when the command is not supported by FlameTec firmware.
    """
    if (
        not isinstance(hex_command, str)
        or not hex_command
        or any(c.isspace() for c in hex_command)
    ):
        return None
    try:
        raw = bytes.fromhex(hex_command)
    except ValueError:
        return None
    if len(raw) < 3 or raw[0] != 0xFE:
        return None

    cmd_type = raw[1]
    arg = raw[2]
    if cmd_type == 0x09:
        return b"91" if arg == 1 else b"92"
    if cmd_type == 0x01:
        return b"12" if arg == 2 else None
    if cmd_type == 0x02:
        return b"21" if arg == 1 else b"22"
    if cmd_type == 0x05:
        if len(raw) < 6:
            return None
        return f"{raw[1]}{raw[2]}:{raw[3]}{raw[4]}{raw[5]}".encode()
    return None


def _has_flametec_characteristics(client: BleakClient) -> bool:
    """Returns True if `client.services` exposes all four FlameTec services/chars."""
    services = getattr(client, "services", None)
    if services is None:
        return False
    for service_uuid, char_uuid in _REQUIRED_SERVICE_CHARS:
        service = services.get_service(service_uuid)
        if service is None or service.get_characteristic(char_uuid) is None:
            return False
    return True


def _effective_chunk_size(client: BleakClient, configured: int) -> int:
    """Caps write chunk size to the client's negotiated ATT MTU payload when smaller."""
    raw_mtu = getattr(client, "mtu_size", None)
    if isinstance(raw_mtu, int) and not isinstance(raw_mtu, bool):
        att_payload = raw_mtu - 3
        if att_payload >= _MIN_ATT_PAYLOAD_SIZE:
            return min(configured, att_payload)
    return configured


class FlameTecBleConnection(Transport):
    """Bluetooth LE transport for FlameTec (`FTBLEProtocol`) Pit Boss grills."""

    _ble_device: BLEDevice | None = None
    _ble_client: BleakClient | None = None

    def __init__(
        self,
        ble_device: BLEDevice,
        disconnect_callback: DisconnectCallback | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
        *,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        write_chunk_size: int = DEFAULT_WRITE_CHUNK_SIZE,
    ) -> None:
        """Initializes a FlameTecBleConnection.

        :param ble_device: The BLE device for the transport.
        :param disconnect_callback: Called when the BLE connection closes.
        :param loop: The asyncio loop to use. Defaults to the running loop.
        :param poll_interval: Seconds between status/temp polls (default `2.0`).
        :param write_chunk_size: Max bytes per GATT write (`1..512`, default `500`).
        :raise TypeError: If `poll_interval` or `write_chunk_size` has an invalid type.
        :raise ValueError: If `poll_interval` or `write_chunk_size` is out of range.
        """
        if isinstance(poll_interval, bool) or not isinstance(
            poll_interval, (int, float)
        ):
            raise TypeError(
                f"poll_interval must be a finite positive number, not "
                f"{type(poll_interval).__name__}"
            )
        try:
            interval = float(poll_interval)
        except OverflowError as ex:
            raise ValueError(
                f"poll_interval must be a finite positive number, got {poll_interval!r}"
            ) from ex
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError(
                f"poll_interval must be a finite positive number, got {poll_interval!r}"
            )

        if isinstance(write_chunk_size, bool) or not isinstance(write_chunk_size, int):
            raise TypeError(
                f"write_chunk_size must be an int, not {type(write_chunk_size).__name__}"
            )
        if not 1 <= write_chunk_size <= MAX_WRITE_CHUNK_SIZE:
            raise ValueError(
                f"write_chunk_size must be in 1..{MAX_WRITE_CHUNK_SIZE}, "
                f"got {write_chunk_size}"
            )

        super().__init__(loop=loop)
        self._ble_device = ble_device
        self._disconnect_callback = disconnect_callback
        self._poll_interval = interval
        self._write_chunk_size = write_chunk_size
        self._is_connected = False
        self._reconnecting = False
        self._lifecycle_lock = asyncio.Lock()
        self._gatt_lock = asyncio.Lock()
        self._wifi_setup_lock = asyncio.Lock()
        self._poll_task: asyncio.Task[None] | None = None
        self._disconnect_event: asyncio.Event | None = None
        self._last_status = ""
        self._last_temps = ""

    async def connect(self) -> None:
        """Connects to the FlameTec BLE device and starts status/temp polling."""
        async with self._lifecycle_lock:
            await self._connect_locked()

    async def _connect_locked(self) -> None:
        if self._is_connected:
            _LOGGER.debug("Already connected. Ignoring call to connect().")
            return
        if self._ble_device is None:
            return
        old_poll_task, self._poll_task = self._poll_task, None
        current = asyncio.current_task()
        if old_poll_task is not None and old_poll_task is not current:
            prev_cancelling = current.cancelling() if current is not None else 0
            if not old_poll_task.done():
                old_poll_task.cancel()
            try:
                await old_poll_task
            except asyncio.CancelledError:
                if current is not None and current.cancelling() > prev_cancelling:
                    raise
            except Exception as ex:  # noqa: BLE001
                _LOGGER.debug("Prior FlameTec poll task ended with error: %s", ex)
        client = await bleak_retry_connector.establish_connection(
            client_class=BleakClientWithServiceCache,
            device=self._ble_device,
            name=self._ble_device.name or "<unknown>",
            disconnected_callback=self._on_disconnected,
        )
        if getattr(client, "is_connected", True) is False:
            raise BleakError("Device disconnected during connection setup")
        if not _has_flametec_characteristics(client):
            try:
                await client.disconnect()
            except Exception as ex:  # noqa: BLE001
                _LOGGER.debug("Failed to release non-FlameTec client: %s", ex)
            raise BleakError("Required FlameTec BLE characteristics not found")

        self._ble_client = client
        self._disconnect_event = asyncio.Event()
        self._last_status = ""
        self._last_temps = ""
        self._is_connected = True
        self._poll_task = self._loop.create_task(self._poll_loop(client))

    def _on_disconnected(self, client: BleakClient) -> None:
        """Called by bleak when the Bluetooth client disconnects."""
        _LOGGER.debug("FlameTec Bluetooth disconnected.")
        if self._ble_client is not client:
            return
        self._is_connected = False
        self._ble_client = None
        self._last_status = ""
        self._last_temps = ""
        if self._disconnect_event is not None:
            self._disconnect_event.set()
        if self._poll_task is not None and not self._poll_task.done():
            self._poll_task.cancel()
        if not self._loop.is_closed():
            coro = self._fail_pending_commands()
            try:
                self._loop.create_task(coro)
            except RuntimeError:  # pragma: no cover - loop shutting down
                coro.close()
                _LOGGER.debug("Loop is closing; not failing pending commands.")
        if not self._reconnecting and self._disconnect_callback is not None:
            self._disconnect_callback(client)

    async def disconnect(self) -> None:
        """Disconnects from the device and stops background polling."""
        async with self._lifecycle_lock:
            await self._disconnect_locked()

    async def _disconnect_locked(self) -> None:
        _LOGGER.debug("Disconnecting from FlameTec device.")
        poll_task, self._poll_task = self._poll_task, None
        client = self._ble_client
        disconnect_event, self._disconnect_event = self._disconnect_event, None
        self._is_connected = False
        self._last_status = ""
        self._last_temps = ""
        if disconnect_event is not None:
            disconnect_event.set()
        current = asyncio.current_task()
        prev_cancelling = current.cancelling() if current is not None else 0
        cancelled_exc: asyncio.CancelledError | None = None
        if poll_task is not None and poll_task is not current and not poll_task.done():
            poll_task.cancel()

        try:
            if client is not None:
                try:
                    await client.disconnect()
                except asyncio.CancelledError as ex:
                    cancelled_exc = ex
                except Exception as ex:  # noqa: BLE001
                    _LOGGER.debug("Failed to disconnect FlameTec client: %s", ex)
        finally:
            if self._ble_client is client:
                self._ble_client = None
            if poll_task is not None and poll_task is not current:
                try:
                    await poll_task
                except asyncio.CancelledError as ex:
                    if current is not None and current.cancelling() > prev_cancelling:
                        cancelled_exc = ex
                except Exception as ex:  # noqa: BLE001
                    _LOGGER.debug("FlameTec poll task ended with error: %s", ex)
            await self._fail_pending_commands()

        if cancelled_exc is not None:
            raise cancelled_exc

    async def reset_device(self, ble_device: BLEDevice) -> None:
        """Changes the BLE device for the transport.

        Keeps the existing connection when already connected to the same
        Bluetooth address, mirroring `BleConnection.reset_device()`.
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
            _LOGGER.debug("Resetting FlameTec device to: %s", ble_device)
            try:
                await self._disconnect_locked()
                self._ble_device = ble_device
                await self._connect_locked()
            finally:
                self._reconnecting = False

    def is_connected(self) -> bool:
        """Returns True if the device is connected."""
        return self._is_connected

    async def _poll_loop(self, client: BleakClient) -> None:
        """Polls MCU status and temperature characteristics while connected."""
        try:
            while self._is_connected and self._ble_client is client:
                await self._poll_once(client)
                if not self._is_connected or self._ble_client is not client:
                    return
                await asyncio.sleep(self._poll_interval)
        except asyncio.CancelledError:
            return

    async def _poll_once(self, client: BleakClient) -> None:
        """Performs a single poll of `CHAR_MCU_DATA` and `CHAR_MCU_TEMP`."""
        status_hex: str | None = None
        temps_hex: str | None = None

        try:
            async with self._gatt_lock:
                if self._ble_client is not client or not self._is_connected:
                    return
                raw_status = await client.read_gatt_char(CHAR_MCU_DATA)
            if self._ble_client is not client or not self._is_connected:
                return
            if raw_status:
                candidate = bytes(raw_status).hex().upper()
                if candidate != self._last_status:
                    self._last_status = candidate
                    status_hex = candidate
        except asyncio.CancelledError:
            raise
        except Exception as ex:  # noqa: BLE001
            _LOGGER.debug("Error reading FlameTec MCU status: %s", ex)

        if status_hex is not None and self._state_callback is not None:
            try:
                await self._state_callback(status_hex, None)
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception("Error in FlameTec state callback")

        try:
            async with self._gatt_lock:
                if self._ble_client is not client or not self._is_connected:
                    return
                raw_temps = await client.read_gatt_char(CHAR_MCU_TEMP)
            if self._ble_client is not client or not self._is_connected:
                return
            if raw_temps:
                candidate = bytes(raw_temps).hex().upper()
                if candidate != self._last_temps:
                    self._last_temps = candidate
                    temps_hex = candidate
        except asyncio.CancelledError:
            raise
        except Exception as ex:  # noqa: BLE001
            _LOGGER.debug("Error reading FlameTec MCU temps: %s", ex)

        if temps_hex is not None and self._state_callback is not None:
            try:
                await self._state_callback(None, temps_hex)
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception("Error in FlameTec state callback")

    async def _write_char(
        self, client: BleakClient, char_uuid: str, payload: bytes
    ) -> None:
        """Writes `payload` to `char_uuid` on `client` in chunks under `_gatt_lock`."""
        async with self._gatt_lock:
            if not self._is_connected or self._ble_client is not client:
                raise NotConnectedError("Not connected")
            chunk_size = _effective_chunk_size(client, self._write_chunk_size)
            for i in range(0, len(payload), chunk_size):
                if not self._is_connected or self._ble_client is not client:
                    raise NotConnectedError("Not connected")
                chunk = bytearray(payload[i : i + chunk_size])
                await client.write_gatt_char(char_uuid, chunk)

    async def _read_char(self, client: BleakClient, char_uuid: str) -> bytes:
        """Reads `char_uuid` on `client` under `_gatt_lock`."""
        async with self._gatt_lock:
            if not self._is_connected or self._ble_client is not client:
                raise NotConnectedError("Not connected")
            raw = await client.read_gatt_char(char_uuid)
            if not self._is_connected or self._ble_client is not client:
                raise NotConnectedError("Not connected")
            return bytes(raw)

    async def _get_ip_info(self, client: BleakClient) -> dict:
        """Reads `CHAR_WIFI_IP` and returns a `Sys.GetInfo`-shaped WiFi dict."""
        result: dict[str, dict[str, str]] = {
            "wifi": {"status": "disconnected", "sta_ip": ""}
        }
        raw = await self._read_char(client, CHAR_WIFI_IP)
        if raw:
            ip = _decode_cstr(raw)
            if ip and ip.find(".") > 0:
                result["wifi"]["status"] = "got ip"
                result["wifi"]["sta_ip"] = ip
        return result

    async def _do_wifi_scan(self, client: BleakClient) -> list[dict]:
        """Reads WiFi scan chunks from `CHAR_WIFI_SETUP` until complete."""
        buf = ""
        last_piece = ""
        networks: dict[str, int] = {}
        duplicate_count = 0

        async with self._wifi_setup_lock:
            for _ in range(_MAX_WIFI_SCAN_READS):
                raw = await self._read_char(client, CHAR_WIFI_SETUP)
                if not raw:
                    break
                piece = _decode_cstr(raw)
                # Skip unchanged chunks (including NUL-padded buffers while the
                # peripheral is still scanning), bounded by `_MAX_WIFI_SCAN_READS`.
                if piece == last_piece:
                    continue
                buf += piece
                last_piece = piece

                done = False
                while True:
                    first = buf.find(";")
                    if first < 0:
                        break
                    second = buf.find(";", first + 1)
                    if second < 0:
                        break
                    entry = buf[first + 1 : second]
                    buf = buf[second:]

                    dash = entry.rfind("-")
                    if dash < 0:
                        continue
                    name = entry[:dash]
                    try:
                        rssi = int(entry[dash:], 10)
                    except ValueError:
                        continue
                    if name not in networks:
                        networks[name] = rssi
                    else:
                        networks[name] = max(networks[name], rssi)
                        duplicate_count += 1
                        if duplicate_count > 1:
                            done = True
                            break
                if done:
                    break

        return [
            {"ssid": name, "bssid": name, "auth": 0, "rssi": rssi, "channel": 0}
            for name, rssi in networks.items()
        ]

    async def _respond_ok(self, cmd_id: int, result: object = None) -> None:
        await self._on_command_response({"id": cmd_id, "result": result})

    async def _respond_unsupported(self, cmd_id: int) -> None:
        await self._on_command_response(
            {
                "id": cmd_id,
                "error": {
                    "code": METHOD_NOT_FOUND_CODE,
                    "message": _UNSUPPORTED_MESSAGE,
                },
            }
        )

    async def _send_prepared_command(self, cmd: dict) -> None:
        client = self._ble_client
        disconnect_event = self._disconnect_event
        if not self._is_connected or client is None or disconnect_event is None:
            raise NotConnectedError("Not connected")

        cmd_id: int = cmd["id"]
        method: str = cmd.get("method", "")
        params: dict = cmd.get("params") or {}

        if method == "PB.GetState":
            await self._respond_ok(
                cmd_id, {"sc_11": self._last_status, "sc_12": self._last_temps}
            )
            return

        if method == "PB.GetFirmwareVersion":
            await self._respond_ok(cmd_id, {"firmwareVersion": "15.0.0"})
            return

        if method == "PBL.GetLoaderVersion":
            await self._respond_ok(cmd_id, {"loaderVersion": "1000.0.0"})
            return

        if method == "Sys.GetInfo":
            await self._respond_ok(cmd_id, await self._get_ip_info(client))
            return

        if method == "Wifi.Scan":
            await self._respond_ok(cmd_id, await self._do_wifi_scan(client))
            return

        if method == "Sys.Reboot":
            async with self._wifi_setup_lock:
                await self._write_char(client, CHAR_WIFI_SETUP, b"\x04")
            await self._respond_ok(cmd_id, None)
            return

        if method == "OTA.Start":
            async with self._wifi_setup_lock:
                await self._write_char(client, CHAR_WIFI_SETUP, b"\x02")
            await self._respond_ok(cmd_id, None)
            return

        if method == "Config.Save":
            if params.get("reboot") is True:
                try:
                    await asyncio.wait_for(disconnect_event.wait(), timeout=1.0)
                except TimeoutError:
                    pass
                else:
                    raise NotConnectedError("Not connected")
                async with self._wifi_setup_lock:
                    await self._write_char(client, CHAR_WIFI_SETUP, b"\x04")
                await self._respond_ok(cmd_id, None)
            else:
                await self._respond_unsupported(cmd_id)
            return

        if method == "Config.Set":
            try:
                sta = params["config"]["wifi"]["sta"]
                ssid = sta["ssid"]
                password = sta["pass"]
                if not isinstance(ssid, str) or not isinstance(password, str):
                    raise TypeError
            except (KeyError, TypeError):
                await self._respond_unsupported(cmd_id)
                return
            ssid_bytes = ssid.encode("utf-8")
            if not ssid_bytes or len(ssid_bytes) > _MAX_SSID_BYTES:
                await self._respond_unsupported(cmd_id)
                return
            payload = (
                f"{len(ssid_bytes):02d}".encode("ascii")
                + ssid_bytes
                + password.encode("utf-8")
            )
            async with self._wifi_setup_lock:
                await self._write_char(client, CHAR_WIFI_SETUP, payload)
            await self._respond_ok(cmd_id, None)
            return

        if method == "PB.SendMCUCommand":
            payload_opt = _convert_mcu_command(params.get("command", ""))
            if payload_opt is None:
                await self._respond_unsupported(cmd_id)
                return
            await self._write_char(client, CHAR_MCU_DATA, payload_opt)
            await self._respond_ok(cmd_id, None)
            return

        await self._respond_unsupported(cmd_id)
