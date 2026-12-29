import asyncio
import json
from itertools import zip_longest
from unittest import mock

import bleak
import pytest
from bleak_retry_connector import BleakClientWithServiceCache
from pytest import raises

from pytboss import ble
from pytboss.exceptions import NotConnectedError, RPCError, Unauthorized


@mock.patch("bleak_retry_connector.establish_connection")
@mock.patch("bleak.BleakClient", spec=True)
@mock.patch("bleak.BLEDevice", spec=True)
async def test_connect_disconnect(
    mock_device, mock_bleak_client, mock_establish_connection
):
    mock_establish_connection.return_value = mock_bleak_client

    conn = ble.BleConnection(mock_device)
    await conn.connect()
    assert conn.is_connected()
    await conn.disconnect()
    assert not conn.is_connected()

    mock_establish_connection.assert_awaited()
    mock_bleak_client.start_notify.assert_has_awaits(
        [
            mock.call(ble.CHAR_RPC_RX_CTL, conn._on_rpc_data_received),
            mock.call(ble.CHAR_DEBUG_LOG, conn._on_debug_log_received),
        ]
    )
    mock_bleak_client.disconnect.assert_awaited()


@mock.patch("bleak_retry_connector.establish_connection")
async def test_reset_device(mock_establish_connection):
    mock_old_device = mock.create_autospec(bleak.BLEDevice)
    mock_new_device = mock.create_autospec(bleak.BLEDevice)
    mock_old_device.name = "OLD DEVICE NAME"
    mock_new_device.name = "NEW DEVICE NAME"
    mock_old_bleak_client = mock.create_autospec(bleak.BleakClient)
    mock_new_bleak_client = mock.create_autospec(bleak.BleakClient)
    mock_establish_connection.return_value = mock_old_bleak_client

    conn = ble.BleConnection(mock_old_device)
    await conn.connect()

    mock_establish_connection.assert_awaited_with(
        client_class=BleakClientWithServiceCache,
        device=mock_old_device,
        name=mock_old_device.name,
        disconnected_callback=conn._on_disconnected,
    )
    mock_old_bleak_client.disconnect.side_effect = lambda: conn._on_disconnected(None)
    mock_old_bleak_client.start_notify.assert_has_awaits(
        [
            mock.call(ble.CHAR_RPC_RX_CTL, conn._on_rpc_data_received),
            mock.call(ble.CHAR_DEBUG_LOG, conn._on_debug_log_received),
        ]
    )

    mock_establish_connection.return_value = mock_new_bleak_client
    await conn.reset_device(mock_new_device)
    assert conn.is_connected()

    mock_old_bleak_client.disconnect.assert_awaited()
    mock_establish_connection.assert_awaited_with(
        client_class=BleakClientWithServiceCache,
        device=mock_new_device,
        name=mock_new_device.name,
        disconnected_callback=conn._on_disconnected,
    )
    mock_new_bleak_client.start_notify.assert_has_awaits(
        [
            mock.call(ble.CHAR_RPC_RX_CTL, conn._on_rpc_data_received),
            mock.call(ble.CHAR_DEBUG_LOG, conn._on_debug_log_received),
        ]
    )


@mock.patch("bleak_retry_connector.establish_connection")
async def test_reset_device_connect_failure_resets_reconnecting_flag(
    mock_establish_connection,
):
    """Regression test: _reconnecting must change back to False also if connect() fails.

    Before this fix, if establish_connection() raised an error during
    reset_device(), _reconnecting stayed True. Then the code did not call
    disconnect_callback for later disconnects, and there was no error.
    """
    mock_old_device = mock.create_autospec(bleak.BLEDevice)
    mock_new_device = mock.create_autospec(bleak.BLEDevice)
    mock_old_device.name = "OLD DEVICE NAME"
    mock_new_device.name = "NEW DEVICE NAME"
    mock_old_bleak_client = mock.create_autospec(bleak.BleakClient)
    mock_establish_connection.return_value = mock_old_bleak_client

    disconnect_callback = mock.Mock()
    conn = ble.BleConnection(mock_old_device, disconnect_callback=disconnect_callback)
    await conn.connect()

    # Make establish_connection fail during the reset (for example, no BLE slots).
    mock_establish_connection.side_effect = Exception("No connection slots available")

    try:
        await conn.reset_device(mock_new_device)
    except Exception:  # noqa: BLE001, S110
        pass

    # _reconnecting must be False, so that later disconnects call the callback.
    assert not conn._reconnecting
    # The code must call the disconnect callback. Make a disconnect occur.
    conn._on_disconnected(mock_old_bleak_client)
    disconnect_callback.assert_called_once_with(mock_old_bleak_client)


@mock.patch("bleak_retry_connector.establish_connection")
async def test_concurrent_resets_run_one_at_a_time(mock_establish_connection):
    """When two resets run at the same time, their disconnect and connect steps must not mix.

    A connection takes some seconds. A caller that starts resets from
    discovery starts one for each advertisement while it is disconnected.
    Thus, many resets wait during that time. Without a lock, one
    `establish_connection` left a connected client that nothing used.
    """
    device_a = mock.create_autospec(bleak.BLEDevice)
    device_b = mock.create_autospec(bleak.BLEDevice)
    device_a.name = device_b.name = "GRILL"

    in_flight = 0
    max_in_flight = 0

    async def slow_establish(**kwargs):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        # Yield, so that the other reset can run between the steps.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        in_flight -= 1
        return mock.create_autospec(bleak.BleakClient)

    mock_establish_connection.side_effect = slow_establish

    conn = ble.BleConnection(device_a)
    await asyncio.gather(conn.reset_device(device_a), conn.reset_device(device_b))

    assert max_in_flight == 1
    assert conn.is_connected()


