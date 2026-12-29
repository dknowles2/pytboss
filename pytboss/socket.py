"""Local TCP socket transport for PitBoss grills (port 8081).

Newer PitBoss firmware (including ESP-IDF `16.x`, which has no HTTP server)
exposes a local TCP socket on port 8081 (`DansonsSocketConnector` in the Pit
Boss app). Unlike `HttpConnection`, this transport supports real-time pushed
status and virtual data updates over the local network without cloud access.

Wire framing (protocol version 1):

- Bytes 0..3: Magic ``b"<=PB"``
- Byte 4: Version (``1``)
- Byte 5: Packet type (``1`` = JSON RPC, ``2`` = JSON state/data push,
  ``3`` = virtual data push)
- Bytes 6..7: Payload length ``L`` (big-endian ``uint16``)
- Bytes 8..8+L-1: UTF-8 payload
- Bytes 8+L..9+L: CRC-16/AUG-CCITT (poly ``0x1021``, init ``0x1D0F``) over
  bytes ``0..8+L-1`` (big-endian ``uint16``)
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import struct
from asyncio import AbstractEventLoop, Lock, Queue, StreamReader, StreamWriter, Task
from contextlib import suppress
from enum import IntEnum
from typing import Any

from .exceptions import GrillUnavailable, NotConnectedError
from .transport import DEFAULT_TIMEOUT, Transport

_LOGGER = logging.getLogger("pytboss")

DEFAULT_PORT = 8081
"""Default local TCP port used by PitBoss grills."""

FRAME_MAGIC = b"<=PB"
FRAME_VERSION = 1
_HEADER_SIZE = 8
_CRC_SIZE = 2
_MIN_FRAME_SIZE = _HEADER_SIZE + _CRC_SIZE
_MAX_PAYLOAD_SIZE = 0xFFFF
_MAX_CONSECUTIVE_BAD_FRAMES = 64
_CRC16_INIT = 0x1D0F  # 7439, matching `calcCrc16` in the PitBoss app.


class PacketType(IntEnum):
    """Packet types used by the local TCP socket protocol."""

    RPC = 1
    DATA = 2
    VDATA = 3


def _build_crc16_table() -> tuple[int, ...]:
    table: list[int] = []
    for byte in range(256):
        crc = byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
        table.append(crc)
    return tuple(table)


_CRC16_TABLE = _build_crc16_table()


def calc_crc16(data: bytes | bytearray | memoryview, init: int = _CRC16_INIT) -> int:
    """Computes the CRC-16/AUG-CCITT checksum used by `DansonsSocketConnector`."""
    crc = init & 0xFFFF
    for b in data:
        crc = (_CRC16_TABLE[((crc >> 8) ^ b) & 0xFF] ^ (crc << 8)) & 0xFFFF
    return crc


def encode_packet(
    packet_type: PacketType | int, payload: str | bytes | bytearray | memoryview
) -> bytes:
    """Encodes a payload into a version-1 `<=PB` framed packet with CRC-16."""
    if isinstance(packet_type, bool) or not isinstance(packet_type, int):
        raise TypeError(f"packet_type must be an int, not {type(packet_type).__name__}")
    raw_type = int(packet_type)
    if not 0 <= raw_type <= 0xFF:
        raise ValueError(f"packet_type must be in 0..255, got {raw_type}")
    if isinstance(payload, str):
        body = payload.encode("utf-8")
    elif isinstance(payload, (bytes, bytearray, memoryview)):
        body = bytes(payload)
    else:
        raise TypeError(
            f"payload must be str or bytes-like, not {type(payload).__name__}"
        )
    if len(body) > _MAX_PAYLOAD_SIZE:
        raise ValueError(
            f"Payload length {len(body)} exceeds max {_MAX_PAYLOAD_SIZE} bytes"
        )
    header = FRAME_MAGIC + struct.pack(">BBH", FRAME_VERSION, raw_type, len(body))
    frame_without_crc = header + body
    crc = calc_crc16(frame_without_crc)
    return frame_without_crc + struct.pack(">H", crc)


def extract_packets(buf: bytearray) -> list[tuple[int, str]]:
    """Extracts all complete valid packets from `buf`, mutating `buf` in place.

    Leading garbage before `FRAME_MAGIC`, packets with an unknown version, and
    packets that fail CRC-16 verification are discarded while resynchronizing
    to the next `FRAME_MAGIC`. Caps consecutive bad frames per call to prevent
    quadratic resynchronization stalls on pathological input.
    """
    packets: list[tuple[int, str]] = []
    bad_frames = 0
    while True:
        idx = buf.find(FRAME_MAGIC)
        if idx < 0:
            # Keep at most len(FRAME_MAGIC) - 1 trailing bytes in case a magic
            # header is split across TCP reads.
            if len(buf) >= len(FRAME_MAGIC):
                del buf[: -(len(FRAME_MAGIC) - 1)]
            break
        if idx > 0:
            del buf[:idx]
        if len(buf) < _MIN_FRAME_SIZE:
            break
        version = buf[4]
        packet_type = buf[5]
        if version != FRAME_VERSION:
            bad_frames += 1
            if bad_frames >= _MAX_CONSECUTIVE_BAD_FRAMES:
                _LOGGER.warning(
                    "Too many consecutive invalid socket frames (%d); clearing buffer",
                    bad_frames,
                )
                buf.clear()
                break
            _LOGGER.warning("Unknown socket message version %d; discarding", version)
            del buf[: len(FRAME_MAGIC)]
            continue
        payload_len = struct.unpack_from(">H", buf, 6)[0]
        frame_len = _HEADER_SIZE + payload_len + _CRC_SIZE
        if len(buf) < frame_len:
            break
        expected_crc = struct.unpack_from(">H", buf, _HEADER_SIZE + payload_len)[0]
        actual_crc = calc_crc16(memoryview(buf)[: _HEADER_SIZE + payload_len])
        if actual_crc != expected_crc:
            bad_frames += 1
            if bad_frames >= _MAX_CONSECUTIVE_BAD_FRAMES:
                _LOGGER.warning(
                    "Too many consecutive invalid socket frames (%d); clearing buffer",
                    bad_frames,
                )
                buf.clear()
                break
            _LOGGER.warning(
                "CRC mismatch on socket packet (got 0x%04x, expected 0x%04x); "
                "discarding",
                actual_crc,
                expected_crc,
            )
            del buf[: len(FRAME_MAGIC)]
            continue
        bad_frames = 0
        raw_payload = bytes(buf[_HEADER_SIZE : _HEADER_SIZE + payload_len])
        del buf[:frame_len]
        try:
            text = raw_payload.decode("utf-8")
        except UnicodeDecodeError:
            _LOGGER.warning("Ignoring non-UTF-8 socket packet payload")
            continue
        packets.append((packet_type, text))
    return packets


class SocketConnection(Transport):
    """Local TCP socket transport for PitBoss grills on port 8081."""

    def __init__(
        self,
        host: str,
        port: int = DEFAULT_PORT,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        loop: AbstractEventLoop | None = None,
    ) -> None:
        """Initializes a SocketConnection.

        :param host: IP address or hostname of the grill on the local network.
        :param port: TCP port (default `8081`).
        :param timeout: Connection timeout in seconds.
        :param loop: Optional asyncio event loop.
        """
        if not isinstance(host, str) or not host.strip():
            raise ValueError("host must be a non-empty string")
        if (
            isinstance(port, bool)
            or not isinstance(port, int)
            or not 1 <= port <= 65535
        ):
            raise ValueError(f"port must be an integer in 1..65535, got {port!r}")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise TypeError(
                f"timeout must be a finite positive number, not {type(timeout).__name__}"
            )
        try:
            parsed_timeout = float(timeout)
        except OverflowError as ex:
            raise ValueError(
                f"timeout must be a finite positive number, got {timeout!r}"
            ) from ex
        if not math.isfinite(parsed_timeout) or parsed_timeout <= 0:
            raise ValueError(
                f"timeout must be a finite positive number, got {timeout!r}"
            )
        super().__init__(loop=loop)
        self._host = host.strip()
        self._port = port
        self._timeout = parsed_timeout
        self._lifecycle_lock = Lock()
        self._write_lock = Lock()
        self._reader: StreamReader | None = None
        self._writer: StreamWriter | None = None
        self._connect_task: Task[tuple[StreamReader, StreamWriter]] | None = None
        self._handshake_cancelled = False
        self._read_task: Task[None] | None = None
        self._dispatch_task: Task[None] | None = None
        self._callback_queue: Queue[tuple[str, Any] | None] = Queue()

    def _check_not_reentrant(self) -> None:
        current = asyncio.current_task()
        if current is not None and (
            current is self._read_task or current is self._dispatch_task
        ):
            raise RuntimeError(
                "Cannot connect or disconnect this transport from a callback it is "
                "dispatching"
            )

    async def _open_connection(self) -> tuple[StreamReader, StreamWriter]:
        try:
            async with asyncio.timeout(self._timeout):
                return await asyncio.open_connection(self._host, self._port)
        except (OSError, TimeoutError) as ex:
            raise GrillUnavailable(
                f"Could not connect to {self._host}:{self._port}: {ex}"
            ) from ex

    async def _cleanup_connect_task(self) -> None:
        task = self._connect_task
        if task is None:
            return
        if not task.done():
            task.cancel()
            with suppress(Exception, asyncio.CancelledError):
                await task
        if task.done() and not task.cancelled() and task.exception() is None:
            _, writer = task.result()
            if writer is not self._writer and not writer.is_closing():
                writer.close()
                with suppress(OSError, ConnectionError):
                    await writer.wait_closed()

    async def connect(self) -> None:
        """Opens the TCP connection to the grill and starts the read loop."""
        self._check_not_reentrant()
        async with self._lifecycle_lock:
            if self.is_connected():
                return
            await self._disconnect_locked()
            self._handshake_cancelled = False
            self._connect_task = self._loop.create_task(self._open_connection())
            try:
                reader, writer = await self._connect_task
            except BaseException as ex:
                await self._cleanup_connect_task()
                if isinstance(ex, asyncio.CancelledError) and self._handshake_cancelled:
                    raise NotConnectedError(
                        "disconnect() was called while connecting"
                    ) from ex
                raise
            finally:
                self._connect_task = None
                self._handshake_cancelled = False
            self._reader = reader
            self._writer = writer
            self._callback_queue = Queue()
            queue = self._callback_queue
            self._read_task = self._loop.create_task(
                self._read_loop(reader, writer, queue)
            )
            self._dispatch_task = self._loop.create_task(
                self._dispatch_callbacks(queue)
            )

    async def disconnect(self) -> None:
        """Closes the TCP connection and stops background tasks."""
        self._check_not_reentrant()
        if (handshake := self._connect_task) is not None and not handshake.done():
            self._handshake_cancelled = True
            handshake.cancel()
        async with self._lifecycle_lock:
            await self._disconnect_locked()

    async def _disconnect_locked(self) -> None:
        writer, self._writer = self._writer, None
        self._reader = None
        read_task = self._read_task
        dispatch_task = self._dispatch_task

        # Signal cancellation to all resources up front so even if the caller
        # is cancelled during any await below, no background task is left running.
        if writer is not None and not writer.is_closing():
            writer.close()
        if read_task is not None and not read_task.done():
            read_task.cancel()
        if dispatch_task is not None and not dispatch_task.done():
            dispatch_task.cancel()

        current = asyncio.current_task()
        prev_cancelling = current.cancelling() if current is not None else 0
        try:
            if writer is not None:
                with suppress(OSError, ConnectionError):
                    await writer.wait_closed()
            if read_task is not None:
                try:
                    await read_task
                except asyncio.CancelledError:
                    if current is not None and current.cancelling() > prev_cancelling:
                        raise
                except Exception:
                    _LOGGER.exception("Socket read task ended with an unhandled error")
                finally:
                    if self._read_task is read_task:
                        self._read_task = None
            if dispatch_task is not None:
                try:
                    await dispatch_task
                except asyncio.CancelledError:
                    if current is not None and current.cancelling() > prev_cancelling:
                        raise
                except Exception:
                    _LOGGER.exception(
                        "Socket dispatch task ended with an unhandled error"
                    )
                finally:
                    if self._dispatch_task is dispatch_task:
                        self._dispatch_task = None
        finally:
            await self._fail_pending_commands()

    def is_connected(self) -> bool:
        """Returns True if the TCP socket is open."""
        return self._writer is not None and not self._writer.is_closing()

    async def _send_prepared_command(self, cmd: dict) -> None:
        payload = json.dumps(cmd)
        frame = encode_packet(PacketType.RPC, payload)
        async with self._write_lock:
            writer = self._writer
            if writer is None or writer.is_closing():
                raise NotConnectedError("Not connected")
            try:
                writer.write(frame)
                await writer.drain()
            except (OSError, ConnectionError) as ex:
                if not writer.is_closing():
                    writer.close()
                if self._writer is writer:
                    self._writer = None
                    self._reader = None
                    await self._fail_pending_commands()
                raise NotConnectedError(f"Socket write failed: {ex}") from ex

    async def _read_loop(
        self,
        reader: StreamReader,
        writer: StreamWriter,
        queue: Queue[tuple[str, Any] | None],
    ) -> None:
        buf = bytearray()
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    _LOGGER.debug("Local TCP socket closed by peer")
                    break
                buf.extend(chunk)
                for packet_type, payload in extract_packets(buf):
                    try:
                        await self._handle_packet(packet_type, payload, queue)
                    except Exception:
                        _LOGGER.exception(
                            "Error handling socket packet type=%d", packet_type
                        )
        except (OSError, ConnectionError) as ex:
            _LOGGER.debug("Local TCP socket read error: %s", ex)
        finally:
            # Signal the paired dispatch task to drain remaining updates and exit.
            queue.put_nowait(None)
            # Guard by writer identity so an orphaned read loop from a previous
            # connection never tears down a newly established connection.
            if self._writer is writer:
                self._writer = None
                self._reader = None
                await self._fail_pending_commands()
            if not writer.is_closing():
                writer.close()
                with suppress(OSError, ConnectionError):
                    await writer.wait_closed()

    async def _dispatch_callbacks(self, queue: Queue[tuple[str, Any] | None]) -> None:
        while True:
            item = await queue.get()
            if item is None:
                queue.task_done()
                return
            kind, payload = item
            try:
                if kind == "status":
                    if self._state_callback:
                        await self._state_callback(*payload)
                elif self._vdata_callback:
                    await self._vdata_callback(payload)
            except Exception:
                _LOGGER.exception("Error in %s callback for: %s", kind, payload)
            finally:
                queue.task_done()

    async def _handle_packet(
        self,
        packet_type: int,
        payload: str,
        queue: Queue[tuple[str, Any] | None],
    ) -> None:
        if packet_type == PacketType.RPC:
            try:
                data = json.loads(payload)
            except ValueError:
                _LOGGER.warning("Ignoring malformed RPC socket payload: %s", payload)
                return
            if not isinstance(data, dict):
                return
            msg_id = data.get("id")
            if not isinstance(msg_id, int) or isinstance(msg_id, bool):
                return
            if "error" in data and not isinstance(data["error"], dict):
                data = {**data, "error": {"message": str(data["error"])}}
            await self._on_command_response(data)
            return

        if packet_type == PacketType.DATA:
            try:
                data = json.loads(payload)
            except ValueError:
                _LOGGER.warning("Ignoring malformed data socket payload: %s", payload)
                return
            if (
                isinstance(data, dict)
                and isinstance(raw := data.get("data"), str)
                and self._state_callback
            ):
                status_payload = temperatures_payload = None
                match raw[:4]:
                    case "FE0B":
                        status_payload = raw
                    case "FE0C":
                        temperatures_payload = raw
                if status_payload or temperatures_payload:
                    queue.put_nowait(("status", (status_payload, temperatures_payload)))
            return

        if packet_type == PacketType.VDATA:
            if self._vdata_callback:
                queue.put_nowait(("vdata", payload))
            return

        _LOGGER.debug("Ignoring unknown socket packet type %d", packet_type)
