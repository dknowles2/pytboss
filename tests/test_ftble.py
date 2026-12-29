"""Tests for FlameTec BLE (`FTBLEProtocol`) transport."""

from __future__ import annotations

import asyncio
import gc
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError

from pytboss import FlameTecBleConnection
from pytboss.exceptions import NotConnectedError, RPCError
from pytboss.ftble import (
    CHAR_MCU_DATA,
    CHAR_MCU_TEMP,
    CHAR_WIFI_IP,
    CHAR_WIFI_SETUP,
    SERVICE_MCU_DATA,
    SERVICE_MCU_TEMP,
    SERVICE_WIFI_IP,
    SERVICE_WIFI_SETUP,
    _convert_mcu_command,
)
from pytboss.transport import METHOD_NOT_FOUND_CODE


def _make_device(
    address: str = "AA:BB:CC:DD:EE:FF", name: str = "FT-1234"
) -> BLEDevice:
    return BLEDevice(address=address, name=name, details={})


def _make_fake_client(
    *,
    missing_char: str | None = None,
    wrong_service_char: str | None = None,
    services_none: bool = False,
    mtu_size: int | None = None,
    is_connected: bool = True,
) -> MagicMock:
    client = MagicMock()
    client.disconnect = AsyncMock()
    client.write_gatt_char = AsyncMock()
    client.read_gatt_char = AsyncMock(return_value=bytearray())
    client.is_connected = is_connected
    if mtu_size is not None:
        client.mtu_size = mtu_size
    else:
        del client.mtu_size

    if services_none:
        client.services = None
        return client

    service_map: dict[str, set[str]] = {
        SERVICE_WIFI_SETUP: {CHAR_WIFI_SETUP},
        SERVICE_WIFI_IP: {CHAR_WIFI_IP},
        SERVICE_MCU_DATA: {CHAR_MCU_DATA},
        SERVICE_MCU_TEMP: {CHAR_MCU_TEMP},
    }
    for chars in service_map.values():
        if missing_char is not None:
            chars.discard(missing_char)
        if wrong_service_char is not None:
            chars.discard(wrong_service_char)
    if wrong_service_char is not None:
        service_map["0000ffff-0000-1000-8000-00805f9b34fb"] = {wrong_service_char}

    service_objs: dict[str, MagicMock] = {}
    for svc_uuid, chars in service_map.items():
        svc = MagicMock()
        svc.get_characteristic = MagicMock(
            side_effect=lambda uuid, _chars=chars: object() if uuid in _chars else None
        )
        service_objs[svc_uuid] = svc

    services = MagicMock()
    services.get_service = MagicMock(side_effect=lambda uuid: service_objs.get(uuid))
    client.services = services
    return client


@pytest.mark.asyncio
async def test_constructor_validation() -> None:
    dev = _make_device()
    # Valid boundaries succeed.
    assert FlameTecBleConnection(dev, poll_interval=1, write_chunk_size=1) is not None
    assert FlameTecBleConnection(dev, write_chunk_size=512) is not None

    for bad_interval in (True, False, "2.0", None):
        with pytest.raises(TypeError):
            FlameTecBleConnection(dev, poll_interval=bad_interval)  # type: ignore[arg-type]
    for bad_interval_val in (0, -1, float("nan"), float("inf"), float("-inf"), 10**400):
        with pytest.raises(ValueError):
            FlameTecBleConnection(dev, poll_interval=bad_interval_val)
    for bad_chunk in (True, False, 1.5, "500", None):
        with pytest.raises(TypeError):
            FlameTecBleConnection(dev, write_chunk_size=bad_chunk)  # type: ignore[arg-type]
    for bad_chunk_val in (0, -5, 513):
        with pytest.raises(ValueError):
            FlameTecBleConnection(dev, write_chunk_size=bad_chunk_val)


