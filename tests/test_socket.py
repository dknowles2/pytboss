"""Tests for the local TCP socket transport (`pytboss.socket`)."""

from __future__ import annotations

import asyncio
import json
import struct
from asyncio import Event, StreamReader, StreamWriter, timeout
from collections.abc import AsyncGenerator
from unittest.mock import patch

import pytest

import pytboss
from pytboss.exceptions import (
    GrillUnavailable,
    NotConnectedError,
    RPCError,
    Unauthorized,
)
from pytboss.socket import (
    FRAME_MAGIC,
    PacketType,
    SocketConnection,
    calc_crc16,
    encode_packet,
    extract_packets,
)


def test_top_level_export() -> None:
    assert pytboss.SocketConnection is SocketConnection


def test_crc16_matches_known_aug_ccitt_vector() -> None:
    # Standard CRC-16/AUG-CCITT check value for b"123456789" is 0xE5CC.
    assert calc_crc16(b"123456789") == 0xE5CC
    assert calc_crc16(b"") == 0x1D0F


def test_encode_and_extract_roundtrip_multiple_packets() -> None:
    p1 = encode_packet(PacketType.RPC, '{"id":1,"result":{"ok":true}}')
    p2 = encode_packet(PacketType.DATA, '{"data":"FE0B0102"}')
    p3 = encode_packet(PacketType.VDATA, '{"p1T":165}')
    p4 = encode_packet(PacketType.VDATA, b"")  # Zero-length payload.

    buf = bytearray(b"noise" + p1 + b"<=<=PB" + p2 + b"<=PB" + p3 + p4)
    assert extract_packets(buf) == [
        (PacketType.RPC, '{"id":1,"result":{"ok":true}}'),
        (PacketType.DATA, '{"data":"FE0B0102"}'),
        (PacketType.VDATA, '{"p1T":165}'),
        (PacketType.VDATA, ""),
    ]
    assert buf == bytearray()


def test_extract_packets_handles_split_reads_bad_crc_version_and_non_utf8() -> None:
    valid = encode_packet(PacketType.RPC, '{"id":1}')

    corrupt_crc = bytearray(valid)
    corrupt_crc[-1] ^= 0xFF

    bad_ver = bytearray(valid)
    bad_ver[4] = 2

    non_utf8 = encode_packet(PacketType.VDATA, b"\xff\xfe\xfd")

    stream = bytes(corrupt_crc) + bytes(bad_ver) + non_utf8 + valid
    buf = bytearray()
    got: list[tuple[int, str]] = []
    # Feed 1 byte at a time to exercise split magic, split header, split body/CRC.
    for b in stream:
        buf.append(b)
        got.extend(extract_packets(buf))
    assert got == [(PacketType.RPC, '{"id":1}')]
    assert buf == bytearray()


def test_extract_packets_bounds_pathological_bad_headers() -> None:
    # Repeated false max-length headers must not stall or leave unbounded buffer.
    buf = bytearray(b"<=PB\x01\x01\xff\xff" * 9000)
    assert extract_packets(buf) == []
    assert buf == bytearray()


def test_encode_packet_max_payload_and_validation() -> None:
    max_frame = encode_packet(PacketType.VDATA, b"a" * 0xFFFF)
    buf = bytearray(max_frame)
    assert extract_packets(buf) == [(PacketType.VDATA, "a" * 0xFFFF)]

    with pytest.raises(TypeError):
        encode_packet(True, "x")
    with pytest.raises(TypeError):
        encode_packet("1", "x")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        encode_packet(1.9, "x")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        encode_packet(PacketType.RPC, 5)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        encode_packet(-1, "x")
    with pytest.raises(ValueError):
        encode_packet(256, "x")
    with pytest.raises(ValueError):
        encode_packet(PacketType.RPC, b"x" * 0x10000)