@mock.patch("bleak_retry_connector.establish_connection")
async def test_connect_racing_a_reset_runs_one_at_a_time(mock_establish_connection):
    """`connect()` gets the lifecycle lock itself, not only through a reset.

    This sequence can occur: a caller connects through `reset_device`
    (discovery). The connection closes before the next `connect()` call
    runs, and the closed connection starts another reset. Thus, `connect()`
    and `reset_device` run at the same time on a disconnected transport.
    Without the lock on `connect()`, both run `establish_connection` at the
    same time, and one connection stays open with no reference.
    """
    device_a = mock.create_autospec(bleak.BLEDevice)
    device_b = mock.create_autospec(bleak.BLEDevice)
    device_a.name = device_b.name = "GRILL"
    device_a.address = "AA:BB:CC:DD:EE:FF"
    device_b.address = "AA:BB:CC:DD:EE:FF"

    in_flight = 0
    max_in_flight = 0

    async def slow_establish(**kwargs):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        # Yield, so that the other call can run between the steps.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        in_flight -= 1
        return mock.create_autospec(bleak.BleakClient)

    mock_establish_connection.side_effect = slow_establish

    conn = ble.BleConnection(device_a)
    await asyncio.gather(conn.connect(), conn.reset_device(device_b))

    assert max_in_flight == 1
    assert conn.is_connected()


@mock.patch("bleak_retry_connector.establish_connection")
async def test_disconnect_racing_a_reset_leaves_nothing_behind(
    mock_establish_connection,
):
    """`disconnect()` also gets the lifecycle lock itself.

    This sequence can occur (found in a review of the lock): discovery
    connects through `reset_device`. The connection closes, so the flag is
    cleared, and the closed connection starts another reset. This reset
    closes and opens the connection fully, because it is not for the same
    connection. Then the entry unloads and calls `disconnect()` while that
    reset runs. Without the lock, `disconnect()` runs between the close and
    the reconnect of the reset. The client that the reset then opens stays
    open after the unload. Thus, nobody closes the connection, and the
    transport says that it is connected after a `disconnect()`.
    """
    first_seen = mock.create_autospec(bleak.BLEDevice)
    readvertised = mock.create_autospec(bleak.BLEDevice)
    first_seen.name = readvertised.name = "GRILL"
    first_seen.address = readvertised.address = "AA:BB:CC:DD:EE:FF"
    client_1 = mock.create_autospec(bleak.BleakClient)
    client_2 = mock.create_autospec(bleak.BleakClient)
    clients = iter([client_1, client_2])

    async def slow_establish(**kwargs):
        # Yield, so that the disconnect can run between the steps.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return next(clients)

    mock_establish_connection.side_effect = slow_establish

    conn = ble.BleConnection(first_seen)
    await conn.reset_device(first_seen)
    assert conn.is_connected()

    # The connection closes. This also starts the reset below.
    conn._on_disconnected(client_1)

    await asyncio.gather(conn.reset_device(readvertised), conn.disconnect())

    assert not conn.is_connected()
    assert conn._ble_client is None
    # `disconnect()` closed the client that the reset opened. The client did
    # not stay open after the unload.
    client_2.disconnect.assert_awaited()
    assert mock_establish_connection.await_count == 2


@mock.patch("bleak_retry_connector.establish_connection")
async def test_a_queued_duplicate_reset_keeps_the_fresh_connection(
    mock_establish_connection,
):
    """Resets for the same grill keep the connection. They do not close and open it again.

    When the later resets run, the first reset has already connected. It is
    not useful to close that connection and open it again to the same
    address. The code still uses the newer `BLEDevice`.
    """
    first_seen = mock.create_autospec(bleak.BLEDevice)
    readvertised = mock.create_autospec(bleak.BLEDevice)
    first_seen.name = readvertised.name = "GRILL"
    first_seen.address = readvertised.address = "AA:BB:CC:DD:EE:FF"
    mock_bleak_client = mock.create_autospec(bleak.BleakClient)
    mock_establish_connection.return_value = mock_bleak_client

    conn = ble.BleConnection(first_seen)
    await asyncio.gather(conn.reset_device(first_seen), conn.reset_device(readvertised))

    assert conn.is_connected()
    mock_establish_connection.assert_awaited_once()
    mock_bleak_client.disconnect.assert_not_awaited()
    assert conn._ble_device is readvertised


@mock.patch("bleak_retry_connector.establish_connection")
async def test_reset_to_a_different_address_still_reconnects(
    mock_establish_connection,
):
    """The code compares the address. A different device still gets a full reset."""
    device_a = mock.create_autospec(bleak.BLEDevice)
    device_b = mock.create_autospec(bleak.BLEDevice)
    device_a.name = device_b.name = "GRILL"
    device_a.address = "AA:BB:CC:DD:EE:FF"
    device_b.address = "11:22:33:44:55:66"
    client_a = mock.create_autospec(bleak.BleakClient)
    client_b = mock.create_autospec(bleak.BleakClient)
    mock_establish_connection.side_effect = [client_a, client_b]

    conn = ble.BleConnection(device_a)
    await conn.connect()
    await conn.reset_device(device_b)

    assert conn.is_connected()
    client_a.disconnect.assert_awaited_once()
    assert conn._ble_device is device_b
    assert mock_establish_connection.await_count == 2