def test_convert_mcu_command() -> None:
    assert _convert_mcu_command("FE0901FF") == b"91"
    assert _convert_mcu_command("fe0901ff") == b"91"
    assert _convert_mcu_command("FE0902FF") == b"92"
    assert _convert_mcu_command("FE0900FF") == b"92"
    assert _convert_mcu_command("FE0102FF") == b"12"
    assert _convert_mcu_command("FE0101FF") is None
    assert _convert_mcu_command("FE0201FF") == b"21"
    assert _convert_mcu_command("FE0200FF") == b"22"
    assert _convert_mcu_command("FE0202FF") == b"22"
    assert _convert_mcu_command("FE0501020205FF") == b"51:225"
    assert _convert_mcu_command("FE0501000705FF") == b"51:075"
    assert _convert_mcu_command("FE05010202") is None
    assert _convert_mcu_command("FE0301FF") is None
    assert _convert_mcu_command("AA0901FF") is None
    assert _convert_mcu_command("FE09") is None
    assert _convert_mcu_command("FE 09 01 FF") is None
    assert _convert_mcu_command("FE090") is None
    assert _convert_mcu_command("") is None
    assert _convert_mcu_command("not-hex") is None
    assert _convert_mcu_command(None) is None  # type: ignore[arg-type]
    assert _convert_mcu_command(123) is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_connect_characteristic_validation_and_cleanup() -> None:
    dev = _make_device()
    conn = FlameTecBleConnection(dev, poll_interval=10.0)

    # Missing each characteristic, services=None, or characteristic under wrong service.
    bad_clients = [
        _make_fake_client(missing_char=CHAR_WIFI_SETUP),
        _make_fake_client(missing_char=CHAR_WIFI_IP),
        _make_fake_client(missing_char=CHAR_MCU_DATA),
        _make_fake_client(missing_char=CHAR_MCU_TEMP),
        _make_fake_client(services_none=True),
        _make_fake_client(wrong_service_char=CHAR_MCU_DATA),
    ]
    bad_clients[0].disconnect = AsyncMock(side_effect=BleakError("cleanup failed"))

    for bad_client in bad_clients:
        with (
            patch(
                "pytboss.ftble.bleak_retry_connector.establish_connection",
                AsyncMock(return_value=bad_client),
            ),
            pytest.raises(BleakError, match="Required FlameTec BLE characteristics"),
        ):
            await conn.connect()
        assert not conn.is_connected()
        bad_client.disconnect.assert_awaited_once()

    # Client already disconnected during setup is rejected.
    dead_client = _make_fake_client(is_connected=False)
    with (
        patch(
            "pytboss.ftble.bleak_retry_connector.establish_connection",
            AsyncMock(return_value=dead_client),
        ),
        pytest.raises(BleakError, match="disconnected during connection setup"),
    ):
        await conn.connect()
    assert not conn.is_connected()

    # Valid connect is idempotent and disconnect cleans up.
    good_client = _make_fake_client()
    with patch(
        "pytboss.ftble.bleak_retry_connector.establish_connection",
        AsyncMock(return_value=good_client),
    ) as establish:
        await conn.connect()
        assert conn.is_connected()
        await conn.connect()
        assert establish.await_count == 1
        await conn.disconnect()
        assert not conn.is_connected()
        good_client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_polling_emits_changes_survives_errors_and_guards_stale_reads() -> None:
    dev = _make_device()
    client = _make_fake_client()
    status_bytes = bytearray(bytes.fromhex("FE0B01"))
    temp_bytes = bytearray(bytes.fromhex("FE0C02"))

    phase = 0

    async def fake_read(uuid: str) -> bytearray:
        if uuid == CHAR_MCU_DATA:
            if phase == 0:
                raise BleakError("transient status error")
            if phase == 1:
                return status_bytes
            return bytearray()  # empty read must not overwrite cache
        if uuid == CHAR_MCU_TEMP:
            if phase == 1:
                raise BleakError("transient temp error")
            if phase == 0:
                return temp_bytes
            return bytearray()
        return bytearray()

    client.read_gatt_char = AsyncMock(side_effect=fake_read)
    received: list[tuple[str | None, str | None]] = []

    async def on_state(
        status_payload: str | None, temperatures_payload: str | None = None
    ) -> None:
        received.append((status_payload, temperatures_payload))
        if len(received) == 1:
            raise RuntimeError("subscriber bug must not kill poll loop")

    conn = FlameTecBleConnection(dev, poll_interval=10.0)
    conn.set_state_callback(on_state)

    with patch(
        "pytboss.ftble.bleak_retry_connector.establish_connection",
        AsyncMock(return_value=client),
    ):
        await conn.connect()
        await asyncio.sleep(0.02)
        # Phase 0: status errored, temps emitted (and callback raised, survived).
        assert received == [(None, "FE0C02")]

        # Phase 1: status succeeds, temps errors -> status emitted.
        phase = 1
        await conn._poll_once(client)
        assert received == [(None, "FE0C02"), ("FE0B01", None)]

        # Phase 2: empty reads do not clear cached state.
        phase = 2
        await conn._poll_once(client)
        assert await conn.send_command("PB.GetState", {}) == {
            "sc_11": "FE0B01",
            "sc_12": "FE0C02",
        }
        assert len(received) == 2

        # Disconnect mid-read does not update cache or invoke callback.
        async def disconnect_during_read(_uuid: str) -> bytearray:
            conn._on_disconnected(client)
            return bytearray(bytes.fromhex("FE0B99"))

        client.read_gatt_char = AsyncMock(side_effect=disconnect_during_read)
        await conn._poll_once(client)
        assert len(received) == 2
        assert conn._last_status == ""