async def test_socket_init_validation() -> None:
    for bad_host in ("", "   ", 123, None):
        with pytest.raises(ValueError):
            SocketConnection(bad_host)  # type: ignore[arg-type]
    for bad_port in (0, -1, 70000, True, "8081"):
        with pytest.raises(ValueError):
            SocketConnection("127.0.0.1", port=bad_port)  # type: ignore[arg-type]
    for bad_timeout_type in (False, "5"):
        with pytest.raises(TypeError):
            SocketConnection("127.0.0.1", timeout=bad_timeout_type)  # type: ignore[arg-type]
    for bad_timeout in (0, -1, float("nan"), float("inf"), 10**400):
        with pytest.raises(ValueError):
            SocketConnection("127.0.0.1", timeout=bad_timeout)


class FakeGrillServer:
    """Minimal asyncio TCP server speaking the `<=PB` framed protocol."""

    def __init__(self) -> None:
        self.server: asyncio.Server | None = None
        self.port: int = 0
        self.writer: StreamWriter | None = None
        self.received_rpcs: list[dict] = []
        self.connected = Event()
        self.custom_reply: dict | None = None
        self._buf = bytearray()

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle_client, "127.0.0.1", 0)
        sock = self.server.sockets[0]
        self.port = sock.getsockname()[1]

    async def stop(self) -> None:
        if self.writer is not None and not self.writer.is_closing():
            self.writer.close()
            await self.writer.wait_closed()
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()

    async def _handle_client(self, reader: StreamReader, writer: StreamWriter) -> None:
        self.writer = writer
        self.connected.set()
        try:
            while chunk := await reader.read(4096):
                self._buf.extend(chunk)
                for ptype, payload in extract_packets(self._buf):
                    if ptype == PacketType.RPC:
                        cmd = json.loads(payload)
                        self.received_rpcs.append(cmd)
                        if self.custom_reply is not None:
                            reply = {"id": cmd["id"], **self.custom_reply}
                        else:
                            reply = {"id": cmd["id"], "result": {"echo": cmd["method"]}}
                        await self.send_packet(PacketType.RPC, json.dumps(reply))
        finally:
            if not writer.is_closing():
                writer.close()

    async def send_packet(self, ptype: PacketType, payload: str) -> None:
        assert self.writer is not None
        self.writer.write(encode_packet(ptype, payload))
        await self.writer.drain()


@pytest.fixture
async def fake_server() -> AsyncGenerator[FakeGrillServer, None]:
    server = FakeGrillServer()
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


async def test_socket_connect_rpc_errors_and_push_callbacks(
    fake_server: FakeGrillServer,
) -> None:
    states: list[tuple[str | None, str | None]] = []
    vdatas: list[str] = []
    got_all = Event()

    async def on_state(
        status_payload: str | None, temperatures_payload: str | None = None
    ) -> None:
        states.append((status_payload, temperatures_payload))
        if len(states) == 2 and len(vdatas) == 1:
            got_all.set()

    async def on_vdata(payload: str | dict) -> None:
        assert isinstance(payload, str)
        vdatas.append(payload)
        if len(states) == 2 and len(vdatas) == 1:
            got_all.set()

    conn = SocketConnection("127.0.0.1", fake_server.port)
    conn.set_state_callback(on_state)
    conn.set_vdata_callback(on_vdata)

    await conn.connect()
    # Second connect while already connected is a no-op.
    await conn.connect()
    try:
        assert conn.is_connected()
        assert await conn.send_command("PB.GetState", {}) == {"echo": "PB.GetState"}

        # RPC error and Unauthorized replies.
        fake_server.custom_reply = {"error": {"code": 401, "message": "Unauthorized"}}
        with pytest.raises(Unauthorized):
            await conn.send_command("PB.GetState", {})

        # Non-dict error reply fails fast with RPCError instead of hanging.
        fake_server.custom_reply = {"error": "boom"}
        with pytest.raises(RPCError, match="boom"):
            await conn.send_command("PB.GetState", {})

        # Result-less reply returns None.
        fake_server.custom_reply = {}
        assert (await conn.send_command("PB.WiFiAwakeWDT", {})) is None
        fake_server.custom_reply = None

        # Noise / malformed / unknown packets are safely ignored.
        await fake_server.send_packet(PacketType.RPC, "not-json")
        await fake_server.send_packet(PacketType.RPC, "[1,2]")
        await fake_server.send_packet(PacketType.RPC, '{"id":true,"result":{}}')
        await fake_server.send_packet(PacketType.RPC, '{"id":[1],"result":{}}')
        await fake_server.send_packet(PacketType.DATA, "not-json")
        await fake_server.send_packet(PacketType.DATA, '{"data":"FFFF"}')
        await fake_server.send_packet(99, "unknown")  # type: ignore[arg-type]

        # Real state & vdata pushes.
        await fake_server.send_packet(
            PacketType.DATA, json.dumps({"data": "FE0B1122", "rssi": -55})
        )
        await fake_server.send_packet(PacketType.DATA, json.dumps({"data": "FE0C3344"}))
        await fake_server.send_packet(PacketType.VDATA, '{"p1T": 170}')

        async with timeout(3):
            await got_all.wait()
    finally:
        await conn.disconnect()
        # Disconnect is idempotent.
        await conn.disconnect()

    assert not conn.is_connected()
    assert states == [("FE0B1122", None), (None, "FE0C3344")]
    assert vdatas == ['{"p1T": 170}']