@mock.patch("bleak_retry_connector.establish_connection")
@mock.patch("bleak.BleakClient", spec=True)
@mock.patch("bleak.BLEDevice", spec=True)
async def test_subscribe_debug_logs(
    mock_device, mock_bleak_client, mock_establish_connection
):
    mock_establish_connection.return_value = mock_bleak_client

    conn = ble.BleConnection(mock_device)
    state_cb = mock.AsyncMock()
    conn.set_state_callback(state_cb)
    await conn.connect()

    state_data = bytearray(b"<==PB: FE0B.STATE [10]")
    await conn._on_debug_log_received(None, state_data)
    state_cb.assert_awaited_once_with("FE0B.STATE", None)


@mock.patch("bleak_retry_connector.establish_connection")
@mock.patch("bleak.BleakClient", spec=True)
@mock.patch("bleak.BLEDevice", spec=True)
async def test_subscribe_debug_logs_pbv3m(
    mock_device, mock_bleak_client, mock_establish_connection
):
    mock_establish_connection.return_value = mock_bleak_client

    conn = ble.BleConnection(mock_device)
    state_cb = mock.AsyncMock()
    conn.set_state_callback(state_cb)
    await conn.connect()

    # PBV3 M payloads have no checksum suffix — only 2 whitespace-separated parts.
    state_data = bytearray(
        b"<==PB:  FE0B020205090600090600090600000000000802000802010200000000000000000000000000000100000000FF"
    )
    await conn._on_debug_log_received(None, state_data)
    state_cb.assert_awaited_once_with(
        "FE0B020205090600090600090600000000000802000802010200000000000000000000000000000100000000FF",
        None,
    )

    state_cb.reset_mock()
    temp_data = bytearray(
        b"<==PB:  FE0C02020509060009060009060000000000080201030000080201FF"
    )
    await conn._on_debug_log_received(None, temp_data)
    state_cb.assert_awaited_once_with(
        None,
        "FE0C02020509060009060009060000000000080201030000080201FF",
    )


@mock.patch("bleak_retry_connector.establish_connection")
@mock.patch("bleak.BleakClient", spec=True)
@mock.patch("bleak.BLEDevice", spec=True)
async def test_send_command(mock_device, mock_bleak_client, mock_establish_connection):
    mock_establish_connection.return_value = mock_bleak_client
    loop = asyncio.get_running_loop()
    conn = ble.BleConnection(mock_device, loop=loop)
    await conn.connect()
    # TODO: Rewrite this test to fake out notify routines instead of patching create_future.
    future = loop.create_future()
    with mock.patch.object(loop, "create_future") as mock_create_future:
        mock_create_future.return_value = future
        # Simulate an _on_rpc_data_received() call
        future.set_result({"my": "data"})
        result = await conn.send_command("Some.Command", {"foo": "bar"})
        assert result == {"my": "data"}

        mock_bleak_client.write_gatt_char.assert_has_awaits(
            [
                mock.call(ble.CHAR_RPC_TX_CTL, bytearray([0, 0, 0, 61])),
                mock.call(ble.CHAR_RPC_DATA, bytearray(b'{"id": 1, "method": ')),
                mock.call(ble.CHAR_RPC_DATA, bytearray(b'"Some.Command", "par')),
                mock.call(ble.CHAR_RPC_DATA, bytearray(b'ams": {"foo": "bar"}')),
                mock.call(ble.CHAR_RPC_DATA, bytearray(b"}")),
            ]
        )


def chunk(s: str, size: int = 10) -> list[str]:
    iterators = [iter(s)] * size
    return ["".join(x) for x in zip_longest(*iterators, fillvalue="")]


@mock.patch("bleak_retry_connector.establish_connection")
@mock.patch("bleak.BleakClient", spec=True)
@mock.patch("bleak.BLEDevice", spec=True)
async def test_on_rpc_data_received(
    mock_device, mock_bleak_client, mock_establish_connection
):
    mock_establish_connection.return_value = mock_bleak_client
    loop = asyncio.get_running_loop()
    conn = ble.BleConnection(mock_device, loop=loop)
    await conn.connect()
    future = loop.create_future()
    conn._rpc_futures[1] = future

    resp = {"id": 1, "result": {"foo": "bar"}}
    resp_json = json.dumps(resp)

    mock_bleak_client.read_gatt_char.side_effect = [
        bytearray(n.encode("utf-8")) for n in chunk(resp_json)
    ]
    await conn._on_rpc_data_received(mock.Mock(), bytearray([0, 0, 0, len(resp_json)]))
    assert future.done()
    assert future.result() == resp["result"]
    mock_bleak_client.read_gatt_char.assert_has_awaits(
        [mock.call(ble.CHAR_RPC_DATA)] * 3
    )