@pytest.mark.asyncio
async def test_translated_rpcs_mtu_chunking_and_errors() -> None:
    dev = _make_device()
    client = _make_fake_client(mtu_size=23)  # ATT payload = 20 bytes
    conn = FlameTecBleConnection(dev, poll_interval=10.0, write_chunk_size=500)

    with pytest.raises(NotConnectedError):
        await conn.send_command("PB.GetFirmwareVersion", {})
    with pytest.raises(NotConnectedError):
        await conn.send_command_without_answer("Sys.Reboot", {})

    with patch(
        "pytboss.ftble.bleak_retry_connector.establish_connection",
        AsyncMock(return_value=client),
    ):
        await conn.connect()
        try:
            assert await conn.send_command("PB.GetFirmwareVersion", {}) == {
                "firmwareVersion": "15.0.0"
            }
            assert await conn.send_command("PBL.GetLoaderVersion", {}) == {
                "loaderVersion": "1000.0.0"
            }

            # MCU commands.
            assert (
                await conn.send_command(
                    "PB.SendMCUCommand", {"command": "FE0501020205FF"}
                )
                is None
            )
            client.write_gatt_char.assert_awaited_with(
                CHAR_MCU_DATA, bytearray(b"51:225")
            )

            assert (
                await conn.send_command("PB.SendMCUCommand", {"command": "FE0102FF"})
                is None
            )
            client.write_gatt_char.assert_awaited_with(CHAR_MCU_DATA, bytearray(b"12"))

            with pytest.raises(RPCError) as exc_info:
                await conn.send_command("PB.SendMCUCommand", {"command": "FE0101FF"})
            assert exc_info.value.code == METHOD_NOT_FOUND_CODE

            # Sys.Reboot (both with and without answer) & OTA.Start.
            await conn.send_command_without_answer("Sys.Reboot", {})
            client.write_gatt_char.assert_awaited_with(
                CHAR_WIFI_SETUP, bytearray(b"\x04")
            )
            assert await conn.send_command("OTA.Start", {}) is None
            client.write_gatt_char.assert_awaited_with(
                CHAR_WIFI_SETUP, bytearray(b"\x02")
            )

            # Config.Set uses UTF-8 byte length ("Café" = 5 bytes) and caps to MTU-3=20.
            client.write_gatt_char.reset_mock()
            assert (
                await conn.send_command(
                    "Config.Set",
                    {
                        "config": {
                            "wifi": {
                                "sta": {"ssid": "Café", "pass": "0123456789ABCDEF"}
                            }
                        }
                    },
                )
                is None
            )
            expected_payload = b"05Caf\xc3\xa90123456789ABCDEF"  # 23 bytes -> 20 + 3
            assert client.write_gatt_char.await_args_list == [
                ((CHAR_WIFI_SETUP, bytearray(expected_payload[:20])), {}),
                ((CHAR_WIFI_SETUP, bytearray(expected_payload[20:])), {}),
            ]

            # Config.Set open network (empty password) and 2-digit SSID length.
            client.write_gatt_char.reset_mock()
            assert (
                await conn.send_command(
                    "Config.Set",
                    {"config": {"wifi": {"sta": {"ssid": "1234567890", "pass": ""}}}},
                )
                is None
            )
            client.write_gatt_char.assert_awaited_once_with(
                CHAR_WIFI_SETUP, bytearray(b"101234567890")
            )

            # Exact 99-byte multi-byte UTF-8 SSID is accepted with "99" prefix;
            # 50 2-byte UTF-8 chars (100 bytes) is rejected with 404.
            client.write_gatt_char.reset_mock()
            assert (
                await conn.send_command(
                    "Config.Set",
                    {"config": {"wifi": {"sta": {"ssid": "é" * 49 + "a", "pass": ""}}}},
                )
                is None
            )
            assert client.write_gatt_char.await_count == 6  # 101 bytes / 20 = 6 chunks
            assert client.write_gatt_char.await_args_list[0].args[1][:2] == b"99"

            # Invalid Config.Set params -> 404.
            bad_params_cases: tuple[dict[str, object], ...] = (
                {"config": {}},
                {"config": {"wifi": {"sta": {"ssid": "", "pass": "x"}}}},
                {"config": {"wifi": {"sta": {"ssid": "a" * 100, "pass": "x"}}}},
                {"config": {"wifi": {"sta": {"ssid": "é" * 50, "pass": "x"}}}},
                {"config": {"wifi": {"sta": {"ssid": 123, "pass": "x"}}}},
                {"config": {"wifi": {"sta": {"ssid": "ok", "pass": 456}}}},
            )
            for bad_params in bad_params_cases:
                with pytest.raises(RPCError) as exc_info:
                    await conn.send_command("Config.Set", bad_params)
                assert exc_info.value.code == METHOD_NOT_FOUND_CODE

            # Config.Save with reboot=True waits 1s then writes 0x04.
            client.write_gatt_char.reset_mock()
            waited_timeouts: list[float | None] = []

            async def fake_wait_for(coro, timeout: float | None = None):
                coro.close()
                waited_timeouts.append(timeout)
                raise TimeoutError

            with patch("pytboss.ftble.asyncio.wait_for", side_effect=fake_wait_for):
                assert await conn.send_command("Config.Save", {"reboot": True}) is None
            assert waited_timeouts == [1.0]
            client.write_gatt_char.assert_awaited_once_with(
                CHAR_WIFI_SETUP, bytearray(b"\x04")
            )

            # Config.Save without boolean True reboot -> 404.
            for bad_save in ({}, {"reboot": False}, {"reboot": 1}):
                with pytest.raises(RPCError) as exc_info:
                    await conn.send_command("Config.Save", bad_save)
                assert exc_info.value.code == METHOD_NOT_FOUND_CODE

            # Unknown method -> 404.
            with pytest.raises(RPCError) as exc_info:
                await conn.send_command("RPC.List", {})
            assert exc_info.value.code == METHOD_NOT_FOUND_CODE

            # BleakError during GATT write propagates cleanly.
            client.write_gatt_char = AsyncMock(side_effect=BleakError("gatt fail"))
            with pytest.raises(BleakError, match="gatt fail"):
                await conn.send_command("Sys.Reboot", {})
        finally:
            await conn.disconnect()