async def test_socket_callback_can_send_rpc_and_isolates_exceptions(
    fake_server: FakeGrillServer,
) -> None:
    rpc_results: list[object] = []
    done = Event()
    calls = 0

    async def on_vdata(payload: str | dict) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom in callback")
        rpc_results.append(await conn.send_command("RPC.Ping", {}))
        done.set()

    conn = SocketConnection("127.0.0.1", fake_server.port)
    conn.set_vdata_callback(on_vdata)
    await conn.connect()
    try:
        await fake_server.connected.wait()
        await fake_server.send_packet(PacketType.VDATA, '{"step":1}')
        await fake_server.send_packet(PacketType.VDATA, '{"step":2}')
        async with timeout(3):
            await done.wait()
    finally:
        await conn.disconnect()

    assert rpc_results == [{"echo": "RPC.Ping"}]


async def test_socket_connect_refused_and_timeout() -> None:
    srv = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    srv.close()
    await srv.wait_closed()

    conn = SocketConnection("127.0.0.1", port, timeout=1.0)
    with pytest.raises(GrillUnavailable):
        await conn.connect()
    assert not conn.is_connected()

    async def hang_open(*args, **kwargs):
        await asyncio.sleep(5)

    with patch("pytboss.socket.asyncio.open_connection", side_effect=hang_open):
        conn_to = SocketConnection("127.0.0.1", 8081, timeout=0.05)
        with pytest.raises(GrillUnavailable):
            await conn_to.connect()


async def test_socket_disconnect_interrupts_inflight_connect() -> None:
    entered = Event()

    async def hang_open(*args, **kwargs):
        entered.set()
        await asyncio.sleep(5)

    with patch("pytboss.socket.asyncio.open_connection", side_effect=hang_open):
        conn = SocketConnection("127.0.0.1", 8081, timeout=5.0)
        connect_task = asyncio.create_task(conn.connect())
        async with timeout(3):
            await entered.wait()
        await conn.disconnect()
        with pytest.raises(NotConnectedError):
            await connect_task


async def test_socket_send_when_disconnected_and_write_error(
    fake_server: FakeGrillServer,
) -> None:
    conn = SocketConnection("127.0.0.1", fake_server.port)
    with pytest.raises(NotConnectedError):
        await conn.send_command("RPC.Ping", {})
    with pytest.raises(NotConnectedError):
        await conn.send_command_without_answer("Sys.Reboot", {})

    await conn.connect()
    try:
        assert conn._writer is not None
        with (
            patch.object(conn._writer, "drain", side_effect=BrokenPipeError("pipe")),
            pytest.raises(NotConnectedError),
        ):
            await conn.send_command("RPC.Ping", {})
        assert not conn.is_connected()
    finally:
        await conn.disconnect()