@mock.patch("bleak_retry_connector.establish_connection")
@mock.patch("bleak.BleakClient", spec=True)
@mock.patch("bleak.BLEDevice", spec=True)
async def test_on_rpc_error_received(
    mock_device, mock_bleak_client, mock_establish_connection
):
    mock_establish_connection.return_value = mock_bleak_client
    loop = asyncio.get_running_loop()
    conn = ble.BleConnection(mock_device, loop=loop)
    await conn.connect()
    future = loop.create_future()
    conn._rpc_futures[1] = future

    resp = {"id": 1, "error": {"code": 1234, "message": "Oh noes"}}
    resp_json = json.dumps(resp)

    mock_bleak_client.read_gatt_char.side_effect = [
        bytearray(n.encode("utf-8")) for n in chunk(resp_json)
    ]
    await conn._on_rpc_data_received(mock.Mock(), bytearray([0, 0, 0, len(resp_json)]))
    assert future.done()
    with raises(RPCError, match="Oh noes"):
        future.result()

    mock_bleak_client.read_gatt_char.assert_has_awaits(
        [mock.call(ble.CHAR_RPC_DATA)] * 3
    )


def test_encode_decode_len():
    assert ble._encode_len(2**32 - 1) == bytearray([255, 255, 255, 255])
    assert ble._decode_len(bytearray([255, 255, 255, 255])) == 2**32 - 1


@mock.patch("bleak_retry_connector.establish_connection")
@mock.patch("bleak.BleakClient", spec=True)
@mock.patch("bleak.BLEDevice", spec=True)
async def test_connect_when_already_connected(
    mock_device, mock_bleak_client, mock_establish_connection
):
    mock_establish_connection.return_value = mock_bleak_client

    conn = ble.BleConnection(mock_device)
    await conn.connect()
    assert conn.is_connected()

    # A second connect must do nothing (the code logs it at debug level).
    await conn.connect()
    mock_establish_connection.assert_awaited_once()


@mock.patch("bleak_retry_connector.establish_connection")
async def test_connect_no_device(mock_establish_connection):
    mock_device = mock.create_autospec(bleak.BLEDevice)
    conn = ble.BleConnection(mock_device)
    conn._ble_device = None

    await conn.connect()

    assert not conn.is_connected()
    mock_establish_connection.assert_not_awaited()


@mock.patch("bleak_retry_connector.establish_connection")
@mock.patch("bleak.BleakClient", spec=True)
@mock.patch("bleak.BLEDevice", spec=True)
async def test_disconnect_swallows_exception(
    mock_device, mock_bleak_client, mock_establish_connection
):
    mock_establish_connection.return_value = mock_bleak_client
    conn = ble.BleConnection(mock_device)
    await conn.connect()

    mock_bleak_client.disconnect.side_effect = Exception("Bluetooth is awful")

    await conn.disconnect()  # Should not raise.
    assert not conn.is_connected()


async def test_send_prepared_command_no_client():
    mock_device = mock.create_autospec(bleak.BLEDevice)
    conn = ble.BleConnection(mock_device)
    # The transport never connected, so there is no BLE client. Before, this
    # returned with no error. Then the caller waited for a reply to a command
    # that was not sent.
    with raises(NotConnectedError):
        await conn._send_prepared_command({"id": 1, "method": "foo", "params": {}})


async def test_on_rpc_data_received_no_client():
    mock_device = mock.create_autospec(bleak.BLEDevice)
    conn = ble.BleConnection(mock_device)
    # The transport never connected, so there is no BLE client.
    await conn._on_rpc_data_received(mock.Mock(), bytearray([0, 0, 0, 0]))


@mock.patch("bleak_retry_connector.establish_connection")
@mock.patch("bleak.BleakClient", spec=True)
@mock.patch("bleak.BLEDevice", spec=True)
async def test_debug_log_bad_checksum(
    mock_device, mock_bleak_client, mock_establish_connection
):
    mock_establish_connection.return_value = mock_bleak_client
    conn = ble.BleConnection(mock_device)
    state_cb = mock.AsyncMock()
    conn.set_state_callback(state_cb)
    await conn.connect()

    # Checksum (5) doesn't match the actual payload length (10).
    bad_data = bytearray(b"<==PB: FE0B.STATE [5]")
    await conn._on_debug_log_received(None, bad_data)
    state_cb.assert_not_awaited()


@mock.patch("bleak_retry_connector.establish_connection")
@mock.patch("bleak.BleakClient", spec=True)
@mock.patch("bleak.BLEDevice", spec=True)
async def test_debug_log_unknown_format(
    mock_device, mock_bleak_client, mock_establish_connection
):
    mock_establish_connection.return_value = mock_bleak_client
    conn = ble.BleConnection(mock_device)
    state_cb = mock.AsyncMock()
    conn.set_state_callback(state_cb)
    await conn.connect()

    # Not 2 or 3 parts split by spaces. The code must ignore it.
    await conn._on_debug_log_received(None, bytearray(b"<==PB:"))
    state_cb.assert_not_awaited()


@mock.patch("bleak_retry_connector.establish_connection")
@mock.patch("bleak.BleakClient", spec=True)
@mock.patch("bleak.BLEDevice", spec=True)
async def test_debug_log_vdata(
    mock_device, mock_bleak_client, mock_establish_connection
):
    mock_establish_connection.return_value = mock_bleak_client
    conn = ble.BleConnection(mock_device)
    vdata_cb = mock.AsyncMock()
    conn.set_vdata_callback(vdata_cb)
    await conn.connect()

    data = bytearray(b'<==PBD:  {"foo":"bar"}')
    await conn._on_debug_log_received(None, data)
    vdata_cb.assert_awaited_once_with('{"foo":"bar"}')