@pytest.mark.asyncio
async def test_sys_get_info_and_wifi_scan_edge_cases() -> None:
    dev = _make_device()
    client = _make_fake_client()
    conn = FlameTecBleConnection(dev, poll_interval=10.0)

    with patch(
        "pytboss.ftble.bleak_retry_connector.establish_connection",
        AsyncMock(return_value=client),
    ):
        await conn.connect()
        try:
            # Valid IP with trailing NUL bytes.
            client.read_gatt_char = AsyncMock(
                return_value=bytearray(b"192.168.1.42\x00\x00")
            )
            assert await conn.send_command("Sys.GetInfo", {}) == {
                "wifi": {"status": "got ip", "sta_ip": "192.168.1.42"}
            }

            # Disconnected cases: leading dot, leading NUL, empty, no dot.
            for raw_ip in (
                bytearray(b".1.2.3"),
                bytearray(b"\x00192.168.1.1"),
                bytearray(b""),
                bytearray(b"0\x00"),
            ):
                client.read_gatt_char = AsyncMock(return_value=raw_ip)
                assert await conn.send_command("Sys.GetInfo", {}) == {
                    "wifi": {"status": "disconnected", "sta_ip": ""}
                }

            # Wifi.Scan: split across chunks, multiple entries in one chunk,
            # malformed entries skipped, weaker duplicate keeps max RSSI,
            # non-UTF8 handled, and terminates on empty read or 2nd duplicate.
            chunks = iter(
                [
                    bytearray(b";My-Home"),  # partial entry (no 2nd ';')
                    bytearray(b"-55;BadNoDash;BadRssi-abc;Guest-70;"),
                    bytearray(
                        b"-55;BadNoDash;BadRssi-abc;Guest-70;"
                    ),  # duplicate read skipped
                    bytearray(b"My-Home-80;"),  # 1st dup, weaker RSSI -> keeps -55
                    bytearray(
                        b"Third-60;Fourth\xff-62;\x00trailing"
                    ),  # 2 entries + non-UTF8
                    bytearray(b""),  # terminates cleanly with all entries drained
                ]
            )
            client.read_gatt_char = AsyncMock(
                side_effect=lambda _uuid: next(chunks, bytearray())
            )
            networks = await conn.send_command("Wifi.Scan", {})
            assert networks == [
                {
                    "ssid": "My-Home",
                    "bssid": "My-Home",
                    "auth": 0,
                    "rssi": -55,
                    "channel": 0,
                },
                {
                    "ssid": "Guest",
                    "bssid": "Guest",
                    "auth": 0,
                    "rssi": -70,
                    "channel": 0,
                },
                {
                    "ssid": "Third",
                    "bssid": "Third",
                    "auth": 0,
                    "rssi": -60,
                    "channel": 0,
                },
                {
                    "ssid": "Fourth\ufffd",
                    "bssid": "Fourth\ufffd",
                    "auth": 0,
                    "rssi": -62,
                    "channel": 0,
                },
            ]

            # Wifi.Scan terminates on 2nd duplicate without needing empty read.
            dup_chunks = iter(
                [
                    bytearray(b";A-60;B-70;"),
                    bytearray(b"A-50;"),  # 1st dup -> max(-60, -50) = -50
                    bytearray(b"B-65;"),  # 2nd dup -> stops
                    bytearray(b"NeverRead-40;"),
                ]
            )
            client.read_gatt_char = AsyncMock(
                side_effect=lambda _uuid: next(dup_chunks, bytearray())
            )
            networks2 = await conn.send_command("Wifi.Scan", {})
            assert isinstance(networks2, list)
            assert [(n["ssid"], n["rssi"]) for n in networks2] == [
                ("A", -50),
                ("B", -65),
            ]
        finally:
            await conn.disconnect()


