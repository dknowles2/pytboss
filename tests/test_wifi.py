"""Tests for the Mongoose WiFi RPC client."""

from unittest import mock

import pytest
from pytest import raises

from pytboss.exceptions import RPCError
from pytboss.transport import Transport
from pytboss.wifi import WiFi

NETWORK = {
    "ssid": "Kitchen",
    "bssid": "12:34:56:78:90:ab",
    # `auth`, not `authMode`. The RPC service and the JS API use different
    # names, and the loader scan uses the JS API.
    "auth": 3,
    "channel": 6,
    "rssi": -58,
}


@pytest.fixture
def mock_conn():
    conn = mock.AsyncMock(spec=Transport)
    conn.send_command = mock.AsyncMock(return_value=[NETWORK])
    return conn


async def test_scan_returns_the_array_as_sent(mock_conn):
    wifi = WiFi(mock_conn)
    assert await wifi.scan() == [NETWORK]
    mock_conn.send_command.assert_awaited_once_with("Wifi.Scan", {})


async def test_scan_when_the_device_does_not_serve_it(mock_conn):
    """For a method that does not exist, the real reply is the mg_rpc 404 error.

    The old version used a mock that returned `None`. A device without the
    method cannot send that reply. Thus, the test agreed with "empty" in the
    docstring, but the real code raised `RPCError`.
    """
    mock_conn.send_command.side_effect = RPCError("No handler for Wifi.Scan", 404)
    wifi = WiFi(mock_conn)
    assert await wifi.scan() == []


async def test_scan_when_the_device_answers_null(mock_conn):
    """The result must be a list. `RPC.List` had the same problem."""
    mock_conn.send_command.return_value = None
    wifi = WiFi(mock_conn)
    assert await wifi.scan() == []


async def test_a_failing_scan_is_not_read_as_absent(mock_conn):
    mock_conn.send_command.side_effect = RPCError("boom", -1)
    wifi = WiFi(mock_conn)
    with raises(RPCError):
        await wifi.scan()


async def test_scan_when_the_device_answers_an_object(mock_conn):
    mock_conn.send_command.return_value = {"error": "nope"}
    wifi = WiFi(mock_conn)
    assert await wifi.scan() == []


async def test_scan_finding_nothing(mock_conn):
    mock_conn.send_command.return_value = []
    wifi = WiFi(mock_conn)
    assert await wifi.scan() == []
