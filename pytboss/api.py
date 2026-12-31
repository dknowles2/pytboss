"""High-level client API for controlling PitBoss/Dansons grills."""

import asyncio
import copy
import inspect
import json
import logging
from base64 import b64encode
from collections.abc import Awaitable, Callable, Sequence
from enum import IntEnum, IntFlag
from math import ceil, floor
from time import monotonic
from typing import Any, cast

from .codec import WIFI_KEY, encode, timed_key
from .config import Config
from .dsvm import inspect_bytecode_emitted_fields
from .exceptions import RPCError, UnsupportedOperation
from .fs import FileSystem
from .grills import (
    Command,
    Grill,
    IOTDeviceStatus,
    StateDict,
    get_grill,
    iot_status_to_state_dict,
)
from .ota import OTA
from .transport import METHOD_NOT_FOUND_CODE, RPCResult, Transport, as_dict
from .wifi import WiFi

_UPTIME_TTL = 60.0
"""The number of seconds before the code reads the uptime from the grill again.

Until then, the code calculates the uptime from the last value that it read.

This time is short because the uptime goes back to zero when a grill
restarts. The `ble` and `wss` transports reconnect internally, not through
`PitBoss`. Thus, no code clears the stored uptime when a grill restarts. Until
the next read, `timed_key` uses an uptime that is too high, and the grill
refuses all commands that need a password. This value limits that problem to
one minute, but it still prevents most of the requests."""

_LOGGER = logging.getLogger("pytboss")

StateCallback = Callable[[StateDict], Awaitable[None] | None]
"""A callback function that receives updated grill state."""

DeviceStatusCallback = Callable[[IOTDeviceStatus], Awaitable[None] | None]
"""A callback function that receives updated next-generation device status."""

VDataCallback = Callable[[dict], Awaitable[None] | None]
"""A callback function that receives updated VData."""


class GriddleSetTemp(IntEnum):
    """Target griddle heat level for `set-griddle-temp`."""

    UNKNOWN = 0
    LOW = 1
    MEDIUM = 2
    HIGH = 3


class NotificationFlag(IntFlag):
    """Bitmask flags for grill notifications (`clear-notification`)."""

    NONE = 0
    GRILL_TEMPERATURE_REACHED = 1
    PROBE_1_TEMPERATURE_REACHED = 2
    PROBE_2_TEMPERATURE_REACHED = 4
    PROBE_3_TEMPERATURE_REACHED = 8
    PROBE_4_TEMPERATURE_REACHED = 16
    HIGH_TEMPERATURE_ALERT = 32
    LOW_TEMPERATURE_ALERT = 64
    READY_ALERT = 128


_ALL_NOTIFICATION_FLAGS = 0xFF
_PBL_DEFAULT_P1_TARGET_F = 50
_PBL_UNPLUGGED_TEMP = 960


def _pbl_f_to_c(temp_f: int) -> int:
    """Converts Fahrenheit to Celsius matching the Pit Boss app's PBL helper."""
    return floor((temp_f - 32) / 1.8)


def _pbl_c_to_f(temp_c: int) -> int:
    """Converts Celsius to Fahrenheit matching the Pit Boss app's PBL helper."""
    return floor((32 + ceil(temp_c * 1.8) + 4) / 5) * 5


def _require_int(value: Any, name: str) -> int:
    """Validates that `value` is an `int` (not a `bool`) and returns a plain `int`."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{name} must be an int, not {type(value).__name__}")
    return int(value)


def _to_fahrenheit(temp: int, already_fahrenheit: bool) -> int:
    """Changes a temperature in the grill's unit to the unit of the virtual data.

    The virtual data always uses Fahrenheit, in all grill units.
    """
    if already_fahrenheit:
        return temp
    return round(temp * 9 / 5 + 32)


def _from_fahrenheit(temp: float, want_fahrenheit: bool) -> int:
    """Changes a temperature from the virtual data to the grill's unit."""
    if want_fahrenheit:
        return round(temp)
    return round((temp - 32) * 5 / 9)


async def _invoke(callback: Callable[[Any], Awaitable[None] | None], arg: Any) -> None:
    """Calls a subscriber, and awaits the result if it can be awaited.

    The code examines the returned value, not the callback.
    `inspect.iscoroutinefunction` cannot identify a `functools.partial` or an
    object with an `async __call__` as async. If the code does not await
    these, their coroutine does not run, and no error occurs.
    """
    result = callback(arg)
    if inspect.isawaitable(result):
        await result