@mock.patch("bleak_retry_connector.establish_connection")
@mock.patch("bleak.BleakClient", spec=True)
@mock.patch("bleak.BLEDevice", spec=True)
async def test_a_failed_notify_does_not_report_connected(
    mock_device, mock_bleak_client, mock_establish_connection
):
    """The code cannot receive data until the notifications are registered.

    If the transport said that it was connected before then, a command could
    get no reply, but `is_connected()` said that the transport was correct.
    """
    mock_establish_connection.return_value = mock_bleak_client
    mock_bleak_client.start_notify.side_effect = bleak.exc.BleakError("nope")

    conn = ble.BleConnection(mock_device)
    with raises(bleak.exc.BleakError):
        await conn.connect()

    assert not conn.is_connected()


@mock.patch("bleak_retry_connector.establish_connection")
@mock.patch("bleak.BleakClient", spec=True)
@mock.patch("bleak.BLEDevice", spec=True)
async def test_a_command_after_disconnect_reports_not_connected(
    mock_device, mock_bleak_client, mock_establish_connection
):
    """All the other transports raise `NotConnectedError`. Before, this one raised
    a `BleakError` from a client that it had already disconnected."""
    mock_establish_connection.return_value = mock_bleak_client

    conn = ble.BleConnection(mock_device)
    await conn.connect()
    await conn.disconnect()

    with raises(NotConnectedError):
        await conn.send_command("PB.GetState", {}, timeout=1.0)


@mock.patch("bleak_retry_connector.establish_connection")
@mock.patch("bleak.BleakClient", spec=True)
@mock.patch("bleak.BLEDevice", spec=True)
async def test_disconnect_notification_during_shutdown_does_not_raise(
    mock_device, mock_bleak_client, mock_establish_connection
):
    """Bleak calls `_on_disconnected` synchronously, also when the loop stops.
    Then the schedule step would raise an error in the bleak callback."""
    mock_establish_connection.return_value = mock_bleak_client
    conn = ble.BleConnection(mock_device)
    await conn.connect()

    with mock.patch.object(
        conn._loop, "create_task", side_effect=RuntimeError("loop is closing")
    ):
        conn._on_disconnected(mock_bleak_client)

    assert not conn.is_connected()


@mock.patch("bleak_retry_connector.establish_connection")
@mock.patch("bleak.BleakClient", spec=True)
@mock.patch("bleak.BLEDevice", spec=True)
async def test_debug_log_vdata_with_a_space(
    mock_device, mock_bleak_client, mock_establish_connection
):
    """A JSON string value that contains a space is still one payload.

    This can occur through `set_virtual_data`. The grill sends back the data
    that was written. Thus, if a caller wrote a string with a space, this
    parse raised `ValueError` in the notification callback.
    """
    mock_establish_connection.return_value = mock_bleak_client
    conn = ble.BleConnection(mock_device)
    vdata_cb = mock.AsyncMock()
    conn.set_vdata_callback(vdata_cb)
    await conn.connect()

    data = bytearray(b'<==PBD:  {"note":"hello world"}')
    await conn._on_debug_log_received(None, data)

    vdata_cb.assert_awaited_once_with('{"note":"hello world"}')


@mock.patch("bleak_retry_connector.establish_connection")
@mock.patch("bleak.BleakClient", spec=True)
@mock.patch("bleak.BLEDevice", spec=True)
async def test_debug_log_checksum_counts_the_whole_payload(
    mock_device, mock_bleak_client, mock_establish_connection
):
    """The code measures all of a payload that has a space, not only the part before the space."""
    mock_establish_connection.return_value = mock_bleak_client
    conn = ble.BleConnection(mock_device)
    vdata_cb = mock.AsyncMock()
    conn.set_vdata_callback(vdata_cb)
    await conn.connect()

    payload = '{"note":"hello world"}'
    data = bytearray(f"<==PBD:  {payload} [{len(payload)}]".encode())
    await conn._on_debug_log_received(None, data)

    vdata_cb.assert_awaited_once_with(payload)


@mock.patch("bleak_retry_connector.establish_connection")
@mock.patch("bleak.BleakClient", spec=True)
@mock.patch("bleak.BLEDevice", spec=True)
async def test_on_rpc_data_received_gives_up_on_an_empty_read(
    mock_device, mock_bleak_client, mock_establish_connection
):
    """A read that returns nothing cannot continue.

    Without this check, the loop reads empty data forever. The loop never
    waits, so no other task on the event loop can run.
    """
    mock_establish_connection.return_value = mock_bleak_client
    conn = ble.BleConnection(mock_device, loop=asyncio.get_running_loop())
    await conn.connect()
    mock_bleak_client.read_gatt_char.side_effect = [
        bytearray(b"partial"),
        bytearray(b""),
        bytearray(b"never reached"),
    ]

    await asyncio.wait_for(
        conn._on_rpc_data_received(mock.Mock(), bytearray([0, 0, 0, 64])), timeout=5
    )

    assert mock_bleak_client.read_gatt_char.await_count == 2