@pytest.mark.asyncio
async def test_disconnect_during_config_save_and_outer_cancellation() -> None:
    dev1 = _make_device("AA:BB:CC:DD:EE:01", "FT-1")
    dev2 = _make_device("AA:BB:CC:DD:EE:02", "FT-2")
    client1 = _make_fake_client()
    client2 = _make_fake_client()

    conn = FlameTecBleConnection(dev1, poll_interval=10.0)

    with patch(
        "pytboss.ftble.bleak_retry_connector.establish_connection",
        AsyncMock(side_effect=[client1, client2]),
    ):
        await conn.connect()

        # Disconnect during Config.Save sleep aborts immediately without writing
        # to the replacement client after reset_device.
        save_task = asyncio.create_task(
            conn.send_command("Config.Save", {"reboot": True})
        )
        await asyncio.sleep(0.02)
        await conn.reset_device(dev2)
        with pytest.raises(NotConnectedError):
            await save_task
        client1.write_gatt_char.assert_not_awaited()
        client2.write_gatt_char.assert_not_awaited()

        # Outer cancellation during disconnect still clears client and fails pending.
        disconnect_started = asyncio.Event()
        release_disconnect = asyncio.Event()

        async def slow_disconnect() -> None:
            disconnect_started.set()
            await release_disconnect.wait()

        client2.disconnect = AsyncMock(side_effect=slow_disconnect)
        pending_fut: asyncio.Future[object] = asyncio.get_running_loop().create_future()
        conn._rpc_futures[99] = pending_fut

        disc_task = asyncio.create_task(conn.disconnect())
        await disconnect_started.wait()
        disc_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await disc_task

        assert not conn.is_connected()
        assert conn._ble_client is None
        assert pending_fut.done()
        with pytest.raises(NotConnectedError):
            pending_fut.result()


@pytest.mark.asyncio
async def test_disconnect_callback_and_reset_device() -> None:
    dev1 = _make_device("AA:BB:CC:DD:EE:01", "FT-1")
    dev2 = _make_device("AA:BB:CC:DD:EE:02", "FT-2")
    client1 = _make_fake_client()
    client2 = _make_fake_client()
    disconnected_clients: list[object] = []

    conn = FlameTecBleConnection(
        dev1,
        disconnect_callback=disconnected_clients.append,
        poll_interval=10.0,
    )

    with patch(
        "pytboss.ftble.bleak_retry_connector.establish_connection",
        AsyncMock(side_effect=[client1, client2]),
    ) as establish:
        await conn.connect()
        # Same address keeps existing connection.
        await conn.reset_device(_make_device("AA:BB:CC:DD:EE:01", "FT-1-new"))
        assert establish.await_count == 1

        # Different address reconnects without invoking disconnect_callback.
        await conn.reset_device(dev2)
        assert establish.await_count == 2
        assert disconnected_clients == []
        client1.disconnect.assert_awaited_once()

        # Stale disconnect from client1 is ignored.
        conn._on_disconnected(client1)
        assert conn.is_connected()
        assert disconnected_clients == []

        # Real disconnect from client2 clears state, fails pending, invokes callback.
        pending_fut: asyncio.Future[object] = asyncio.get_running_loop().create_future()
        conn._rpc_futures[7] = pending_fut
        conn._on_disconnected(client2)
        await asyncio.sleep(0)
        assert not conn.is_connected()
        assert disconnected_clients == [client2]
        with pytest.raises(NotConnectedError):
            pending_fut.result()

    # Failed reset_device resets _reconnecting to False.
    with (
        patch(
            "pytboss.ftble.bleak_retry_connector.establish_connection",
            AsyncMock(side_effect=BleakError("connect failed")),
        ),
        pytest.raises(BleakError, match="connect failed"),
    ):
        await conn.reset_device(dev1)
    assert conn._reconnecting is False


