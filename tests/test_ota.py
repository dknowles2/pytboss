"""Tests for OTA RPC client."""

from unittest import mock

import pytest

from pytboss.ota import OTA
from pytboss.transport import Transport


@pytest.fixture
def mock_conn():
    conn = mock.AsyncMock(spec=Transport)
    conn.send_command = mock.AsyncMock(return_value={})
    return conn


async def test_update_sends_the_mongoose_method(mock_conn):
    """`OTA.Update`, not `OTA.Start`. No Mongoose firmware has `OTA.Start`."""
    ota = OTA(mock_conn)
    await ota.update("http://example.com/firmware.zip")
    mock_conn.send_command.assert_awaited_once_with(
        "OTA.Update", {"url": "http://example.com/firmware.zip"}
    )


async def test_update_with_commit_timeout(mock_conn):
    ota = OTA(mock_conn)
    await ota.update("http://example.com/firmware.zip", commit_timeout=120)
    mock_conn.send_command.assert_awaited_once_with(
        "OTA.Update",
        {"url": "http://example.com/firmware.zip", "commit_timeout": 120},
    )


async def test_update_omits_commit_timeout_rather_than_sending_null(mock_conn):
    """With no timeout, the device does not go back automatically. It is not a timeout of `None`."""
    ota = OTA(mock_conn)
    await ota.update("http://example.com/firmware.zip")
    _, params = mock_conn.send_command.await_args.args
    assert "commit_timeout" not in params


async def test_start_is_the_esp_idf_method(mock_conn):
    """We keep this method, because `OTA.Start` is correct on firmware `16.x`, and only there."""
    ota = OTA(mock_conn)
    await ota.start("http://example.com/firmware.bin", commit_timeout=60)
    mock_conn.send_command.assert_awaited_once_with(
        "OTA.Start",
        {"url": "http://example.com/firmware.bin", "commit_timeout": 60},
    )


async def test_commit(mock_conn):
    ota = OTA(mock_conn)
    await ota.commit()
    mock_conn.send_command.assert_awaited_once_with("OTA.Commit", {})


async def test_revert(mock_conn):
    ota = OTA(mock_conn)
    await ota.revert()
    mock_conn.send_command.assert_awaited_once_with("OTA.Revert", {})


async def test_create_snapshot_defaults_to_no_parameters(mock_conn):
    ota = OTA(mock_conn)
    await ota.create_snapshot()
    mock_conn.send_command.assert_awaited_once_with("OTA.CreateSnapshot", {})


async def test_create_snapshot_with_parameters(mock_conn):
    ota = OTA(mock_conn)
    await ota.create_snapshot(set_as_revert=True, commit_timeout=90)
    mock_conn.send_command.assert_awaited_once_with(
        "OTA.CreateSnapshot", {"set_as_revert": True, "commit_timeout": 90}
    )


async def test_create_snapshot_sends_set_as_revert_false(mock_conn):
    """`False` is a value that the caller selected. Only `None` means "not set"."""
    ota = OTA(mock_conn)
    await ota.create_snapshot(set_as_revert=False)
    mock_conn.send_command.assert_awaited_once_with(
        "OTA.CreateSnapshot", {"set_as_revert": False}
    )


async def test_get_boot_state(mock_conn):
    """The format in the Mongoose documentation, and the reply from a real grill."""
    mock_conn.send_command.return_value = {
        "active_slot": 0,
        "is_committed": True,
        "revert_slot": 0,
        "commit_timeout": 0,
    }
    ota = OTA(mock_conn)
    result = await ota.get_boot_state()
    mock_conn.send_command.assert_awaited_once_with("OTA.GetBootState", {})
    assert result["is_committed"] is True


async def test_get_boot_state_when_a_rollback_is_pending(mock_conn):
    mock_conn.send_command.return_value = {
        "active_slot": 1,
        "is_committed": False,
        "revert_slot": 0,
        "commit_timeout": 300,
    }
    ota = OTA(mock_conn)
    result = await ota.get_boot_state()
    # Without this check, the test always passes. `get_boot_state` returns
    # the reply with no change, and the mock replies to all method names.
    # Thus, the test passed also when the RPC name was a name that does not
    # exist.
    mock_conn.send_command.assert_awaited_once_with("OTA.GetBootState", {})
    assert result["is_committed"] is False
    assert result["commit_timeout"] == 300


async def test_get_status_is_the_shape_a_grill_sends(mock_conn):
    """The reply from a PB1600PS1 with firmware 0.5.7, with no changes.

    `state` is an int, the text is in `message`, and the progress is in
    `progress_percent`. The previous test checked `state="progress"`, `msg`
    and `progress`. Somebody made up that format from the method name. For
    this reason, the incorrect docstring passed review.
    """
    mock_conn.send_command.return_value = {
        "state": 0,
        "message": "idle",
        "is_committed": True,
        "progress_percent": 0,
        "commit_timeout": 0,
        "partition": 0,
    }
    ota = OTA(mock_conn)
    result = await ota.get_status()
    mock_conn.send_command.assert_awaited_once_with("OTA.Status", {})
    assert result["state"] == 0
    assert result["message"] == "idle"
    assert result["progress_percent"] == 0


async def test_getters_narrow_a_result_less_reply(mock_conn):
    """`send_command` can return `None`. A method that reads a value must still return a dict."""
    mock_conn.send_command.return_value = None
    ota = OTA(mock_conn)
    assert await ota.get_status() == {}
    assert await ota.get_boot_state() == {}


async def test_bluetooth_start(mock_conn):
    mock_conn.send_command.return_value = None
    ota = OTA(mock_conn)
    assert (await ota.bluetooth_start()) is None
    mock_conn.send_command.assert_awaited_once_with("OTA.BluetoothStart", {})


async def test_bluetooth_finalize(mock_conn):
    mock_conn.send_command.return_value = {"ok": True}
    ota = OTA(mock_conn)
    assert await ota.bluetooth_finalize("abc", "def") == {"ok": True}
    mock_conn.send_command.assert_awaited_once_with(
        "OTA.BluetoothFinalize", {"sign_r": "abc", "sign_s": "def"}
    )


async def test_loader_bootstrap(mock_conn):
    mock_conn.send_command.return_value = None
    ota = OTA(mock_conn)
    assert (await ota.loader_bootstrap("loader.bin", "r1", "s1")) is None
    mock_conn.send_command.assert_awaited_once_with(
        "OTA.LoaderBootstrap",
        {"filename": "loader.bin", "sign_r": "r1", "sign_s": "s1"},
    )