@mock.patch("bleak_retry_connector.establish_connection")
@mock.patch("bleak.BleakClient", spec=True)
@mock.patch("bleak.BLEDevice", spec=True)
async def test_on_rpc_data_received_rejects_an_implausible_length(
    mock_device, mock_bleak_client, mock_establish_connection
):
    """The length comes from the notification, and can be up to 4 GiB."""
    mock_establish_connection.return_value = mock_bleak_client
    conn = ble.BleConnection(mock_device, loop=asyncio.get_running_loop())
    await conn.connect()

    await conn._on_rpc_data_received(mock.Mock(), bytearray([0xFF, 0xFF, 0xFF, 0xFF]))

    mock_bleak_client.read_gatt_char.assert_not_awaited()


@mock.patch("bleak_retry_connector.establish_connection")
@mock.patch("bleak.BleakClient", spec=True)
@mock.patch("bleak.BLEDevice", spec=True)
async def test_an_unsolicited_disconnect_releases_the_client(
    mock_device, mock_bleak_client, mock_establish_connection
):
    """For the send code, a connection that closed must look like a disconnect.

    `_send_prepared_command` uses only `_ble_client` to decide. If the old
    client stays, the code raises `BleakError`, but after `disconnect()` it
    raises `NotConnectedError`.
    """
    mock_establish_connection.return_value = mock_bleak_client
    conn = ble.BleConnection(mock_device, loop=asyncio.get_running_loop())
    await conn.connect()

    # Bleak calls this itself when the grill disconnects.
    conn._on_disconnected(mock_bleak_client)
    # Let the cleanup task complete. Then the next command is a new command,
    # not one that `_fail_pending_commands` fails.
    await asyncio.sleep(0)
    # A real client refuses after the connection closes.
    mock_bleak_client.write_gatt_char.side_effect = bleak.exc.BleakError(
        "Not connected"
    )

    assert conn.is_connected() is False
    with pytest.raises(NotConnectedError):
        await conn.send_command("PB.GetState", {}, timeout=1)


@mock.patch("bleak_retry_connector.establish_connection")
@mock.patch("bleak.BleakClient", spec=True)
@mock.patch("bleak.BLEDevice", spec=True)
async def test_a_disconnect_for_a_replaced_client_is_ignored(
    mock_device, mock_bleak_client, mock_establish_connection
):
    """A late callback for the previous client must not clear the current client."""
    mock_establish_connection.return_value = mock_bleak_client
    conn = ble.BleConnection(mock_device, loop=asyncio.get_running_loop())
    await conn.connect()

    conn._on_disconnected(mock.Mock())  # An earlier client.

    assert conn._ble_client is mock_bleak_client


@mock.patch("bleak_retry_connector.establish_connection")
@mock.patch("bleak.BleakClient", spec=True)
@mock.patch("bleak.BLEDevice", spec=True)
async def test_a_failed_start_notify_releases_the_connection(
    mock_device, mock_bleak_client, mock_establish_connection
):
    """The connection was made, so no other code will close it.

    If not, each retry would use one of the few slots on the adapter, and the
    next `connect()` would replace the only reference to it.
    """
    mock_establish_connection.return_value = mock_bleak_client
    mock_bleak_client.start_notify.side_effect = bleak.exc.BleakError("no notify")
    conn = ble.BleConnection(mock_device, loop=asyncio.get_running_loop())

    with pytest.raises(bleak.exc.BleakError):
        await conn.connect()

    mock_bleak_client.disconnect.assert_awaited_once()
    assert conn._ble_client is None
    assert conn.is_connected() is False


async def test_a_drop_mid_send_raises_the_contract_error():
    """Before, the code checked `_ble_client` outside the lock, and used it inside the lock.

    `_on_disconnected` clears it, and it can change at each await between
    chunks. A disconnect after the length header raised `AttributeError` on
    `None`, not the `NotConnectedError` that the transport must raise.
    """
    conn = ble.BleConnection.__new__(ble.BleConnection)
    conn._lock = asyncio.Lock()
    client = mock.AsyncMock()

    # Cleared before the send starts: the documented error occurs.
    conn._ble_client = None
    with raises(NotConnectedError):
        await conn._send_prepared_command({"id": 1, "method": "M", "params": {}})

    # The problem case: the disconnect callback runs after the code sends
    # the length header. The client that the code kept under the lock
    # completes the send. The code does not use `None` for the next chunk.
    conn._ble_client = client

    async def write_and_drop(*args, **kwargs):
        conn._ble_client = None

    client.write_gatt_char = mock.AsyncMock(side_effect=write_and_drop)
    await conn._send_prepared_command({"id": 1, "method": "M", "params": {}})
    assert client.write_gatt_char.await_count > 1  # The header and the payload chunks.

    # If the backend finds that the connection closed, bleak raises its own
    # error on the closed client. The send is permitted to raise this error.
    # It must never raise `AttributeError`.
    conn._ble_client = client
    client.write_gatt_char = mock.AsyncMock(
        side_effect=[None, bleak.exc.BleakError("disconnected")]
    )
    with raises(bleak.exc.BleakError):
        await conn._send_prepared_command({"id": 1, "method": "M", "params": {}})