@pytest.mark.asyncio
async def test_disconnect_from_state_callback_and_mid_read_disconnect() -> None:
    dev = _make_device()
    client1 = _make_fake_client()

    async def read_only_temp(uuid: str) -> bytearray:
        if uuid == CHAR_MCU_TEMP:
            return bytearray(bytes.fromhex("FE0C02"))
        return bytearray()

    client1.read_gatt_char = AsyncMock(side_effect=read_only_temp)
    conn = FlameTecBleConnection(dev, poll_interval=10.0)

    disconnected_in_cb = asyncio.Event()

    async def on_state(
        status_payload: str | None, temperatures_payload: str | None = None
    ) -> None:
        del status_payload, temperatures_payload
        await conn.disconnect()
        disconnected_in_cb.set()

    conn.set_state_callback(on_state)

    with patch(
        "pytboss.ftble.bleak_retry_connector.establish_connection",
        AsyncMock(return_value=client1),
    ):
        await conn.connect()
        poll_task = conn._poll_task
        assert poll_task is not None
        await asyncio.wait_for(disconnected_in_cb.wait(), timeout=1.0)
        # Poll loop exits immediately instead of sleeping for poll_interval (10s).
        await asyncio.wait_for(poll_task, timeout=0.5)
        assert not conn.is_connected()
        client1.disconnect.assert_awaited_once()

    # Disconnect mid-_read_char returning empty bytes raises NotConnectedError.
    client2 = _make_fake_client()
    conn2 = FlameTecBleConnection(dev, poll_interval=10.0)
    with patch(
        "pytboss.ftble.bleak_retry_connector.establish_connection",
        AsyncMock(return_value=client2),
    ):
        await conn2.connect()

        async def drop_during_read(_uuid: str) -> bytearray:
            conn2._on_disconnected(client2)
            return bytearray()

        client2.read_gatt_char = AsyncMock(side_effect=drop_during_read)
        with pytest.raises(NotConnectedError):
            await conn2.send_command("Sys.GetInfo", {})

    # Reconnecting via connect() after unsolicited disconnect awaits old poll task.
    old_poll_task = conn2._poll_task
    assert old_poll_task is not None
    client3 = _make_fake_client()
    old_done_before_establish = False

    async def establish_client3(*_args: object, **_kwargs: object) -> MagicMock:
        nonlocal old_done_before_establish
        old_done_before_establish = old_poll_task.done()
        return client3

    with patch(
        "pytboss.ftble.bleak_retry_connector.establish_connection",
        AsyncMock(side_effect=establish_client3),
    ):
        await conn2.connect()
        assert old_done_before_establish is True
        assert conn2._poll_task is not old_poll_task
        assert conn2.is_connected()

        # Disconnect firing during write that raises BleakError does not leak
        # an unretrieved Future exception to the event loop exception handler.
        loop = asyncio.get_running_loop()
        loop_errors: list[dict[str, object]] = []
        prev_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, ctx: loop_errors.append(ctx))
        try:

            async def fail_write(_uuid: str, _data: bytearray) -> None:
                conn2._on_disconnected(client3)
                await asyncio.sleep(0)  # let _fail_pending_commands run first
                raise BleakError("write failed after disconnect")

            client3.write_gatt_char = AsyncMock(side_effect=fail_write)
            with pytest.raises(BleakError, match="write failed after disconnect"):
                await conn2.send_command("Sys.Reboot", {})
            await asyncio.sleep(0)
            gc.collect()
            assert loop_errors == []
        finally:
            loop.set_exception_handler(prev_handler)
        await conn2.disconnect()
