import asyncio

import pytest

from pytboss.exceptions import GrillUnavailable, NotConnectedError
from pytboss.transport import Transport, as_dict


class FakeTransport(Transport):
    """A minimal Transport subclass to test the base class directly."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[dict] = []
        self._connected = False

    async def connect(self) -> None:
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False

    def is_connected(self) -> bool:
        return self._connected

    async def _send_prepared_command(self, cmd: dict) -> None:
        self.sent.append(cmd)


async def test_send_command_without_answer():
    conn = FakeTransport()
    await conn.send_command_without_answer("Some.Method", {"foo": "bar"})
    assert conn.sent == [{"id": 1, "method": "Some.Method", "params": {"foo": "bar"}}]


async def test_on_command_response_unknown_id():
    conn = FakeTransport()
    handled = await conn._on_command_response({"id": 999, "result": {}})
    assert handled is False


async def test_response_without_result_resolves_the_command():
    """Mongoose OS does not send `result` when a handler returns nothing."""
    conn = FakeTransport()
    task = asyncio.create_task(conn.send_command("Sys.Reboot", {}, timeout=None))
    await asyncio.sleep(0)  # Let it register its future.

    handled = await conn._on_command_response({"id": 1})

    assert handled is True
    assert await task is None


async def test_send_command_gives_up_instead_of_waiting_forever():
    """If a reply never arrives, the caller must not wait forever."""
    conn = FakeTransport()
    with pytest.raises(TimeoutError):
        await conn.send_command("PB.GetState", {}, timeout=0.01)
    # Also, the future must be removed.
    assert conn._rpc_futures == {}


async def test_fail_pending_commands_wakes_the_caller():
    """The caller must not wait for a reply that cannot arrive now."""
    conn = FakeTransport()
    task = asyncio.create_task(conn.send_command("PB.GetState", {}, timeout=None))
    await asyncio.sleep(0)  # Let it register its future.

    await conn._fail_pending_commands()

    with pytest.raises(NotConnectedError):
        await task
    assert conn._rpc_futures == {}


async def test_fail_pending_commands_can_carry_a_reason():
    conn = FakeTransport()
    task = asyncio.create_task(conn.send_command("PB.GetState", {}, timeout=None))
    await asyncio.sleep(0)

    await conn._fail_pending_commands(GrillUnavailable("gone"))

    with pytest.raises(GrillUnavailable):
        await task


async def test_fail_pending_commands_with_nothing_in_flight():
    conn = FakeTransport()
    await conn._fail_pending_commands()
    assert conn._rpc_futures == {}


async def test_a_reply_can_be_an_array():
    """`RPC.List` returns a list, not an object.

    This is why the type of `send_command` is not `dict | None`. All the
    `PB.*` handlers of the grill app return objects. Those handlers are in
    `fake_firmware/init.js`. Thus, when the type was first made more
    specific, we did not examine the core Mongoose services.
    """
    conn = FakeTransport()
    task = asyncio.create_task(conn.send_command("RPC.List", {}, timeout=None))
    await asyncio.sleep(0)
    cmd_id = next(iter(conn._rpc_futures))

    await conn._on_command_response({"id": cmd_id, "result": ["RPC.List", "RPC.Ping"]})

    assert await task == ["RPC.List", "RPC.Ping"]


@pytest.mark.parametrize(
    "result,want",
    [
        ({"a": 1}, {"a": 1}),
        (None, {}),
        (["RPC.List"], {}),  # A list is not the object that the caller asked for.
    ],
)
def test_as_dict_narrows_every_reply_shape(result, want):
    """Use a type guard, not `result or {}`.

    `or {}` returns a list with no change, but the type checker thinks that
    it is a dict. Because of this, nobody saw the list case.
    """
    assert as_dict(result) == want