class PitBoss:
    """API to control PitBoss grills.

    This class works with all transports. The `Transport` that you give to the
    constructor sets how the class connects to the grill: Bluetooth LE, the
    Dansons WebSocket server, or HTTP on the local network.
    """

    fs: FileSystem
    """Filesystem operations."""

    config: Config
    """Configuration operations."""

    ota: OTA
    """Over-the-air firmware update operations."""

    wifi: WiFi
    """WiFi operations."""

    def __init__(
        self,
        conn: Transport,
        grill_model: str,
        password: str = "",
        control_board: str | None = None,
    ) -> None:
        """Initializes the class.

        :param conn: The transport to connect to the grill.
        :param grill_model: The grill model. The code uses it to find the
            commands that the grill accepts. The code cannot find the model
            automatically.
        :param password: The grill password.
        :param control_board: The control board of the grill. Use this for
            the few models that are sold with two board generations. If you
            know the board, give it here. The board is the prefix that the
            grill sends over Bluetooth. The two boards do not always parse
            data in the same way. If you do not give a board, the code uses
            the board that the vendor added most recently.
        """
        self.fs = FileSystem(conn)
        self.config = Config(conn)
        self.ota = OTA(conn)
        self.wifi = WiFi(conn)
        self._grill_model = grill_model
        self._control_board = control_board
        self._conn = conn
        self._conn.set_state_callback(self._on_state_received)
        self._conn.set_vdata_callback(self._on_vdata_received)
        self._password = password.encode("utf-8")
        self._lock = asyncio.Lock()  # Protects the state and the subscriber lists.
        self._callback_lock = asyncio.Lock()  # Calls subscribers one update at a time.
        self._state_callbacks: list[StateCallback] = []
        self._device_status_callbacks: list[DeviceStatusCallback] = []
        self._vdata_callbacks: list[VDataCallback] = []
        self._state = StateDict()
        self._device_status: IOTDeviceStatus | None = None
        self._pbl_last_p1_target: int = _PBL_DEFAULT_P1_TARGET_F
        self._pbl_last_p1_target_is_f: bool = True
        self._pbl_p1_target_valid: bool = False
        self._last_uptime: float | None = None
        self._last_uptime_check: float = 0.0

    @property
    def device_status(self) -> IOTDeviceStatus | None:
        """Returns a copy of the latest parsed `IOTDeviceStatus`, or `None`.

        Returns `None` before any next-generation status packet has been
        parsed, and always returns `None` for boards that do not use
        `IOTDeviceStatus` parsing.
        """
        if self._device_status is None:
            return None
        return copy.deepcopy(self._device_status)

    def is_connected(self) -> bool:
        """Returns True if the connection to the grill is open."""
        return self._conn.is_connected()

    async def start(self) -> None:
        """Prepares the API.

        You must call this method before you use the API.

        :raise pytboss.exceptions.InvalidGrill: If the grill model is not
            known, or if the model is not available with the control board
            that you gave to the constructor.
        """
        self.spec: Grill = await asyncio.to_thread(
            get_grill, self._grill_model, self._control_board
        )
        await self._conn.connect()

    async def stop(self) -> None:
        """Disconnects from the grill and stops all background connection tasks."""
        await self._conn.disconnect()

    async def subscribe_state(self, callback: StateCallback):
        """Registers a callback that gets grill state updates.

        The callback gets the same `StateDict` instance on each call. All
        subscribers share this instance. Do not change it.

        :param callback: The function that gets the updated grill state.
        """
        # TODO: Return a handle for unsubscribe.
        async with self._lock:
            self._state_callbacks.append(callback)

    async def subscribe_device_status(self, callback: DeviceStatusCallback) -> None:
        """Registers a callback that gets next-generation `IOTDeviceStatus` updates.

        This callback runs only for boards that use `IOTDeviceStatus` parsing.
        If there are many callbacks, they all get the same dict instance for
        one update. Do not change it.

        :param callback: The function that gets the updated device status.
        """
        # TODO: Return a handle for unsubscribe.
        async with self._lock:
            self._device_status_callbacks.append(callback)

    async def subscribe_vdata(self, callback: VDataCallback):
        """Registers a callback that gets VData updates.

        If there are many callbacks, they all get the same `dict` instance for
        one update. Do not change it.

        :param callback: The function that gets the updated VData.
        """
        # TODO: Return a handle for unsubscribe.
        async with self._lock:
            self._vdata_callbacks.append(callback)

    async def _on_state_received(
        self, status_payload: str | None, temperatures_payload: str | None = None
    ) -> None:
        _LOGGER.debug(
            "State received: status=%s, temperatures=%s",
            status_payload,
            temperatures_payload,
        )
        if not hasattr(self, "spec"):
            # `__init__` registers the callback, but `self.spec` is set only
            # in `start()`. A transport can connect and get data before
            # `start()`. For example, Home Assistant connects through
            # `reset_device` during discovery and calls `start()` later. The
            # code cannot parse a message that arrives before `start()`. The
            # next update arrives a few seconds after `start()` completes.
            _LOGGER.debug("Ignoring state received before start()")
            return
        if self._uses_device_status_parser():
            # Acquire `_callback_lock` before `_lock` so a concurrent pushed
            # update cannot mutate `_state` or `_device_status` while an
            # earlier update's subscribers are still running. Release `_lock`
            # before invoking callbacks so subscribers may call `get_state()`,
            # `get_device_status()`, or `subscribe_*()` without deadlocking.
            async with self._callback_lock:
                async with self._lock:
                    if (
                        self._apply_device_status_locked(
                            status_payload, temperatures_payload
                        )
                        is None
                    ):
                        _LOGGER.debug("Could not parse state payload")
                        return
                    state_callbacks = list(self._state_callbacks)
                    device_status_callbacks = list(self._device_status_callbacks)
                    device_status = (
                        copy.deepcopy(self._device_status)
                        if device_status_callbacks and self._device_status is not None
                        else None
                    )
                await self._invoke_callbacks(state_callbacks, self._state, "state")
                if device_status_callbacks and device_status is not None:
                    await self._invoke_callbacks(
                        device_status_callbacks, device_status, "device_status"
                    )
            return
        parsed_status = (
            self.spec.control_board.parse_status(status_payload)
            if status_payload
            else None
        )
        parsed_temps = (
            self.spec.control_board.parse_temperatures(temperatures_payload)
            if temperatures_payload
            else None
        )

        if not parsed_status and not parsed_temps:
            # The payload is unknown or not valid. Ignore it.
            _LOGGER.debug("Could not parse state payload")
            return

        async with self._lock:
            # Copy the subscriber list here, not in `_dispatch`, because
            # `_lock` protects the list. The copy is made before the calls
            # start. Thus, if a subscriber registers a new subscriber, the new
            # subscriber gets the next update, not this one.
            self._apply_state_update_locked(parsed_status, parsed_temps)
            callbacks = list(self._state_callbacks)
        await self._dispatch(callbacks, self._state, "state")

    def _uses_device_status_parser(self) -> bool:
        """Returns True if this grill uses next-gen `IOTDeviceStatus` parsing."""
        board = self.spec.control_board
        return (
            board._status_js_func is None
            and board._temperatures_js_func is None
            and board.has_device_status_parser
        )

    def _apply_device_status_locked(
        self,
        status_payload: str | None,
        temperatures_payload: str | None,
    ) -> StateDict | None:
        """Parses next-gen payloads into `_device_status` and merges into `_state`.

        Caller must hold `self._lock`.
        """
        board = self.spec.control_board
        current = self._device_status
        updated = False
        for payload in (status_payload, temperatures_payload):
            if not payload:
                continue
            parsed = board.parse_device_status(payload, current_status=current)
            if parsed is not None:
                current = parsed
                updated = True
        if not updated or current is None:
            return None
        self._device_status = current
        allowed = (
            inspect_bytecode_emitted_fields(board.device_status_bytecode)
            if board.device_status_bytecode
            else None
        )
        state = iot_status_to_state_dict(current, allowed_fields=allowed)
        # Replace contents in place so subscribers keep the same `StateDict`
        # instance while cleared readings (such as 960 / unplugged probes) do
        # not leave stale keys behind.
        cast(dict[str, Any], self._state).clear()
        self._state.update(state)
        return state

    def _apply_state_update_locked(
        self,
        parsed_status: StateDict | None,
        parsed_temps: StateDict | None,
    ) -> StateDict:
        """Applies board-specific state workarounds and merges into `self._state`.

        Caller must hold `self._lock`.
        """
        is_pbl = getattr(self.spec.control_board, "name", None) == "PBL"
        state = StateDict()
        if parsed_status:
            state.update(parsed_status)
            if is_pbl and parsed_status.get("moduleIsOn") is False:
                self._pbl_last_p1_target = _PBL_DEFAULT_P1_TARGET_F
                self._pbl_last_p1_target_is_f = True
                self._pbl_p1_target_valid = False
                if not parsed_temps and "p1Target" in self._state:
                    self._state["p1Target"] = None
        if parsed_temps:
            temps = parsed_temps.copy()
            if is_pbl:
                effective_module_on = (
                    parsed_status.get("moduleIsOn")
                    if parsed_status and "moduleIsOn" in parsed_status
                    else self._state.get("moduleIsOn")
                )
                if effective_module_on is False:
                    if "p1Target" in temps:
                        temps["p1Target"] = None
                else:
                    self._apply_pbl_p1_target_workaround_locked(temps)
            state.update(temps)
        self._state.update(state)
        return state

    def _apply_pbl_p1_target_workaround_locked(self, temps: StateDict) -> None:
        """Suppresses stale `p1Target` values reported by `PBL` control boards.

        Matches `DansonsGrill.decodeGrillTemperatures` in the Pit Boss app:
        `PBL` boards report a default/stale `p1Target` (initially 50F / 10C)
        even when no probe 1 target is active. A `p1Target` is accepted only
        when it changes from the last observed value and is at least `p1Temp`
        (an unplugged probe has `p1Temp is None`, treated as 960 like the app).

        Two improvements over the vendor app:
        - Tracks validity (`_pbl_p1_target_valid`) rather than caching a raw
          `realP1TargetPBL` value, so a mid-cook unit switch reports `p1Target`
          in the current message's unit instead of the old unit.
        - Tracks the last observed target in its native unit and converts only
          across unit switches, preventing non-5F-aligned Celsius targets from
          re-evaluating on every packet due to C->F->C rounding asymmetry.
        """
        p1_target = temps.get("p1Target")
        if not isinstance(p1_target, int) or isinstance(p1_target, bool):
            return
        is_fahrenheit = temps.get("isFahrenheit") is True
        if is_fahrenheit == self._pbl_last_p1_target_is_f:
            expected_last = self._pbl_last_p1_target
        elif is_fahrenheit:
            expected_last = _pbl_c_to_f(self._pbl_last_p1_target)
        else:
            expected_last = _pbl_f_to_c(self._pbl_last_p1_target)

        if p1_target != expected_last:
            self._pbl_last_p1_target = p1_target
            self._pbl_last_p1_target_is_f = is_fahrenheit
            p1_temp = temps.get("p1Temp")
            effective_p1_temp = _PBL_UNPLUGGED_TEMP if p1_temp is None else p1_temp
            self._pbl_p1_target_valid = not (p1_target < effective_p1_temp)
        elif is_fahrenheit != self._pbl_last_p1_target_is_f:
            self._pbl_last_p1_target = p1_target
            self._pbl_last_p1_target_is_f = is_fahrenheit

        if not self._pbl_p1_target_valid:
            temps["p1Target"] = None

    async def _on_vdata_received(self, payload: str | dict):
        # The payload can be a string or a dict, because the transports give
        # different types. `ble` reads virtual data from the debug log, as
        # the text that the firmware printed. `wss` gets it as part of a
        # status message that is already parsed, so it is a dict.
        vdata = json.loads(payload) if isinstance(payload, str) else payload
        if isinstance(vdata, dict) and "psw" in vdata:
            # Remove the password, as `get_virtual_data()` does, for the
            # same reason. A write with a password leaves the encoded
            # password in the virtual data on the grill. The firmware sends
            # that data back with no changes, on the BLE debug log and as
            # `data` in the WebSocket status message. If the code did not
            # remove it, all subscribers would get the password, and all code
            # that logs or stores vdata would record it. The encoding does
            # not protect the password: the key is `timed_key(uptime)`, and
            # this library can encode and decode it.
            vdata = {k: v for k, v in vdata.items() if k != "psw"}
        _LOGGER.debug("VData received: %s", vdata)
        async with self._lock:
            callbacks = list(self._vdata_callbacks)
        await self._dispatch(callbacks, vdata, "vdata")

    async def _invoke_callbacks(
        self,
        callbacks: Sequence[Callable[[Any], Awaitable[None] | None]],
        payload: Any,
        kind: str,
    ) -> None:
        """Invokes each callback with `payload`, isolating subscriber errors.

        Caller must hold `self._callback_lock` and must not hold `self._lock`.
        """
        for callback in callbacks:
            try:
                await _invoke(callback, payload)
            except Exception:
                _LOGGER.exception("Error in %s subscriber", kind)

    async def _dispatch(
        self,
        callbacks: Sequence[Callable[[Any], Awaitable[None] | None]],
        payload: Any,
        kind: str,
    ) -> None:
        """Gives one update to each subscriber that was registered for it.

        `callbacks` is a copy. The caller made it while it held `_lock`.

        The code calls this method without `_lock`. If a subscriber calls the
        API again (for example, `get_state()`, which uses the same lock), a
        deadlock would occur. `_callback_lock` makes sure that the callbacks
        for one update are all called before the callbacks for the next
        update.

        If one subscriber fails, the other subscribers must still get the
        update. Without the `try` block, the first exception stops the calls
        to all subscribers after it. The exception also goes into the
        transport code. On BLE, this causes an unhandled task traceback in the
        bleak notification handler.
        """
        # TODO: Run the callbacks at the same time.
        # TODO: Send copies of the payload, so that subscribers cannot change it.
        async with self._callback_lock:
            await self._invoke_callbacks(callbacks, payload, kind)

    async def _authenticate(self, params: dict) -> dict:
        """Returns a copy of `params` with the encoded password added.

        The code does not change the dict of the caller. `PB.SetVirtualData`
        sends all of its params to the firmware. When the code changed the
        dict directly, the encoded password went into the payload of the
        caller, and also to the grill.
        """
        if not self._password:
            return params
        psw = encode(self._password, key=timed_key(await self.get_uptime())).hex()
        return {**params, "psw": psw}

    async def _send_hex_command(self, cmd: str) -> RPCResult:
        return await self._conn.send_command(
            "PB.SendMCUCommand", await self._authenticate({"command": cmd})
        )

    def _render_command(self, slug: str, *args: Any) -> str:
        cmd = self.spec.control_board.commands[slug]
        if isinstance(cmd, Command) and self._device_status is not None:
            return cmd(*args, status=self._device_status)
        return cmd(*args)

    async def _send_command(self, slug: str, *args) -> RPCResult:
        return await self._send_hex_command(self._render_command(slug, *args))

    async def _send_optional_command(self, slug: str, *args: Any) -> RPCResult:
        if slug not in self.spec.control_board.commands:
            raise UnsupportedOperation
        return await self._send_command(slug, *args)

    async def set_grill_password(self, new_password: str) -> None:
        """Sets the grill password.

        :param new_password: The new password to set.
        """
        new_password_bytes = new_password.encode("utf-8")
        await self._conn.send_command(
            "PB.SetDevicePassword",
            await self._authenticate({"newPassword": encode(new_password_bytes).hex()}),
        )
        self._password = new_password_bytes

    def accepted_setpoints(self, fahrenheit: bool = True) -> list[int]:
        """Returns the grill temperatures that the control board accepts.

        The board ignores all values that are not in this list.

        :param fahrenheit: If True, returns the list in Fahrenheit.
        """
        increments = self.spec.temp_increments or []
        if fahrenheit:
            return list(increments)
        if celsius := self.spec.celsius_temp_increments:
            return list(celsius)
        # Do the same as the boards that change the unit in their parsing
        # code. They round down, so the grill shows 190F as 87C, not 88C.
        return [floor((v - 32) / 1.8) for v in increments]

    async def set_grill_temperature(self, temp: int) -> RPCResult:
        """Sets the target grill temperature.

        The code changes the value to the nearest value that the control board
        accepts. The value uses the current unit of the grill.

        :param temp: The target grill temperature, in the grill's unit.
        """
        fahrenheit = self._is_fahrenheit()
        if accepted := self.accepted_setpoints(fahrenheit):
            temp = min(accepted, key=lambda value: abs(value - temp))
        # Send the unit with each temperature command. On eleven boards, the
        # microcontroller (MCU) always uses Fahrenheit. The vendor's command
        # code changes a Celsius value only when the second parameter is
        # `false`. If the code sends only the value, the board reads a Celsius
        # value as Fahrenheit (100C becomes 100F). Boards with a command that
        # has one parameter ignore the second argument. Commands with a fixed
        # hex value also ignore it.
        return await self._send_command("set-temperature", temp, fahrenheit)

    async def set_probe_temperature(self, temp: int) -> RPCResult:
        """Sets the target temperature for probe 1.

        :param temp: The target probe temperature, in the grill's unit.
        :raise pytboss.exceptions.UnsupportedOperation: If you cannot set the
            target temperature of probe 1. Only 42 of 137 models have this
            command. Before, on the other models, this method raised a
            `KeyError`, but the method for probe 2 raised the documented
            error.
        """
        return await self._send_optional_command(
            "set-probe-1-temperature", temp, self._is_fahrenheit()
        )

    async def set_probe_2_temperature(self, temp: int) -> RPCResult:
        """Sets the target temperature for probe 2.

        :param temp: The target probe temperature, in the grill's unit.
        :raise pytboss.exceptions.UnsupportedOperation: If you cannot set the
            target temperature of probe 2.
        """
        return await self._send_optional_command(
            "set-probe-2-temperature", temp, self._is_fahrenheit()
        )

    def probe_target_command(self, probe_number: int) -> str | None:
        """Returns the board command that sets the target of this probe.

        Returns None if the board has no command for this probe.

        Most boards have commands only for probe 1 or probes 1 and 2; newer
        four-probe boards such as `PBF` also define commands for probes 3 and 4.
        The board sets which method a probe uses, so the caller does not have
        to find it.
        """
        command = f"set-probe-{probe_number}-temperature"
        if command in self.spec.control_board.commands:
            return command
        return None

    async def set_probe_target(self, probe_number: int, temp: int) -> None:
        """Sets the target temperature for a probe.

        If the board has a command for the probe, the code uses it. If not,
        the code writes the target to the virtual data of the grill. The
        vendor's app does the same. The grill uses only the control probe. A
        target in the virtual data is only information for the user. The
        board does not use it.

        :param probe_number: The probe number. The first probe is 1.
        :param temp: The target probe temperature, in the grill's unit.
        :raise pytboss.exceptions.UnsupportedOperation: If the grill is off.
            The firmware refuses virtual data writes when `moduleIsOn` is
            false. It also clears the virtual data when the grill turns off.
        """
        if self.probe_target_command(probe_number) is not None:
            await self._send_command(
                f"set-probe-{probe_number}-temperature", temp, self._is_fahrenheit()
            )
            return
        if not self._state.get("moduleIsOn"):
            raise UnsupportedOperation(
                "Virtual data cannot be written while the grill is off"
            )
        # The firmware replaces all of the virtual data with the payload.
        # Thus, the code must send back all the current data, or it is lost.
        data = await self.get_virtual_data()
        data[f"p{probe_number}T"] = _to_fahrenheit(temp, self._is_fahrenheit())
        await self.set_virtual_data(data)

    async def get_probe_targets(self) -> dict[int, int]:
        """Returns the target temperature of each probe.

        The values use the grill's unit. If the board sends a target, the code
        uses it, not the value in the virtual data. All models send
        `p1Target`, and 26 models send `p2Target`. The board uses these
        values.

        If a probe has no target, the probe is not in the result. Its value is
        not `None`.

        On a grill that uses Celsius, a target from the board can be one
        degree less than the value that you set. For example, you set 63 and
        read 62. This is correct. It is not a rounding error. The board keeps
        the value in Fahrenheit, in all panel units. The vendor's status code
        changes it back with `floor((F - 32) / 1.8)`. pytboss runs that code
        with no changes, so the value is the same as the value in the vendor's
        app. 46 of the 116 Celsius targets from 5 to 120 are one degree low.

        We cannot fix this. The set command sends the number to the board with
        no change. The payload is the same in the two units, so the firmware
        changes the unit, not this library. If we changed the decode, our
        value would not agree with the vendor's value for the same message.

        The virtual data does not have this problem. `_to_fahrenheit` and
        `_from_fahrenheit` both round to the nearest value. Thus, when you
        write a value and read it back, it does not change. Probes 3 and 4
        do not change on any model. Probes 1 and 2 can change on all models
        where the board sends them.
        """
        fahrenheit = self._is_fahrenheit()
        targets: dict[int, int] = {}
        if self._state.get("moduleIsOn"):
            data = await self.get_virtual_data()
            for probe_number in range(1, (self.spec.meat_probes or 0) + 1):
                raw = data.get(f"p{probe_number}T")
                if isinstance(raw, (int, float)):
                    targets[probe_number] = _from_fahrenheit(raw, fahrenheit)
        for probe_number in range(1, (self.spec.meat_probes or 0) + 1):
            reported = self._state.get(f"p{probe_number}Target")
            if isinstance(reported, (int, float)):
                targets[probe_number] = int(reported)
        return targets

    def _is_fahrenheit(self) -> bool:
        """Returns True if the grill currently uses Fahrenheit."""
        return self._state.get("isFahrenheit", True) is not False

    async def reboot(self) -> None:
        """Reboots the WiFi module.

        Use this when the module stops responding. The module closes its
        connections and starts again. The grill continues to operate. The
        board does not send a response, because it reboots before it can
        reply.
        """
        await self._conn.send_command_without_answer("Sys.Reboot", {})

    async def request_fast_updates(self) -> None:
        """Tells the grill to send its status to the cloud more often, for 5 minutes.

        The RPC name is `PB.WiFiAwakeWDT`, but it does not keep the WiFi
        module awake. Each second, the firmware decreases `wsWDT` by one. When
        the send timer expires, the firmware sets it again:

        * To `wsFastInterval` (default 5 seconds) if `wsWDT > 0`.
        * To `wsSlowInterval` (default 60 seconds) if not.

        You can change the two intervals with `PB.SetWiFiUpdateFrequency`.
        This call sets `wsWDT` to 300 and sets the send timer to zero. Thus,
        the grill sends its status immediately, and then each 5 seconds for
        five minutes. If you call it again, the five minutes start again.

        This call has an effect only in these conditions:

        * **Only on the cloud WebSocket.** The firmware sends the status with
          `WS.send(wsConn, ...)`. A Bluetooth or local connection does not
          change.
        * **Only when the grill is on**, or was on one second before. The
          firmware sends only if `lastWasOn || moduleIsOn`. When the grill is
          off, the timer changes to the fast interval, but the firmware sends
          nothing.

        Use this for a client that reads the grill through the Dansons server
        while a user looks at it. For other clients, it does nothing.

        Returns nothing. The firmware handler ends with `return null`, so
        there is no result.
        """
        await self._conn.send_command("PB.WiFiAwakeWDT", await self._authenticate({}))

    async def set_temperature_unit(self, fahrenheit: bool) -> RPCResult:
        """Changes the temperature unit of the grill.

        This is a setting on the grill. The grill panel shows it, and the
        grill uses it for the values that it sends. It is not only a display
        setting.

        :param fahrenheit: If True, the grill uses Fahrenheit.
        """
        return await self._send_command(
            "set-fahrenheit" if fahrenheit else "set-celsius"
        )

    async def turn_light_on(self) -> RPCResult:
        """Turns the light on if the grill has a light."""
        if not self.spec.has_lights:
            return {}
        return await self._send_command("turn-light-on")

    async def turn_light_off(self) -> RPCResult:
        """Turns the light off if the grill has a light."""
        if not self.spec.has_lights:
            return {}
        return await self._send_command("turn-light-off")

    async def turn_grill_on(self) -> RPCResult:
        """Starts the grill.

        **This starts a fire. Possibly, nobody is near the grill.** The board
        accepts this command in all grill states. Thus, code that uses this
        method must decide if it is safe to start the grill. This library
        only sends the command.

        If the control board defines a named ``turn-on`` command, this method
        uses it. Otherwise, it sends the raw MCU command ``FE0101FF`` (historical
        models in ``grills.json`` define ``turn-off`` but no ``turn-on`` slug).

        The model data contains these commands:

        ==================  ==========  ===========
        slug                command     models
        ==================  ==========  ===========
        ``turn-off``        FE0102FF    137
        ``turn-light-on``   FE0201FF    132
        ``turn-light-off``  FE0200FF    121
        ``turn-light-off``  FE0202FF     11
        fallback            FE0101FF      0
        ==================  ==========  ===========

        The third byte is the subsystem: 01 is power, and 02 is the light.
        The fourth byte is `01` in all commands that mean "on". For "off", the
        fourth byte is `02` or `00`, as the board sets. Thus, it is not the
        same flag on all boards. But `01` is the only value that means "on".
        Also, no board uses `FE0101FF` for a different command.

        This command works on a PB1600PS1 and on a PBV4PS2. These tests are
        better proof than the byte pattern.
        """
        if "turn-on" in self.spec.control_board.commands:
            return await self._send_command("turn-on")
        return await self._send_hex_command("FE0101FF")

    async def turn_grill_off(self) -> RPCResult:
        """Turns the grill off."""
        return await self._send_command("turn-off")

    async def set_fan_speed(self, speed: int) -> RPCResult:
        """Sets the target fan speed (0-100) for grills that support fan mode.

        :param speed: Target fan speed percentage in `0..100`.
        :raise TypeError: If `speed` is not an `int` (or is a `bool`).
        :raise ValueError: If `speed` is outside `0..100`.
        :raise pytboss.exceptions.UnsupportedOperation: If the board has no
            `set-fan-speed` command.
        """
        speed = _require_int(speed, "speed")
        if not 0 <= speed <= 100:
            raise ValueError(f"speed must be between 0 and 100, got {speed}")
        return await self._send_optional_command("set-fan-speed", speed)

    async def set_griddle_temperature(self, level: GriddleSetTemp | int) -> RPCResult:
        """Sets the griddle heat level for grills that support griddle mode.

        :param level: Target griddle level (`GriddleSetTemp.LOW`, `MEDIUM`, or
            `HIGH`, i.e. `1..3`). `GriddleSetTemp.UNKNOWN` (`0`) is rejected.
        :raise TypeError: If `level` is not a `GriddleSetTemp` or `int` (or is
            a `bool`).
        :raise ValueError: If `level` is not in `1..3`.
        :raise pytboss.exceptions.UnsupportedOperation: If the board has no
            `set-griddle-temp` command.
        """
        raw_level = _require_int(level, "level")
        if raw_level not in (
            GriddleSetTemp.LOW,
            GriddleSetTemp.MEDIUM,
            GriddleSetTemp.HIGH,
        ):
            raise ValueError(
                f"level must be LOW (1), MEDIUM (2), or HIGH (3), got {raw_level}"
            )
        return await self._send_optional_command("set-griddle-temp", raw_level)

    async def set_high_temp_alert(self, temp: int) -> RPCResult:
        """Sets the high-temperature alert threshold in the grill's current unit.

        :param temp: Non-negative alert temperature in the grill's current unit.
        :raise TypeError: If `temp` is not an `int` (or is a `bool`).
        :raise ValueError: If `temp` is negative.
        :raise pytboss.exceptions.UnsupportedOperation: If the board has no
            `set-high-temp-alert` command.
        """
        temp = _require_int(temp, "temp")
        if temp < 0:
            raise ValueError(f"temp must be non-negative, got {temp}")
        return await self._send_optional_command(
            "set-high-temp-alert", temp, self._is_fahrenheit()
        )

    async def set_low_temp_alert(self, temp: int) -> RPCResult:
        """Sets the low-temperature alert threshold in the grill's current unit.

        :param temp: Non-negative alert temperature in the grill's current unit.
        :raise TypeError: If `temp` is not an `int` (or is a `bool`).
        :raise ValueError: If `temp` is negative.
        :raise pytboss.exceptions.UnsupportedOperation: If the board has no
            `set-low-temp-alert` command.
        """
        temp = _require_int(temp, "temp")
        if temp < 0:
            raise ValueError(f"temp must be non-negative, got {temp}")
        return await self._send_optional_command(
            "set-low-temp-alert", temp, self._is_fahrenheit()
        )

    async def clear_notification(
        self, notification: NotificationFlag | int, *, reset: bool = False
    ) -> RPCResult:
        """Clears or resets an active grill notification.

        :param notification: Non-empty `NotificationFlag` bitmask (`1..0xFF`).
        :param reset: If True, resets the notification; if False, dismisses it.
            On boards whose vendor command re-sends the current probe setpoint
            to dismiss a probe notification, calling with `reset=False` before
            any status packet has arrived (or without an active setpoint) falls
            back to resetting the probe setpoint to 0.
        :raise TypeError: If `notification` is not a `NotificationFlag` or `int`
            (or is a `bool`), or if `reset` is not a `bool`.
        :raise ValueError: If `notification` is 0, negative, or sets unknown
            bits outside `0xFF`.
        :raise pytboss.exceptions.UnsupportedOperation: If the board has no
            `clear-notification` command, or does not support clearing the
            requested notification flag(s).
        """
        mask = _require_int(notification, "notification")
        if mask <= 0 or (mask & ~_ALL_NOTIFICATION_FLAGS):
            raise ValueError(
                f"notification must be a non-empty bitmask within 0x01..0xFF, got {mask}"
            )
        if not isinstance(reset, bool):
            raise TypeError(f"reset must be a bool, not {type(reset).__name__}")
        if "clear-notification" not in self.spec.control_board.commands:
            raise UnsupportedOperation
        hex_cmd = self._render_command("clear-notification", mask, reset)
        if not hex_cmd or not hex_cmd.strip():
            raise UnsupportedOperation
        return await self._send_hex_command(hex_cmd)

    async def turn_primer_motor_on(self) -> RPCResult:
        """Turns the primer motor on.

        :raise pytboss.exceptions.UnsupportedOperation: If the board has no
            primer motor command (26 of 137 models).
        """
        return await self._send_optional_command("turn-primer-motor-on")

    async def turn_primer_motor_off(self) -> RPCResult:
        """Turns the primer motor off.

        :raise pytboss.exceptions.UnsupportedOperation: If the board has no
            primer motor command (26 of 137 models).
        """
        return await self._send_optional_command("turn-primer-motor-off")

    async def get_state(self) -> StateDict:
        """Sends an RPC to the grill and returns the current grill state.

        This method always asks the grill. It does not return the stored
        state, as `subscribe_state()` does. But the reply updates the stored
        state. Thus, the stored state is correct also on a connection that
        only sends requests.
        """
        resp = as_dict(
            await self._conn.send_command("PB.GetState", await self._authenticate({}))
        )
        # The two messages can be missing or empty, so do not use `resp[...]`.
        # When the firmware sends a command to the MCU, it clears the two
        # messages immediately::
        #
        #     function sendMCUCommand(pCommand) {
        #       lastStatus.sc_11 = "";
        #       lastStatus.sc_12 = "";
        #
        # The firmware sets them again from the next reply. Thus, a request
        # in that time gets empty strings, not an error.
        sc_11 = resp.get("sc_11")
        sc_12 = resp.get("sc_12")
        if self._uses_device_status_parser():
            async with self._lock:
                state = self._apply_device_status_locked(sc_11, sc_12)
            return state if state is not None else StateDict()
        parsed_status = self.spec.control_board.parse_status(sc_11) if sc_11 else None
        parsed_temps = (
            self.spec.control_board.parse_temperatures(sc_12) if sc_12 else None
        )
        if not parsed_status and not parsed_temps:
            return StateDict()
        async with self._lock:
            return self._apply_state_update_locked(parsed_status, parsed_temps)

    async def get_device_status(self) -> IOTDeviceStatus | None:
        """Sends an RPC to the grill and returns the parsed `IOTDeviceStatus`.

        This method asks the grill for fresh state via `PB.GetState`, updates
        both `device_status` and the stored `StateDict`, and returns a copy of
        the parsed `IOTDeviceStatus`. Like `get_state()`, it does not invoke
        `subscribe_state()` or `subscribe_device_status()` callbacks.

        Returns `None` if this control board does not use `IOTDeviceStatus`
        parsing, or if the grill returned no parseable payload.
        """
        if not self._uses_device_status_parser():
            return None
        resp = as_dict(
            await self._conn.send_command("PB.GetState", await self._authenticate({}))
        )
        sc_11 = resp.get("sc_11")
        sc_12 = resp.get("sc_12")
        async with self._lock:
            if self._apply_device_status_locked(sc_11, sc_12) is None:
                return None
            if self._device_status is None:
                return None
            return copy.deepcopy(self._device_status)

    async def get_firmware_version(self) -> dict:
        """Returns the firmware version installed on the grill."""
        # The handler returns an object in all vendor firmware. Thus,
        # `as_dict` returns an empty dict only when the request failed.
        return as_dict(await self._conn.send_command("PB.GetFirmwareVersion", {}))

    async def set_mcu_update_timer(self, frequency=2) -> RPCResult:
        """Sets the interval (in seconds) at which the MCU sends status updates.

        :meta private:
        """
        return await self._conn.send_command(
            "PB.SetMCU_UpdateFrequency", {"frequency": frequency}
        )

    async def set_wifi_update_frequency(self, fast=5, slow=60) -> RPCResult:
        """Sets the interval (in seconds) at which the device sends WiFi status updates.

        The method name is `WiFi`, not `Wifi`. RPC names must be an exact
        match. All firmware versions use a capital F in this name.

        :meta private:
        """
        return await self._conn.send_command(
            "PB.SetWiFiUpdateFrequency",
            await self._authenticate({"slow": slow, "fast": fast}),
        )

    async def set_virtual_data(self, data: dict) -> RPCResult:
        """Writes virtual data to the device. The data can be any dict.

        :meta private:
        """
        return await self._conn.send_command(
            "PB.SetVirtualData", await self._authenticate(data)
        )

    async def get_virtual_data(self) -> dict:
        """Reads the virtual data that `set_virtual_data()` wrote.

        The code removes `psw`. The firmware keeps the params of the last
        write with no changes. Thus, after a write with a password, the
        encoded password stays in the virtual data. Without this step, the
        code would return the password as if it were data.

        The firmware does not remove it, so this step is necessary. Firmware
        0.6.0 tries to remove it, but it removes the wrong key: it clears
        `vData.pws`, but `checkPassword` reads `params.psw`. The eight older
        mJS versions do not try to remove it. `_on_vdata_received` also
        removes it from the updates that the grill sends.

        :meta private:
        """
        data = await self._conn.send_command(
            "PB.GetVirtualData", await self._authenticate({})
        )
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if k != "psw"}
        return {}

    async def get_uptime(self) -> float:
        """Returns the uptime of the device, in seconds.

        The code reads the uptime one time. After that, it calculates the
        uptime from the clock, because the uptime increases at the same rate.
        The code reads the uptime again each `_UPTIME_TTL` seconds. Thus, if
        the grill restarts, the calculated value is incorrect only for a
        short time.

        :meta private:
        """
        now = monotonic()
        if self._last_uptime is None or now - self._last_uptime_check > _UPTIME_TTL:
            result = as_dict(await self._conn.send_command("PB.GetTime", {}))
            uptime = result.get("time")
            if not isinstance(uptime, (int, float)):
                # Do not keep this value. A stored incorrect value is worse
                # than no value. `timed_key` would use the incorrect uptime
                # until `_UPTIME_TTL` expires. Thus, one bad reply would cause
                # one minute of refused commands on a grill with a password.
                _LOGGER.debug("No uptime in the reply: %s", result)
                if self._last_uptime is None:
                    return 0.0
                return self._last_uptime + (now - self._last_uptime_check)
            self._last_uptime = float(uptime)
            # Use the time from before the request, on purpose. The grill
            # read its uptime later, when it got the request. Thus, the
            # calculated uptime is always a little more than the grill's
            # uptime (by the time of one request). The firmware accepts only
            # an error in this direction. checkPassword accepts a key from
            # its current 10-second period or the next period (x or x + 1,
            # never x - 1). Thus, it accepts a client that is ahead, but
            # refuses a client that is behind. The time after the reply looks
            # more accurate, but it is not. It puts the client behind. Then,
            # on a slow connection, the grill can refuse commands with
            # Unauthorized errors near the end of a period.
            self._last_uptime_check = now
            return self._last_uptime
        return self._last_uptime + (now - self._last_uptime_check)

    async def ping(self, timeout: float | None = None) -> RPCResult:
        """Pings the device.

        :param timeout: The time (in seconds) after which the RPC stops.
        """
        return await self._conn.send_command("RPC.Ping", {}, timeout=timeout)

    async def list_rpcs(self) -> list[str]:
        """Returns the RPC methods that this grill accepts.

        Different grills accept different methods. Use this method to find
        them. You cannot know them from the model or the firmware version. A
        PB1600PS1 with firmware 0.5.7 has 56 methods. This list also shows
        if `PBL.GetLoaderVersion` and the `Wifi.*` calls are available.

        Firmware version `16.x` (on the PBC2, PBD, PBE, PBL2 and PBT boards)
        uses `RPC.ListEx` instead of `RPC.List`. When `RPC.List` returns
        `METHOD_NOT_FOUND_CODE` (404), this method automatically falls back
        to `RPC.ListEx`.
        """
        try:
            result = await self._conn.send_command("RPC.List", {})
        except RPCError as ex:
            if ex.code != METHOD_NOT_FOUND_CODE:
                raise
            result = await self._conn.send_command("RPC.ListEx", {})
        return result if isinstance(result, list) else []

    async def get_loader_version(self) -> str | None:
        """Returns the version of the loader application.

        This is the `PitBoss Loader`, which contains the grill application.
        Its version is different from the firmware version that
        `get_firmware_version()` returns. For example, a grill with firmware
        0.5.7 returns `0.2.2` here.

        Returns `None` if the grill does not have `PBL.GetLoaderVersion`.
        """
        try:
            result = await self._conn.send_command("PBL.GetLoaderVersion", {})
        except RPCError as ex:
            if ex.code == METHOD_NOT_FOUND_CODE:
                # Return None, as the docstring says. Before this fix, a
                # grill without the loader RPC raised an error.
                return None
            raise
        if isinstance(result, dict):
            return result.get("loaderVersion")
        return None

    async def start_wifi_scan(self) -> dict:
        """Tells the loader to start a scan for WiFi networks.

        Returns `{"scanning": bool, "results": list | None}` immediately. It
        does not wait for the scan. If a scan is already in progress, the
        loader does not change it, and returns its state. Thus, if you call
        this two times, the scan does not start again.

        The loader handles this request, not the grill application. The
        loader does not check the password. Use `scan_wifi_networks()`,
        unless you want to request the status yourself.
        `get_wifi_scan_status()` returns the results only one time.
        """
        return as_dict(await self._conn.send_command("PBL.StartWifiScan", {}))

    async def get_wifi_scan_status(self) -> dict:
        """Returns the state of the scan that `start_wifi_scan()` started.

        **When you read the results, the loader deletes them.** Thus, the
        next call returns `None` again, but the scan is complete. The caller
        has the only copy of the results.

        While the scan runs, this returns `{"scanning": True, "results":
        None}`. Then it returns `{"scanning": False, "results": [...]}` one
        time only.

        Each entry has `ssid`, `bssid`, `authMode`, `channel` and `rssi`. The
        name is `authMode` because the loader uses the Mongoose JS function
        `Wifi.scan()`. `PitBoss.wifi.scan()` uses the `Wifi.Scan` RPC, which
        gives the same field with the name `auth`. The grill and networks are
        the same, but the field names are different.
        """
        return as_dict(await self._conn.send_command("PBL.GetWifiScanStatus", {}))

    async def scan_wifi_networks(
        self, *, timeout: float = 15.0, poll_interval: float = 1.0
    ) -> list[dict]:
        """Runs a loader scan until it is complete, and returns the networks.

        This method does the two calls for you. Thus, the one read of
        `get_wifi_scan_status()` (which deletes the results) occurs here, not
        in each caller.

        Returns an empty list in these conditions: the scan finds no
        networks, the grill has no loader, or `timeout` expires. The reply is
        the same in all three conditions, so this method cannot tell them
        apart.

        :param timeout: The number of seconds to request the status before
            the method stops.
        :param poll_interval: The number of seconds between requests.
        """
        try:
            await self.start_wifi_scan()
        except RPCError as ex:
            if ex.code == METHOD_NOT_FOUND_CODE:
                # There is no loader. Return an empty list, as documented,
                # not an error. Only the first call needs this check. If the
                # grill accepts the start request, it also accepts the
                # status requests.
                return []
            raise
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            await asyncio.sleep(poll_interval)
            status = await self.get_wifi_scan_status()
            results = status.get("results")
            if isinstance(results, list):
                return results
            if not status.get("scanning"):
                # The scan is not running and there are no results. The scan
                # did not start, or a different caller already read the
                # results.
                return []
        return []

    async def rename_device(self, name: str) -> str:
        """Changes the name of the grill, and returns its new device ID.

        You can set only the part after the first `-`. The firmware keeps all
        the text up to and including the first `-`, and adds `name` after it.
        For example, if a grill with the ID `PBL-1234` gets the name `Patio`,
        its new ID is `PBL-Patio`. This method returns the full ID, not
        `name`.

        The firmware refuses an empty name, or a name that starts or ends
        with a space, with an `Invalid parameters` error. It does not remove
        the spaces. It accepts all other names.

        This is not only a display change. Other systems use the device ID to
        identify the grill, and this method changes the ID. You must update
        all places that keep the old ID.

        :param name: The new name of the grill.
        :raise pytboss.exceptions.RPCError: If the firmware refuses the name.
        """
        result = as_dict(
            await self._conn.send_command(
                "PB.RenameDevice", await self._authenticate({"name": name})
            )
        )
        return result.get("newName", "")

    async def set_wifi_credentials(self, ssid: str, password: str) -> RPCResult:
        """Connects the grill to a WiFi network.

        The code encodes the password before it sends it. It uses the same
        encoding as the grill password, but with a different key. This is the
        only difference from `Config.set_wifi_credentials()`. That method
        changes the same `wifi.sta` settings through the Mongoose config
        service, and sends the password as plain text in the RPC payload.

        The two methods do not save the change. The firmware changes the
        config, but does not save it. To keep the change after a reboot, call
        `Config.save_config()`.

        Be careful. If the SSID or password is incorrect, the grill cannot
        connect to the network. Then you must use the grill panel to fix it.

        :param ssid: The network to connect to.
        :param password: The password of the network.
        """
        return await self._conn.send_command(
            "PB.SetWifiCredentials",
            await self._authenticate(
                {
                    "ssid": ssid,
                    "pass": encode(password.encode("utf-8"), key=WIFI_KEY).hex(),
                }
            ),
        )

    async def debug_pstate(self) -> str:
        """Returns the pairing state that the cloud last set on this grill.

        The grill does not use this value. Only a `setPState` message from the
        cloud connection writes it. The grill never writes it. The grill sends
        it back in each status update and here. Thus, it shows the last value
        from the vendor's service. It is empty on a grill that was never
        paired, and on a grill that uses only Bluetooth or the local
        transport, because nothing writes it there.

        Use it only to find problems. This library does not use it.
        """
        result = as_dict(
            await self._conn.send_command(
                "PB.DebugPState", await self._authenticate({})
            )
        )
        return result.get("pState", "")

    async def show_reset_password_code(self, time: int = 15) -> RPCResult:
        """Displays a temporary password-reset code on the grill screen.

        Does not require the current password.

        :param time: Duration in seconds to show the reset code (default 15).
        :raise TypeError: If `time` is not an `int` (or is a `bool`).
        :raise ValueError: If `time` is not positive.
        """
        seconds = _require_int(time, "time")
        if seconds <= 0:
            raise ValueError(f"time must be positive, got {seconds}")
        return await self._conn.send_command(
            "PB.ShowResetPasswordCode", {"time": seconds}
        )

    async def do_reset_password(self, code: str) -> RPCResult:
        """Resets the grill password using the code shown on the grill screen.

        Does not require the current password. Clears the stored password on
        this client if the RPC succeeds without raising.

        :param code: Non-empty reset code displayed on the grill.
        :raise TypeError: If `code` is not a `str`.
        :raise ValueError: If `code` is empty or whitespace-only.
        """
        if not isinstance(code, str):
            raise TypeError(f"code must be a str, not {type(code).__name__}")
        if not code.strip():
            raise ValueError("code must not be empty")
        result = await self._conn.send_command("PB.DoResetPassword", {"code": code})
        self._password = b""
        return result

    async def query_mcu_firmware_version(self) -> dict:
        """Queries the controller MCU firmware version (`PB.QueryMCUFirmwareVersion`).

        Authenticates with the grill password when set. Returns an empty dict
        if the device returns no result payload.
        """
        return as_dict(
            await self._conn.send_command(
                "PB.QueryMCUFirmwareVersion", await self._authenticate({})
            )
        )

    async def load_mcu_firmware(
        self,
        base_url: str,
        ota_file: str,
        cert_file: str,
        sign_r: str,
        sign_s: str,
    ) -> RPCResult:
        """Starts an MCU controller firmware download (`PB.LoadMCUFirmware`).

        Authenticates with the grill password when set. **Warning:** Flashing
        an incompatible MCU firmware image can brick the controller board.

        Note: parameter casing (`baseUrl`, `otaFile`, `certFile`, `sign_r`,
        `sign_s`) matches the Pit Boss Android app (`v2.11.15`) verbatim; this
        differs from `PBL.LoadFirmware`, which uses lowercase `baseurl`.

        :param base_url: Base URL hosting the MCU firmware artifacts.
        :param ota_file: MCU firmware filename relative to `base_url`.
        :param cert_file: Certificate filename relative to `base_url`.
        :param sign_r: ECDSA signature `r` component.
        :param sign_s: ECDSA signature `s` component.
        """
        return await self._conn.send_command(
            "PB.LoadMCUFirmware",
            await self._authenticate(
                {
                    "baseUrl": base_url,
                    "otaFile": ota_file,
                    "certFile": cert_file,
                    "sign_r": sign_r,
                    "sign_s": sign_s,
                }
            ),
        )

    async def get_mcu_firmware_status(self) -> dict:
        """Returns the status of an MCU firmware update (`PB.LoadMCUFirmwareStatus`).

        Authenticates with the grill password when set.
        """
        return as_dict(
            await self._conn.send_command(
                "PB.LoadMCUFirmwareStatus", await self._authenticate({})
            )
        )

    async def abort_mcu_update(self) -> RPCResult:
        """Aborts an in-progress MCU firmware update (`PB.AbortMCUUpdate`).

        Authenticates with the grill password when set.
        """
        return await self._conn.send_command(
            "PB.AbortMCUUpdate", await self._authenticate({})
        )

    async def copy_file(self, src: str, dst: str) -> RPCResult:
        """Copies a file on the grill filesystem via the loader (`PBL.CopyFile`).

        Handled by the loader (does not require the grill password).

        :param src: Source path on the grill filesystem.
        :param dst: Destination path on the grill filesystem.
        """
        return await self._conn.send_command("PBL.CopyFile", {"src": src, "dst": dst})

    async def load_firmware(self, base_url: str, filename: str) -> RPCResult:
        """Starts a loader-managed firmware download (`PBL.LoadFirmware`).

        Handled by the loader (does not require the grill password). **Warning:**
        Flashing an invalid firmware image can leave the grill unresponsive.
        Uses lowercase `baseurl` to match the Pit Boss Android app (`v2.11.15`).

        :param base_url: Base URL hosting the firmware file.
        :param filename: Firmware filename relative to `base_url`.
        """
        return await self._conn.send_command(
            "PBL.LoadFirmware", {"baseurl": base_url, "filename": filename}
        )

    async def get_load_firmware_status(self) -> dict:
        """Returns the status of a loader firmware download (`PBL.LoadFirmwareStatus`).

        Handled by the loader (does not require the grill password).
        """
        return as_dict(await self._conn.send_command("PBL.LoadFirmwareStatus", {}))

    async def get_device_certificate_hash(self) -> str | None:
        """Returns the hash of the installed WebSocket TLS certificate, or `None`.

        Authenticates with the grill password when set. Returns `None` if the
        device reports no hash or an empty string.
        """
        result = as_dict(
            await self._conn.send_command(
                "PB.GetDeviceCertificateHash", await self._authenticate({})
            )
        )
        cert_hash = result.get("hash")
        return cert_hash if isinstance(cert_hash, str) and cert_hash else None

    async def set_device_certificate(
        self, data: str | bytes, *, chunk_size: int = 512
    ) -> None:
        """Uploads a WebSocket TLS certificate in base64-encoded chunks.

        Authenticates each chunk with the grill password when set. The first
        chunk is written with `append=False` and subsequent chunks with
        `append=True`. **Note:** Uploads are not atomic; a failure after the
        first chunk leaves the certificate on the device truncated.

        :param data: Non-empty PEM certificate text (UTF-8 encoded) or raw bytes.
        :param chunk_size: Positive raw byte chunk size per
            `PB.SetDeviceCertificate` call (default `512`).
        :raise TypeError: If `data` is not `str | bytes` or `chunk_size` is not
            an `int` (or is a `bool`).
        :raise ValueError: If `data` is empty or `chunk_size` is not positive.
        """
        size = _require_int(chunk_size, "chunk_size")
        if size <= 0:
            raise ValueError(f"chunk_size must be positive, got {size}")
        if isinstance(data, str):
            raw = data.encode("utf-8")
        elif isinstance(data, bytes):
            raw = data
        else:
            raise TypeError(f"data must be str or bytes, not {type(data).__name__}")
        if not raw:
            raise ValueError("data must not be empty")
        for offset in range(0, len(raw), size):
            chunk = raw[offset : offset + size]
            await self._conn.send_command(
                "PB.SetDeviceCertificate",
                await self._authenticate(
                    {
                        "data": b64encode(chunk).decode("ascii"),
                        "append": offset > 0,
                    }
                ),
            )