async def test_a_drop_mid_reply_abandons_the_read_cleanly():
    """The receive code runs in the bleak notification handler.

    An exception there shows as an unhandled task traceback, and no caller
    gets it. Before, a disconnect between chunks raised `AttributeError` on
    `None`. Now the code stops the read, as for a short response.
    `_on_disconnected` fails the command that waits for the reply.
    """
    conn = ble.BleConnection.__new__(ble.BleConnection)
    conn._lock = asyncio.Lock()
    client = mock.AsyncMock()

    # The client is cleared after the notification arrived, but before the
    # code got the lock. There is nothing to read. Return, and do not raise.
    conn._ble_client = None
    await conn._on_rpc_data_received(None, bytearray(b"\x00\x00\x00\x05"))

    # If bleak raises its error during the read, the code stops the read, as
    # for a short response.
    conn._ble_client = client
    client.read_gatt_char = mock.AsyncMock(
        side_effect=[b"x", bleak.exc.BleakError("disconnected")]
    )
    await conn._on_rpc_data_received(None, bytearray(b"\x00\x00\x00\x05"))

    # The problem case: `_on_disconnected` clears `_ble_client` between
    # chunks. The client that the code kept under the lock completes the
    # read. The code does not use `None` for the next chunk.
    conn._rpc_futures = {}
    conn._ble_client = client
    reply = b'{"id": 9}'
    chunks = iter([reply[:4], reply[4:]])

    async def clear_mid_read(*args, **kwargs):
        conn._ble_client = None
        return next(chunks)

    client.read_gatt_char = mock.AsyncMock(side_effect=clear_mid_read)
    await conn._on_rpc_data_received(None, bytearray(len(reply).to_bytes(4, "big")))


async def test_disconnect_fails_the_commands_in_flight():
    """After `disconnect()`, callers must not wait for their full timeout.

    Before, only the bleak disconnect callback failed the commands that
    waited for replies. But if `client.disconnect()` raises an error (the
    code catches and logs it), or if the backend does not call the callback
    for a disconnect that this code starts, no other code fails them. Then
    each caller waits the full 30 s, and gets no result.
    """
    conn = ble.BleConnection.__new__(ble.BleConnection)
    conn._lock = asyncio.Lock()
    conn._lifecycle_lock = asyncio.Lock()
    conn._rpc_futures = {}
    conn._last_command_id = 0
    conn._loop = asyncio.get_running_loop()
    conn._is_connected = True
    conn._reconnecting = False
    client = mock.AsyncMock()
    # The worse case: the disconnect also fails, so the disconnect callback
    # never runs.
    client.disconnect = mock.AsyncMock(
        side_effect=bleak.exc.BleakError("backend refused")
    )
    conn._ble_client = client

    cmd = asyncio.create_task(conn.send_command("PB.GetState", {}, timeout=30))
    await asyncio.sleep(0.05)  # Let the command be sent and register its future.

    await conn.disconnect()

    async with asyncio.timeout(3):
        with raises(NotConnectedError):
            await cmd


async def test_write_packet_size_validation_and_chunking():
    device = mock.create_autospec(bleak.BLEDevice)
    for bad_type in (True, False, "20", 20.5, None):
        with raises(TypeError):
            ble.BleConnection(device, write_packet_size=bad_type)  # type: ignore[arg-type]
    for bad_val in (-1, 0, 19, 513):
        with raises(ValueError):
            ble.BleConnection(device, write_packet_size=bad_val)

    # Boundary values 20 and 512 are accepted.
    assert ble.BleConnection(device, write_packet_size=20).write_packet_size == 20
    assert ble.BleConnection(device, write_packet_size=512).write_packet_size == 512

    conn = ble.BleConnection(device, write_packet_size=64)
    assert conn.write_packet_size == 64

    client = mock.AsyncMock()
    conn._ble_client = client
    conn._is_connected = True

    cmd = {"id": 1, "method": "PB.SetVirtualData", "params": {"note": "x" * 150}}
    await conn._send_prepared_command(cmd)

    encoded = json.dumps(cmd).encode("utf-8")
    writes = client.write_gatt_char.await_args_list
    assert writes[0] == mock.call(ble.CHAR_RPC_TX_CTL, len(encoded).to_bytes(4, "big"))
    data_chunks = [c.args[1] for c in writes[1:]]
    assert len(data_chunks) > 2
    assert [len(c) for c in data_chunks[:-1]] == [64] * (len(data_chunks) - 1)
    assert 0 < len(data_chunks[-1]) <= 64
    assert b"".join(data_chunks) == encoded