async def test_socket_peer_close_fails_pending_and_stops_dispatch_and_reconnects() -> (
    None
):
    got_cmd = Event()

    async def silent_handler(reader: StreamReader, writer: StreamWriter) -> None:
        await reader.read(4096)
        got_cmd.set()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(silent_handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    conn = SocketConnection("127.0.0.1", port)
    try:
        await conn.connect()
        dispatch_task = conn._dispatch_task
        assert dispatch_task is not None
        pending = asyncio.create_task(
            conn.send_command("PB.SlowCommand", {}, timeout=5.0)
        )
        async with timeout(3):
            await got_cmd.wait()
        with pytest.raises(NotConnectedError):
            await pending
        assert not conn.is_connected()
        # Dispatch task drains and exits cleanly on peer EOF.
        async with timeout(3):
            await dispatch_task
        assert dispatch_task.done()
        # Reconnecting after peer close succeeds cleanly.
        await conn.connect()
        assert conn.is_connected()
    finally:
        await conn.disconnect()
        server.close()
        await server.wait_closed()


async def test_socket_reentrant_disconnect_from_callback_raises(
    fake_server: FakeGrillServer,
) -> None:
    err_seen = Event()
    caught: list[Exception] = []

    async def on_vdata(payload: str | dict) -> None:
        try:
            await conn.disconnect()
        except RuntimeError as ex:
            caught.append(ex)
        finally:
            err_seen.set()

    conn = SocketConnection("127.0.0.1", fake_server.port)
    conn.set_vdata_callback(on_vdata)
    await conn.connect()
    try:
        await fake_server.connected.wait()
        await fake_server.send_packet(PacketType.VDATA, "{}")
        async with timeout(3):
            await err_seen.wait()
    finally:
        await conn.disconnect()

    assert len(caught) == 1
    assert "callback" in str(caught[0])


def test_frame_header_layout_matches_wire_spec() -> None:
    frame = encode_packet(PacketType.RPC, "hi")
    assert frame[:4] == FRAME_MAGIC
    assert frame[4] == 1
    assert frame[5] == 1
    assert struct.unpack_from(">H", frame, 6)[0] == 2
    assert frame[8:10] == b"hi"
    assert struct.unpack_from(">H", frame, 10)[0] == calc_crc16(frame[:10])


async def test_disconnect_inside_active_cancellation_completes_full_teardown(
    fake_server: FakeGrillServer,
) -> None:
    """Calling disconnect() from an except CancelledError handler must clean up both tasks."""
    conn = SocketConnection("127.0.0.1", fake_server.port)
    await conn.connect()
    dispatch_task = conn._dispatch_task
    assert dispatch_task is not None

    ready = Event()

    async def worker() -> None:
        ready.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await conn.disconnect()
            raise

    task = asyncio.create_task(worker())
    await ready.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert conn._read_task is None
    assert conn._dispatch_task is None
    assert dispatch_task.done()


async def test_stale_write_error_does_not_fail_new_connection_commands(
    fake_server: FakeGrillServer,
) -> None:
    """A write failure on an old writer must not fail pending commands on a new writer."""
    conn = SocketConnection("127.0.0.1", fake_server.port)
    await conn.connect()
    old_writer = conn._writer
    assert old_writer is not None

    entered_drain = Event()
    release_drain = Event()

    async def slow_failing_drain() -> None:
        entered_drain.set()
        await release_drain.wait()
        raise BrokenPipeError("stale pipe")

    with patch.object(old_writer, "drain", side_effect=slow_failing_drain):
        stale_send = asyncio.create_task(
            conn._send_prepared_command({"id": 1, "method": "RPC.Ping", "params": {}})
        )
        await entered_drain.wait()

        # Disconnect and reconnect while stale_send still holds _write_lock.
        await conn.disconnect()
        await conn.connect()
        assert conn._writer is not None and conn._writer is not old_writer

        # Queue a new RPC on the new connection; it waits on _write_lock.
        new_rpc = asyncio.create_task(conn.send_command("PB.GetState", {}))
        await asyncio.sleep(0)

        # Let the stale write fail — it must NOT fail new_rpc!
        release_drain.set()
        with pytest.raises(NotConnectedError):
            await stale_send

        assert await new_rpc == {"echo": "PB.GetState"}
    await conn.disconnect()