@mock.patch("bleak_retry_connector.establish_connection")
async def test_optimize_packet_size_negotiates_and_resets_on_disconnect_and_drop(
    mock_establish_connection,
):
    device = mock.create_autospec(bleak.BLEDevice)
    device.name = "PBL-1234"
    client = mock.AsyncMock()
    client.mtu_size = 247
    mock_establish_connection.return_value = client

    conn = ble.BleConnection(device)
    with raises(NotConnectedError):
        await conn.optimize_packet_size()

    await conn.connect()
    assert conn.write_packet_size == 20

    for bad_type in (True, False, "5", None):
        with raises(TypeError):
            await conn.optimize_packet_size(timeout=bad_type)  # type: ignore[arg-type]
    for bad_val in (-1, 0, float("inf"), float("-inf"), float("nan"), 10**400):
        with raises(ValueError):
            await conn.optimize_packet_size(timeout=bad_val)

    # Reply immediately when the probe writes to CHAR_RPC_DATA.
    probe_chunks: list[int] = []

    async def fake_write(char_uuid: str, data: bytearray) -> None:
        if char_uuid == ble.CHAR_RPC_DATA:
            probe_chunks.append(len(data))
            # After the last chunk arrives, resolve the pending RPC.Ping future.
            if len(data) < 244:
                for cmd_id, fut in list(conn._rpc_futures.items()):
                    if not fut.done():
                        fut.set_result(None)

    client.write_gatt_char.side_effect = fake_write

    size = await conn.optimize_packet_size(timeout=5.0)
    assert size == 244
    assert conn.write_packet_size == 244
    assert probe_chunks[0] == 244

    # Repeat call with same MTU does not re-probe.
    probe_chunks.clear()
    assert await conn.optimize_packet_size() == 244
    assert probe_chunks == []

    # Stale disconnect callback for a different client does NOT reset size.
    conn._on_disconnected(mock.AsyncMock())
    assert conn.write_packet_size == 244

    # Unsolicited disconnect for the active client DOES reset size.
    conn._on_disconnected(client)
    assert conn.write_packet_size == 20

    # Reconnect and verify explicit disconnect also resets size, and MTU > 515
    # clamps to MAX_WRITE_PACKET_SIZE (512).
    await conn.connect()
    client.mtu_size = 600
    with mock.patch.object(
        conn, "_send_probe_command", mock.AsyncMock(return_value=None)
    ) as mock_probe:
        assert await conn.optimize_packet_size() == 512
        assert mock_probe.await_args is not None
        assert mock_probe.await_args.kwargs["chunk_size"] == 512
    await conn.disconnect()
    assert conn.write_packet_size == 20


@mock.patch("bleak_retry_connector.establish_connection")
async def test_optimize_packet_size_mtu_edge_cases_and_failures(
    mock_establish_connection,
):
    device = mock.create_autospec(bleak.BLEDevice)
    device.name = "PBL-1234"
    client = mock.AsyncMock()
    mock_establish_connection.return_value = client

    conn = ble.BleConnection(device)
    await conn.connect()

    # Non-int, bool, or <= 23 MTU returns current size without probing.
    with mock.patch.object(conn, "_send_probe_command") as mock_probe:
        for mtu in (None, True, "247", -1, 0, 20, 23):
            client.mtu_size = mtu
            assert await conn.optimize_packet_size() == 20
        mock_probe.assert_not_awaited()

    client.mtu_size = 185
    for exc in (TimeoutError(), bleak.exc.BleakError("fail"), RPCError("err")):
        with mock.patch.object(
            conn, "_send_probe_command", mock.AsyncMock(side_effect=exc)
        ):
            assert await conn.optimize_packet_size() == 20
        assert conn.write_packet_size == 20

    # Unauthorized is NOT masked as an MTU failure.
    with (
        mock.patch.object(
            conn, "_send_probe_command", mock.AsyncMock(side_effect=Unauthorized("401"))
        ),
        raises(Unauthorized),
    ):
        await conn.optimize_packet_size()
    assert conn.write_packet_size == 20

    # Cancellation mid-probe leaves write_packet_size untouched at 20.
    probe_started = asyncio.Event()

    async def hanging_probe(*args, **kwargs):
        probe_started.set()
        await asyncio.sleep(5)

    with mock.patch.object(conn, "_send_probe_command", side_effect=hanging_probe):
        task = asyncio.create_task(conn.optimize_packet_size())
        await probe_started.wait()
        # While probe is in flight, write_packet_size is still 20!
        assert conn.write_packet_size == 20
        task.cancel()
        with raises(asyncio.CancelledError):
            await task
    assert conn.write_packet_size == 20

    # Disconnect mid-probe raises NotConnectedError even if probe raises BleakError.
    async def disconnect_then_bleak_error(*args, **kwargs):
        conn._on_disconnected(client)
        raise bleak.exc.BleakError("disconnected")

    with (
        mock.patch.object(
            conn, "_send_probe_command", side_effect=disconnect_then_bleak_error
        ),
        raises(NotConnectedError),
    ):
        await conn.optimize_packet_size()
    assert conn.write_packet_size == 20


@mock.patch("bleak_retry_connector.establish_connection")
async def test_optimize_packet_size_timeout_covers_hung_write_and_serializes(
    mock_establish_connection,
):
    device = mock.create_autospec(bleak.BLEDevice)
    device.name = "PBL-1234"
    client = mock.AsyncMock()
    client.mtu_size = 247
    mock_establish_connection.return_value = client

    conn = ble.BleConnection(device, write_packet_size=64)
    await conn.connect()

    # Hung write_gatt_char times out within probe timeout and preserves 64.
    async def hang_write(*args, **kwargs):
        await asyncio.sleep(5)

    client.write_gatt_char.side_effect = hang_write
    assert await conn.optimize_packet_size(timeout=0.05) == 64
    assert conn.write_packet_size == 64

    # Concurrent optimize_packet_size calls serialize; only one probe runs.
    probe_calls = 0
    release = asyncio.Event()

    async def slow_ok_probe(*args, **kwargs):
        nonlocal probe_calls
        probe_calls += 1
        await release.wait()

    with mock.patch.object(conn, "_send_probe_command", side_effect=slow_ok_probe):
        t1 = asyncio.create_task(conn.optimize_packet_size())
        t2 = asyncio.create_task(conn.optimize_packet_size())
        await asyncio.sleep(0.02)
        release.set()
        assert await asyncio.gather(t1, t2) == [244, 244]
    assert probe_calls == 1

    # Custom configured write_packet_size (64) is restored on disconnect.
    conn._on_disconnected(client)
    assert conn.write_packet_size == 64
