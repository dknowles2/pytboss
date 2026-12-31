import asyncio
import json
from base64 import b64decode
from collections.abc import Generator
from itertools import count
from typing import Any, ClassVar
from unittest import mock
from unittest.mock import AsyncMock, Mock

import pytest
from freezegun import freeze_time

from pytboss import api, grills
from pytboss.codec import WIFI_KEY, decode, timed_key
from pytboss.exceptions import (
    InvalidGrill,
    RPCError,
    Unauthorized,
    UnsupportedOperation,
)
from pytboss.transport import Transport

STATE_HEX = (
    "FE 0B 01 06 05 01 09 01 01 09 02 09 06 00 09 06 00 02 02 00 02 02 "
    "05 01 01 00 00 00 00 00 00 00 00 00 01 01 01 00 01 01 04 0C 3B 1F"
).replace(" ", "")
STATE_DICT = {
    "moduleIsOn": True,
    "err1": False,
    "err2": False,
    "err3": False,
    "highTempErr": False,
    "fanErr": False,
    "hotErr": False,
    "motorErr": False,
    "noPellets": False,
    "erL": False,
    "fanState": True,
    "hotState": True,
    "motorState": True,
    "lightState": False,
    "primeState": True,
    "recipeStep": 4,
    "recipeTime": 46771,
}
TEMPS_HEX = (
    "FE 0C 01 07 00 01 05 00 01 06 05 09 06 00 09 06 00 02 02 00 02 02 05 02 02 00 01"
).replace(" ", "")
TEMPS_DICT = {
    "p1Target": 170,
    "p1Temp": 150,
    "p2Temp": 165,
    "p3Temp": None,
    "p4Temp": None,
    "smokerActTemp": 220,
    "grillSetTemp": 225,
    "grillTemp": 220,
    "isFahrenheit": True,
}


class FakeTransport(Transport):
    """Fake implementation of a transport protocol."""

    def __init__(self, password: str = ""):
        self.virtual_data: dict = {}
        self.fast_updates_requested = False
        self.wifi_update_frequency: dict | None = None
        super().__init__()
        self.last_mcu_command: str | None = None
        self.device_id = "PBL-1234"
        self.wifi_credentials: dict | None = None
        self.pstate = ""
        self.wifi_scan_polls_until_done = 1
        self._wifi_scan: dict = {"scanning": False, "results": None}
        self._wifi_scan_polls = 0
        self.password = password
        self._clock = count(1.0)
        self._is_connected = False

    async def connect(self) -> None:
        self._is_connected = True

    async def disconnect(self) -> None:
        self._is_connected = False

    def is_connected(self) -> bool:
        return self._is_connected

    async def send_state(self, state: str | None) -> None:
        if self._state_callback:
            await self._state_callback(state)

    async def send_temps(self, temps: str | None) -> None:
        if self._state_callback:
            await self._state_callback(None, temps)

    async def _send_prepared_command(self, cmd: dict) -> None:
        _ = json.dumps(cmd)  # Make sure that the cmd can be encoded as JSON.
        dispatch = {
            "PB.GetTime": self._get_time,
            "PB.GetVirtualData": self._get_virtual_data,
            "PB.WiFiAwakeWDT": self._wifi_awake_wdt,
            # Registered with the name that the firmware uses (`WiFi`, not
            # `Wifi`). Thus, an incorrect name goes to the unknown method
            # code, and the fake does not accept it.
            "PB.SetWiFiUpdateFrequency": self._set_wifi_update_frequency,
            "PB.SetVirtualData": self._set_virtual_data,
            "PB.SetDevicePassword": self._set_password,
            "PB.SendMCUCommand": self._send_mcu_command,
            "PB.GetState": self._get_state,
            "RPC.List": self._list_rpcs,
            "PBL.GetLoaderVersion": self._get_loader_version,
            "PB.RenameDevice": self._rename_device,
            "PB.SetWifiCredentials": self._set_wifi_credentials,
            "PB.DebugPState": self._debug_pstate,
            "Wifi.Scan": self._scan_wifi,
            "PBL.StartWifiScan": self._start_wifi_scan,
            "PBL.GetWifiScanStatus": self._get_wifi_scan_status,
        }
        resp = {"id": cmd["id"]}
        handler = dispatch.get(cmd["method"])
        if handler is None:
            # The reply of a real grill for a method that it does not
            # have. This is different from a method that fails (below).
            resp["error"] = {
                "code": 404,
                "message": f"No handler for {cmd['method']}",
            }
            await self._on_command_response(resp)
            return
        try:
            # As in the firmware, handlers that return null send a reply
            # without a `result` key.
            result = handler(cmd["params"])
            if result is not None:
                resp["result"] = result
        except Unauthorized:
            resp["error"] = {"code": 401, "message": "Unauthorized"}
        except Exception as ex:  # noqa: BLE001
            resp["error"] = {"code": -1, "message": str(ex)}
        await self._on_command_response(resp)

    def _check_password(self, params: dict) -> None:
        if not self.password:
            return
        if "psw" not in params:
            raise Unauthorized
        psw = bytes.fromhex(params["psw"])
        if not psw:
            raise Unauthorized
        if decode(psw, key=timed_key(self._uptime())).decode() != self.password:
            raise Unauthorized

    def _uptime(self) -> float:
        return next(self._clock)

    def _get_time(self, params: dict) -> dict:
        return {"time": self._uptime()}

    def _wifi_awake_wdt(self, params: dict) -> None:
        """Checks the password, and ends with `return null`, as the firmware does."""
        self._check_password(params)
        self.fast_updates_requested = True

    def _set_wifi_update_frequency(self, params: dict) -> None:
        """Checks the password, and ends with `return null`, as the firmware does."""
        self._check_password(params)
        self.wifi_update_frequency = {k: params[k] for k in ("slow", "fast")}

    def _get_virtual_data(self, params: dict) -> dict:
        self._check_password(params)
        return dict(self.virtual_data)

    def _set_virtual_data(self, params: dict) -> None:
        """Replaces all the data with the payload, and returns nothing, as the
        firmware does (its success path has no return statement)."""
        self._check_password(params)
        self.virtual_data = dict(params)

    def _set_password(self, params: dict) -> None:
        """Ends with `return null` in all vendor firmware."""
        self._check_password(params)
        if "newPassword" not in params:
            raise KeyError(f"newPassword not in {params}")
        self.password = decode(bytes.fromhex(params["newPassword"])).decode()

    def _send_mcu_command(self, params: dict) -> None:
        """Ends with `return null` in all vendor firmware."""
        self._check_password(params)
        if "command" not in params:
            raise KeyError("Command parameter missing")
        command = params["command"]
        if not command:
            raise ValueError("Empty command")
        self.last_mcu_command = bytes.fromhex(params["command"]).decode()

    def _list_rpcs(self, params: dict) -> list:
        """Returns a list, as the firmware does."""
        return ["RPC.List", "RPC.Ping", "PB.GetState", "PBL.GetLoaderVersion"]

    def _get_loader_version(self, params: dict) -> dict:
        return {"loaderVersion": "0.2.2"}

    def _get_state(self, params: dict) -> dict:
        self._check_password(params)
        return {"sc_11": STATE_HEX, "sc_12": TEMPS_HEX}

    def _rename_device(self, params: dict) -> dict:
        """Keeps the prefix, and refuses bad names (does not trim them), as the firmware does.

        The firmware splits at the first `-`, keeps all the text up to and
        including it, and adds the name. Thus, the reply is a full device ID,
        not the name that it got. An empty name, or a name that starts or ends
        with a space, causes the `Invalid parameters` error.
        """
        self._check_password(params)
        name = params.get("name")
        if not isinstance(name, str):
            raise TypeError("Invalid parameters")
        if not name or name[0] == " " or name[-1] == " ":
            raise ValueError("Invalid parameters")
        prefix = self.device_id[: self.device_id.index("-") + 1]
        self.device_id = prefix + name
        return {"newName": self.device_id}

    def _set_wifi_credentials(self, params: dict) -> None:
        """Decodes the password with the WiFi key, as the firmware does.

        This key is different from the key of the grill password. If the code
        decodes with the wrong key, it gets bytes, not an error. For this
        reason, the test checks the value after encode and decode, not only
        that a call occurred.
        """
        self._check_password(params)
        if not isinstance(params.get("ssid"), str) or not isinstance(
            params.get("pass"), str
        ):
            raise TypeError("Invalid parameters")
        self.wifi_credentials = {
            "ssid": params["ssid"],
            "pass": decode(bytes.fromhex(params["pass"]), key=WIFI_KEY).decode(),
        }

    def _debug_pstate(self, params: dict) -> dict:
        self._check_password(params)
        return {"pState": self.pstate}

    LOADER_NETWORKS: ClassVar[list[dict]] = [
        {
            "ssid": "Kitchen",
            "bssid": "12:34:56:78:90:ab",
            # `authMode`, not `auth`, because the loader uses the JS
            # function `Wifi.scan()`, not the `Wifi.Scan` RPC.
            "authMode": 3,
            "channel": 6,
            "rssi": -58,
        }
    ]

    def _start_wifi_scan(self, params: dict) -> dict:
        """Needs no password. Does not change a scan that is already running."""
        if self._wifi_scan["scanning"]:
            return dict(self._wifi_scan)
        self._wifi_scan = {"scanning": True, "results": None}
        self._wifi_scan_polls = 0
        return dict(self._wifi_scan)

    def _get_wifi_scan_status(self, params: dict) -> dict:
        """The read deletes the results, as in the firmware."""
        if self._wifi_scan["scanning"]:
            self._wifi_scan_polls += 1
            if self._wifi_scan_polls >= self.wifi_scan_polls_until_done:
                self._wifi_scan = {
                    "scanning": False,
                    "results": list(self.LOADER_NETWORKS),
                }
        if self._wifi_scan["results"] is not None:
            copy = dict(self._wifi_scan)
            self._wifi_scan["results"] = None
            return copy
        return dict(self._wifi_scan)

    def _scan_wifi(self, params: dict) -> list:
        """A list, in the format of the Mongoose documentation. Needs no password."""
        return [
            {
                "ssid": "Kitchen",
                "bssid": "12:34:56:78:90:ab",
                "auth": 3,
                "channel": 6,
                "rssi": -58,
            }
        ]


def make_cmd(slug: str) -> Mock:
    cmd = mock.create_autospec(grills.Command, instance=True)
    cmd.side_effect = lambda *p: f"{slug}{p}".encode().hex()
    return cmd


@pytest.fixture
def mock_control_board() -> Mock:
    ctrl = mock.create_autospec(grills.ControlBoard)
    ctrl.commands = {
        cmd: make_cmd(cmd)
        for cmd in (
            "set-temperature",
            "set-probe-1-temperature",
            "set-celsius",
            "set-fahrenheit",
            "turn-light-on",
            "turn-light-off",
            "turn-off",
            "turn-primer-motor-on",
            "turn-primer-motor-off",
        )
    }
    return ctrl


@pytest.fixture
def mock_get_grill(my_grill: grills.Grill) -> Generator[Mock, None, None]:
    with mock.patch("pytboss.api.get_grill", autospec=True) as mock_get_grill:
        mock_get_grill.return_value = my_grill
        yield mock_get_grill


@pytest.fixture
def my_grill(
    request: pytest.FixtureRequest,
    mock_control_board: Mock,
) -> grills.Grill:
    kwargs = {}
    if marker := request.node.get_closest_marker("grill_params"):
        kwargs = marker.args[0]
    return grills.Grill(
        name="my-grill",
        control_board=mock_control_board,
        min_temp=kwargs.get("min_temp", None),
        max_temp=kwargs.get("max_temp", None),
        has_lights=kwargs.get("has_lights", False),
        temp_increments=kwargs.get("temp_increments", []),
        celsius_temp_increments=kwargs.get("celsius_temp_increments", []),
        meat_probes=kwargs.get("meat_probes", 0),
    )


@pytest.fixture(params=["", "password"], ids=["no_password", "with_password"])
def password(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
async def conn(password: str) -> FakeTransport:
    return FakeTransport(password)


@pytest.fixture
async def pitboss(
    mock_get_grill: Mock, conn: FakeTransport, password: str
) -> api.PitBoss:
    pb = api.PitBoss(conn, "my-grill", password)
    await pb.start()
    return pb


async def test_init_bad_model(conn: FakeTransport):
    pitboss = api.PitBoss(conn, "unknown-model")
    with pytest.raises(InvalidGrill):
        await pitboss.start()


async def test_init_selects_the_given_control_board(conn: FakeTransport):
    """PB850DX is sold with two board generations that parse data differently."""
    default = api.PitBoss(conn, "PB850DX")
    await default.start()
    assert default.spec.control_board.name == "PBL3"

    pbl2 = api.PitBoss(conn, "PB850DX", control_board="PBL2")
    await pbl2.start()
    assert pbl2.spec.control_board.name == "PBL2"

    # The difference is not only the name. PBL3 changes Fahrenheit to Celsius
    # in its temperatures code, and PBL2 does not. Thus, if the code uses one
    # for the other, it changes a Celsius value two times.
    assert (
        default.spec.control_board._temperatures_js_func
        != pbl2.spec.control_board._temperatures_js_func
    )


async def test_init_bad_control_board(conn: FakeTransport):
    pitboss = api.PitBoss(conn, "PB850DX", control_board="PBV")
    with pytest.raises(InvalidGrill):
        await pitboss.start()


async def test_on_state_received():
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    status = {}
    await pitboss.subscribe_state(lambda s: status.update(s))
    await conn.send_state(STATE_HEX)
    assert status == STATE_DICT


async def test_on_temperatures_received():
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    status = {}
    await pitboss.subscribe_state(lambda s: status.update(s))
    await conn.send_temps(TEMPS_HEX)
    assert status == TEMPS_DICT


async def test_set_password():
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.set_grill_password("newpwd")
    assert conn.password == "newpwd"
    # Make sure that later actions send the new password.
    await pitboss.get_virtual_data()


async def test_set_password_with_old_password():
    conn = FakeTransport("oldpwd")
    pitboss = api.PitBoss(conn, "PBV4PS2", "oldpwd")
    await pitboss.set_grill_password("newpwd")
    assert conn.password == "newpwd"
    # Make sure that later actions send the new password.
    await pitboss.get_virtual_data()


async def test_set_grill_temperature(pitboss: api.PitBoss, conn: FakeTransport):
    assert (await pitboss.set_grill_temperature(225)) is None
    assert conn.last_mcu_command == "set-temperature(225, True)"


@pytest.mark.grill_params({"temp_increments": [180, 200, 220]})
async def test_set_grill_temperature_high(pitboss: api.PitBoss, conn: FakeTransport):
    """A value above the range gives the highest accepted setpoint."""
    assert (await pitboss.set_grill_temperature(400)) is None
    assert conn.last_mcu_command == "set-temperature(220, True)"


@pytest.mark.grill_params({"temp_increments": [180, 200, 220]})
async def test_set_grill_temperature_low(pitboss: api.PitBoss, conn: FakeTransport):
    """A value below the range gives the lowest accepted setpoint."""
    assert (await pitboss.set_grill_temperature(100)) is None
    assert conn.last_mcu_command == "set-temperature(180, True)"


@pytest.mark.grill_params({"temp_increments": [180, 200, 220]})
async def test_set_grill_temperature_snaps_to_the_nearest(
    pitboss: api.PitBoss, conn: FakeTransport
):
    """The board ignores all values that are not in its list."""
    assert (await pitboss.set_grill_temperature(206)) is None
    assert conn.last_mcu_command == "set-temperature(200, True)"


@pytest.mark.grill_params({"temp_increments": [180, 190, 200]})
async def test_set_grill_temperature_in_celsius(
    pitboss: api.PitBoss, conn: FakeTransport
):
    """A grill that uses Celsius gets a Celsius value, not a Fahrenheit limit."""
    pitboss._state["isFahrenheit"] = False
    # 180/190/200F round down to 82/87/93C.
    assert (await pitboss.set_grill_temperature(88)) is None
    assert conn.last_mcu_command == "set-temperature(87, False)"


@pytest.mark.grill_params(
    {"temp_increments": [180, 190], "celsius_temp_increments": [40, 45, 50]}
)
async def test_set_grill_temperature_prefers_a_declared_celsius_list(
    pitboss: api.PitBoss, conn: FakeTransport
):
    pitboss._state["isFahrenheit"] = False
    assert (await pitboss.set_grill_temperature(44)) is None
    assert conn.last_mcu_command == "set-temperature(45, False)"


async def test_set_probe_temperature(pitboss: api.PitBoss, conn: FakeTransport):
    assert (await pitboss.set_probe_temperature(225)) is None
    assert conn.last_mcu_command == "set-probe-1-temperature(225, True)"


@pytest.mark.grill_params({"has_lights": True})
async def test_turn_light_on(pitboss: api.PitBoss, conn: FakeTransport):
    assert (await pitboss.turn_light_on()) is None
    assert conn.last_mcu_command == "turn-light-on()"


async def test_turn_light_on_no_lights(pitboss: api.PitBoss, conn: FakeTransport):
    assert (await pitboss.turn_light_on()) == {}
    assert conn.last_mcu_command is None


@pytest.mark.grill_params({"has_lights": True})
async def test_turn_light_off(pitboss: api.PitBoss, conn: FakeTransport):
    assert (await pitboss.turn_light_off()) is None
    assert conn.last_mcu_command == "turn-light-off()"


async def test_turn_light_off_no_lights(pitboss: api.PitBoss, conn: FakeTransport):
    assert (await pitboss.turn_light_off()) == {}
    assert conn.last_mcu_command is None


@pytest.mark.parametrize(
    "slug,method",
    [
        ("turn-off", "turn_grill_off"),
        ("turn-primer-motor-on", "turn_primer_motor_on"),
        ("turn-primer-motor-off", "turn_primer_motor_off"),
    ],
)
async def test_grill_functions(slug, method, pitboss: api.PitBoss, conn: FakeTransport):
    assert (await getattr(pitboss, method)()) is None
    assert conn.last_mcu_command == f"{slug}()"


async def test_get_state(conn: FakeTransport, password: str):
    pitboss = api.PitBoss(conn, "PBV4PS2", password)
    await pitboss.start()
    want: dict[str, Any] = STATE_DICT.copy()
    want.update(TEMPS_DICT)
    assert (await pitboss.get_state()) == want


async def test_get_uptime_is_extrapolated_between_reads(pitboss: api.PitBoss):
    """The uptime increases with the clock, so the code does not ask for it again."""
    # Use a fraction of the TTL. Then, if somebody changes the TTL, this
    # test does not change into a test of the read-again code.
    steps = [api._UPTIME_TTL / 8, api._UPTIME_TTL / 4, api._UPTIME_TTL / 2]
    with freeze_time("2025-06-01 00:00:00") as ft:
        first = await pitboss.get_uptime()
        for elapsed in steps:
            ft.tick(elapsed)
        assert await pitboss.get_uptime() == first + sum(steps)


async def test_get_uptime_extrapolation_runs_ahead_not_behind():
    """Because of the RPC time, the calculated uptime is ahead of the grill, on purpose.

    The firmware's checkPassword accepts a key from its current 10-second
    period or the next period (x or x + 1, never x - 1). Thus, it accepts a
    value that is ahead, and refuses a value that is behind. For this
    reason, the code records the time before it sends the request. If it
    recorded the time after the reply, the value would be behind.
    """
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    with freeze_time("2025-06-01 00:00:00") as ft:

        def slow_get_time(params: dict) -> dict:
            ft.tick(5)  # The request takes 5 seconds to get to the grill.
            return {"time": 100.0}

        conn._get_time = slow_get_time  # type: ignore[method-assign]
        assert await pitboss.get_uptime() == 100.0
        # The grill is at approximately 100 s. The calculated value must not be
        # less than that.
        assert await pitboss.get_uptime() >= 100.0 + 5.0


async def test_get_uptime_extrapolates_when_a_re_read_comes_back_unreadable(
    pitboss: api.PitBoss, conn: FakeTransport
):
    """One bad reply must not delete a good value from before.

    If the code used 0.0 here, `timed_key` would use an uptime that is
    much too low, and a grill with a password would refuse all commands
    with that key. The clock continued to run. Thus, the last known uptime
    plus the time since then is a much better value than nothing.
    """
    with freeze_time("2025-06-01 00:00:00") as ft:
        first = await pitboss.get_uptime()
        assert first > 0.0

        # The stored value expires, and the grill replies without a `time`.
        ft.tick(api._UPTIME_TTL + 30.0)
        with mock.patch.object(conn, "send_command", AsyncMock(return_value={})):
            assert await pitboss.get_uptime() == first + api._UPTIME_TTL + 30.0


async def test_get_uptime_is_re_read_once_the_cache_is_stale(pitboss: api.PitBoss):
    """The fake grill adds one at each read, so a new read is much lower."""
    with freeze_time("2025-06-01 00:00:00") as ft:
        first = await pitboss.get_uptime()
        ft.tick(api._UPTIME_TTL + 1)
        assert await pitboss.get_uptime() < first + api._UPTIME_TTL


async def test_is_connected():
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    assert pitboss.is_connected() is False
    await pitboss.start()
    assert pitboss.is_connected() is True


async def test_stop():
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    assert pitboss.is_connected() is True
    await pitboss.stop()
    assert pitboss.is_connected() is False


async def test_on_state_received_unparseable_payload():
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    called = False

    async def cb(_):
        nonlocal called
        called = True

    await pitboss.subscribe_state(cb)
    # This is not a status payload or a temperatures payload. There is
    # nothing to parse.
    await conn.send_state(None)
    assert not called


async def test_on_state_received_async_callback():
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    received = []

    async def cb(state):
        received.append(dict(state))

    await pitboss.subscribe_state(cb)
    await conn.send_state(STATE_HEX)
    assert received == [STATE_DICT]


async def test_state_callback_may_call_back_into_the_api():
    """`get_state()` uses the API lock, so the dispatch must not hold it."""
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    seen = []

    async def cb(state):
        seen.append(await pitboss.get_state())

    await pitboss.subscribe_state(cb)
    await asyncio.wait_for(conn.send_state(STATE_HEX), timeout=5)
    assert len(seen) == 1


async def test_state_callback_may_subscribe_another():
    """`subscribe_state()` uses the API lock, so the dispatch must not hold it."""
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()

    async def late(state):
        pass

    async def cb(state):
        await pitboss.subscribe_state(late)

    await pitboss.subscribe_state(cb)
    await asyncio.wait_for(conn.send_state(STATE_HEX), timeout=5)
    assert late in pitboss._state_callbacks


async def test_a_subscriber_added_mid_dispatch_waits_for_the_next_update():
    """The code copies the subscriber list before the dispatch starts.

    If not, a subscriber that is added to the list during the loop gets
    the current update, but it was not registered when the update arrived.
    For vdata, that subscriber also did not get the related state.
    """
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()

    seen: list[str] = []

    async def late(state):
        seen.append("late")

    async def early(state):
        seen.append("early")
        if late not in pitboss._state_callbacks:
            await pitboss.subscribe_state(late)

    await pitboss.subscribe_state(early)
    await asyncio.wait_for(conn.send_state(STATE_HEX), timeout=5)
    assert seen == ["early"]

    await asyncio.wait_for(conn.send_state(STATE_HEX), timeout=5)
    assert seen == ["early", "early", "late"]


async def test_state_subscriber_with_async_call_method():
    """`iscoroutinefunction` cannot identify an `async __call__` as async."""

    class Subscriber:
        def __init__(self):
            self.seen = []

        async def __call__(self, state):
            self.seen.append(dict(state))

    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    subscriber = Subscriber()
    await pitboss.subscribe_state(subscriber)
    await conn.send_state(STATE_HEX)
    assert subscriber.seen == [STATE_DICT]


async def test_on_vdata_received():
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    sync_received = []
    async_received = []

    async def async_cb(vdata):
        async_received.append(vdata)

    await pitboss.subscribe_vdata(lambda v: sync_received.append(v))
    await pitboss.subscribe_vdata(async_cb)

    await pitboss._on_vdata_received(json.dumps({"foo": "bar"}))

    assert sync_received == [{"foo": "bar"}]
    assert async_received == [{"foo": "bar"}]


async def test_set_probe_2_temperature_unsupported(pitboss: api.PitBoss):
    # The default mock_control_board fixture does not register this command.
    with pytest.raises(UnsupportedOperation):
        await pitboss.set_probe_2_temperature(120)


async def test_set_probe_2_temperature(
    pitboss: api.PitBoss, conn: FakeTransport, mock_control_board: Mock
):
    mock_control_board.commands["set-probe-2-temperature"] = make_cmd(
        "set-probe-2-temperature"
    )
    assert (await pitboss.set_probe_2_temperature(120)) is None
    assert conn.last_mcu_command == "set-probe-2-temperature(120, True)"


async def test_get_firmware_version():
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    with mock.patch.object(
        conn, "send_command", AsyncMock(return_value={"version": "1.2.3"})
    ) as send_command:
        assert await pitboss.get_firmware_version() == {"version": "1.2.3"}
        send_command.assert_awaited_once_with("PB.GetFirmwareVersion", {})


async def test_set_mcu_update_timer():
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    with mock.patch.object(
        conn, "send_command", AsyncMock(return_value=None)
    ) as send_command:
        assert await pitboss.set_mcu_update_timer(frequency=3) is None
        send_command.assert_awaited_once_with(
            "PB.SetMCU_UpdateFrequency", {"frequency": 3}
        )


async def test_set_wifi_update_frequency(pitboss: api.PitBoss, conn: FakeTransport):
    """The command gets to the grill. It is not only sent.

    This test uses the handler of the fake, not a mock of `send_command`. A
    mock only checks the name that the code sends. Because of this, nobody
    found the `Wifi`/`WiFi` error. The fake registers only the name that the
    firmware uses. Thus, an incorrect name fails here, as it does on a grill.
    """
    assert await pitboss.set_wifi_update_frequency(fast=1, slow=10) is None
    assert conn.wifi_update_frequency == {"slow": 10, "fast": 1}


async def test_set_wifi_update_frequency_uses_the_name_the_firmware_registers():
    """The reply to `Wifi` is "name not found". The F must be a capital letter."""
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    with mock.patch.object(
        conn, "send_command", AsyncMock(return_value=None)
    ) as send_command:
        await pitboss.set_wifi_update_frequency(fast=1, slow=10)
        assert send_command.await_args is not None
        assert send_command.await_args.args[0] == "PB.SetWiFiUpdateFrequency"


async def test_set_virtual_data():
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    with mock.patch.object(
        conn, "send_command", AsyncMock(return_value=None)
    ) as send_command:
        assert await pitboss.set_virtual_data({"foo": "bar"}) is None
        send_command.assert_awaited_once_with("PB.SetVirtualData", {"foo": "bar"})


async def test_ping():
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    with mock.patch.object(
        conn, "send_command", AsyncMock(return_value={})
    ) as send_command:
        assert await pitboss.ping(timeout=5.0) == {}
        send_command.assert_awaited_once_with("RPC.Ping", {}, timeout=5.0)


async def test_list_rpcs(pitboss: api.PitBoss):
    """The reply is a list, not an object."""
    assert await pitboss.list_rpcs() == [
        "RPC.List",
        "RPC.Ping",
        "PB.GetState",
        "PBL.GetLoaderVersion",
    ]


async def test_list_rpcs_when_the_grill_answers_with_nothing():
    """For a grill that does not have the RPC, the result must be a list."""
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    with mock.patch.object(conn, "send_command", AsyncMock(return_value=None)):
        assert await pitboss.list_rpcs() == []


async def test_get_loader_version(pitboss: api.PitBoss):
    assert await pitboss.get_loader_version() == "0.2.2"


async def test_get_loader_version_when_the_grill_has_no_loader():
    """For a method that does not exist, the real reply is the mg_rpc 404 error.

    The old test made `send_command` return `None`. A grill without the
    method cannot send that reply. Thus, the test agreed with the docstring,
    but did not test the real code, which raised `RPCError`.
    """
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    with mock.patch.object(
        conn,
        "send_command",
        AsyncMock(side_effect=RPCError("No handler for PBL.GetLoaderVersion", 404)),
    ):
        assert await pitboss.get_loader_version() is None

    # If the loader exists but *fails*, the code must not think that there is
    # no loader.
    with (
        mock.patch.object(
            conn, "send_command", AsyncMock(side_effect=RPCError("boom", -1))
        ),
        pytest.raises(RPCError),
    ):
        await pitboss.get_loader_version()


async def test_scan_wifi_networks_when_the_grill_has_no_loader():
    """Returns `[]`, as documented. Does not raise the `RPCError` from the 404 reply."""
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    with mock.patch.object(
        conn,
        "send_command",
        AsyncMock(side_effect=RPCError("No handler for PBL.StartWifiScan", 404)),
    ):
        assert await pitboss.scan_wifi_networks(timeout=0.2, poll_interval=0.01) == []


async def test_get_state_updates_the_cached_state(conn: FakeTransport, password: str):
    """A connection that only sends requests must still keep the stored state current."""
    pitboss = api.PitBoss(conn, "PBV4PS2", password)
    await pitboss.start()
    assert pitboss._state == {}

    await pitboss.get_state()
    want: dict[str, Any] = STATE_DICT.copy()
    want.update(TEMPS_DICT)
    assert pitboss._state == want


async def test_set_temperature_unit(pitboss: api.PitBoss, conn: FakeTransport):
    assert (await pitboss.set_temperature_unit(fahrenheit=False)) is None
    assert conn.last_mcu_command == "set-celsius()"

    assert (await pitboss.set_temperature_unit(fahrenheit=True)) is None
    assert conn.last_mcu_command == "set-fahrenheit()"


async def test_a_rejected_password_raises_unauthorized():
    """The code must find the 401 without a comparison of the message text."""
    conn = FakeTransport("thepassword")
    pitboss = api.PitBoss(conn, "PBV4PS2", "wrongpassword")
    await pitboss.start()

    with pytest.raises(Unauthorized) as caught:
        await pitboss.get_state()
    assert caught.value.code == 401

    # It is still an RPCError, so code that catches RPCError still works.
    assert isinstance(caught.value, RPCError)


async def test_other_rpc_errors_keep_their_code():
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()

    # An unknown method gets the mg_rpc 404, as on a real grill.
    with pytest.raises(RPCError) as caught:
        await pitboss._conn.send_command("No.SuchMethod", {})
    assert not isinstance(caught.value, Unauthorized)
    assert caught.value.code == 404

    # A method that exists but fails has a different code.
    with pytest.raises(RPCError) as caught:
        await pitboss._conn.send_command("PB.SendMCUCommand", {})
    assert caught.value.code == -1


async def test_an_error_without_a_code_is_still_an_rpc_error():
    """The device does not always send a code."""
    assert RPCError("boom").code is None
    # The constructor with only a message still works. `Unauthorized` with
    # no arguments (which `auth` and the fake transport raise) also works.
    assert str(RPCError("boom")) == "boom"
    assert str(Unauthorized()) == ""


@pytest.mark.grill_params({"meat_probes": 4})
async def test_set_probe_target_uses_the_board_command_when_there_is_one(
    pitboss: api.PitBoss, conn: FakeTransport
):
    """The mock board has `set-probe-1-temperature` and no other probe command."""
    await pitboss.set_probe_target(1, 165)

    assert conn.last_mcu_command == "set-probe-1-temperature(165, True)"
    assert conn.virtual_data == {}


@pytest.mark.grill_params({"meat_probes": 4})
async def test_set_probe_target_falls_back_to_virtual_data(
    pitboss: api.PitBoss, conn: FakeTransport
):
    pitboss._state["moduleIsOn"] = True

    await pitboss.set_probe_target(2, 165)

    assert conn.virtual_data["p2T"] == 165
    assert conn.last_mcu_command is None


@pytest.mark.grill_params({"meat_probes": 4})
async def test_virtual_data_writes_preserve_what_is_already_there(
    pitboss: api.PitBoss, conn: FakeTransport
):
    """The firmware replaces all the data, so the client must merge the data before a write."""
    conn.virtual_data = {"p2T": 165}
    pitboss._state["moduleIsOn"] = True

    await pitboss.set_probe_target(3, 190)

    assert conn.virtual_data["p2T"] == 165
    assert conn.virtual_data["p3T"] == 190


@pytest.mark.grill_params({"meat_probes": 4})
async def test_virtual_data_is_always_fahrenheit(
    pitboss: api.PitBoss, conn: FakeTransport
):
    """The value uses the current unit of the grill."""
    pitboss._state["moduleIsOn"] = True
    pitboss._state["isFahrenheit"] = False

    await pitboss.set_probe_target(2, 74)

    assert conn.virtual_data["p2T"] == 165
    # ...and the value comes back in the unit of the grill, with no change.
    assert (await pitboss.get_probe_targets())[2] == 74


@pytest.mark.grill_params({"meat_probes": 4})
async def test_set_probe_target_refuses_while_the_grill_is_off(
    pitboss: api.PitBoss, conn: FakeTransport
):
    """The firmware refuses the write, and clears the virtual data when the grill turns off."""
    pitboss._state["moduleIsOn"] = False

    with pytest.raises(UnsupportedOperation):
        await pitboss.set_probe_target(2, 165)
    assert conn.virtual_data == {}


@pytest.mark.grill_params({"meat_probes": 4})
async def test_a_reported_target_wins_over_virtual_data(
    pitboss: api.PitBoss, conn: FakeTransport
):
    conn.virtual_data = {"p1T": 200}
    pitboss._state["moduleIsOn"] = True
    pitboss._state["p1Target"] = 165

    assert (await pitboss.get_probe_targets())[1] == 165


@pytest.mark.grill_params({"meat_probes": 4})
async def test_the_password_never_reaches_the_scratchpad_as_data(
    pitboss: api.PitBoss, conn: FakeTransport
):
    """Before a fix, `_authenticate` changed the payload of the caller."""
    pitboss._state["moduleIsOn"] = True

    payload = {"p2T": 165}
    await pitboss.set_virtual_data(payload)

    # The dict of the caller does not change...
    assert payload == {"p2T": 165}
    # ...and reads never return the password as if it were data.
    assert "psw" not in await pitboss.get_virtual_data()
    # But the password still goes to the device. The firmware keeps the
    # params of the last write with no changes, and the password is in the
    # same object. The protocol requires this, and the library cannot prevent
    # it. The library removes the password when it reads the data, so that
    # callers never get it.
    if pitboss._password:
        assert "psw" in conn.virtual_data


@pytest.mark.grill_params({"meat_probes": 4})
async def test_probe_target_command_reports_the_route(pitboss: api.PitBoss):
    assert pitboss.probe_target_command(1) == "set-probe-1-temperature"
    assert pitboss.probe_target_command(2) is None
    assert pitboss.probe_target_command(4) is None


async def test_reboot():
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    with mock.patch.object(
        conn, "send_command_without_answer", AsyncMock(return_value=None)
    ) as send:
        assert await pitboss.reboot() is None
        # There is no reply, because the board reboots before it can send one.
        send.assert_awaited_once_with("Sys.Reboot", {})


async def test_request_fast_updates(pitboss: api.PitBoss, conn: FakeTransport):
    """The command gets to the grill, and returns nothing because the reply has nothing.

    This test uses the handler of the fake, not a mock of `send_command`. A
    mock that returns a dict would test a reply that no grill sends. A mock
    that returns `None` would also break `PB.GetTime`, which the password
    code needs. The fake refuses an incorrect password. Thus, the
    `with_password` case shows that this call sends the password.
    """
    await pitboss.request_fast_updates()
    assert conn.fast_updates_requested is True


async def test_turn_grill_on(pitboss: api.PitBoss, conn: FakeTransport):
    """The code sends a raw MCU command, because no board has a slug for it.

    The test checks the hex value, not the decoded command, because the hex
    value identifies it: FE0101FF for on, and FE0102FF for off.
    """
    with mock.patch.object(
        conn, "send_command", AsyncMock(return_value=None)
    ) as send_command:
        assert (await pitboss.turn_grill_on()) is None
        assert send_command.await_args is not None
        method, params = send_command.await_args.args
        assert method == "PB.SendMCUCommand"
        assert params["command"] == "FE0101FF"


async def test_no_board_declares_a_turn_on_command():
    """The reason that `turn_grill_on` cannot work in the same way as `turn_grill_off`.

    All models have `turn-off`, but no model has a command to turn on. For
    this reason, the code uses a raw command, not a slug.
    """
    with_off = with_on = 0
    for grill in grills.get_grills():
        commands = grill.control_board.commands
        with_off += "turn-off" in commands
        with_on += "turn-on" in commands

    assert with_off > 0
    assert with_on == 0


def test_the_turn_on_command_collides_with_nothing():
    """`FE0101FF` must not be a different command (with a slug) on a different board.

    This is why it is safe to send a raw command: no other entry in the
    model data uses this value.
    """
    for grill in grills.get_grills():
        for slug, command in grill.control_board.commands.items():
            try:
                rendered = command()
            except TypeError:
                continue  # This command has arguments. It is not a fixed command.
            assert rendered != "FE0101FF", f"{grill.name} declares it as {slug}"


async def test_on_vdata_received_accepts_a_decoded_object():
    """`wss` gives an object. `ble` gives the text that the firmware printed.

    `wss` gets virtual data as part of a status message that is already
    parsed, so the data is decoded. `ble` reads it from the debug log as text.
    """
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    received = []
    await pitboss.subscribe_vdata(received.append)

    await pitboss._on_vdata_received({"p1T": 165})
    await pitboss._on_vdata_received('{"p2T": 170}')

    assert received == [{"p1T": 165}, {"p2T": 170}]


@pytest.mark.parametrize(
    "reply,want",
    [
        ({}, {}),
        ({"sc_11": "", "sc_12": ""}, {}),
        ({"sc_11": STATE_HEX}, STATE_DICT),
        ({"sc_12": TEMPS_HEX}, TEMPS_DICT),
    ],
    ids=["empty", "blanked", "status_only", "temperatures_only"],
)
async def test_get_state_survives_a_partial_reply(reply, want):
    """The firmware clears the two messages while a command is in progress.

    `sendMCUCommand` clears `lastStatus.sc_11` and `sc_12` before it writes to
    the MCU, and sets them again from the next reply. Thus, a request in that
    time gets empty strings, not an error.
    """
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    with mock.patch.object(conn, "send_command", AsyncMock(return_value=reply)):
        state = await pitboss.get_state()
    # The message that *is* there still parses. The old check
    # `isinstance(state, dict)` passed also when the code had no parse
    # branches and returned an empty StateDict. Thus, it showed only that no
    # error occurred.
    assert state == want


async def test_get_uptime_does_not_cache_a_reply_it_cannot_read():
    """If the code kept the bad value, `timed_key` would be incorrect until the TTL expires."""
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()

    with mock.patch.object(conn, "send_command", AsyncMock(return_value={})):
        assert await pitboss.get_uptime() == 0.0

    # The next call must ask the grill again. It must not calculate from a
    # value that it did not get.
    with mock.patch.object(
        conn, "send_command", AsyncMock(return_value={"time": 500.0})
    ):
        assert await pitboss.get_uptime() == 500.0


async def test_rename_device_keeps_the_prefix(
    pitboss: api.PitBoss, conn: FakeTransport
):
    """The reply is a full device ID, not the name that the code sent."""
    assert await pitboss.rename_device("Patio") == "PBL-Patio"
    assert conn.device_id == "PBL-Patio"


@pytest.mark.parametrize("name", ["", " Patio", "Patio "])
async def test_rename_device_rejects_rather_than_trims(pitboss: api.PitBoss, name: str):
    """The firmware does not remove the spaces. It returns an error."""
    with pytest.raises(RPCError):
        await pitboss.rename_device(name)


async def test_rename_device_requires_the_password():
    conn = FakeTransport("thepassword")
    pitboss = api.PitBoss(conn, "PBV4PS2", "wrongpassword")
    await pitboss.start()
    with pytest.raises(Unauthorized):
        await pitboss.rename_device("Patio")
    assert conn.device_id == "PBL-1234"


async def test_set_wifi_credentials_obfuscates_the_password(
    pitboss: api.PitBoss, conn: FakeTransport
):
    """Encode and decode, because the WiFi key is not the key of the grill password.

    If the code decodes with the wrong key, it gets bytes, not an error.
    Thus, the test checks the decoded value, to make sure that the key is
    correct.
    """
    await pitboss.set_wifi_credentials("Kitchen", "hunter2")
    assert conn.wifi_credentials == {"ssid": "Kitchen", "pass": "hunter2"}


async def test_set_wifi_credentials_does_not_send_the_password_in_the_clear(
    pitboss: api.PitBoss, conn: FakeTransport
):
    sent: dict = {}
    original = conn._send_prepared_command

    async def capture(cmd: dict) -> None:
        sent.update(cmd)
        await original(cmd)

    with mock.patch.object(conn, "_send_prepared_command", capture):
        await pitboss.set_wifi_credentials("Kitchen", "hunter2")
    assert "hunter2" not in json.dumps(sent)


async def test_debug_pstate(pitboss: api.PitBoss, conn: FakeTransport):
    conn.pstate = "paired"
    assert await pitboss.debug_pstate() == "paired"


async def test_debug_pstate_is_empty_when_the_cloud_never_set_it(pitboss: api.PitBoss):
    """Nothing on the grill writes it. Thus, a grill that was never paired returns an empty value."""
    assert await pitboss.debug_pstate() == ""


async def test_debug_pstate_requires_the_password():
    conn = FakeTransport("thepassword")
    pitboss = api.PitBoss(conn, "PBV4PS2", "wrongpassword")
    await pitboss.start()
    with pytest.raises(Unauthorized):
        await pitboss.debug_pstate()


async def test_start_wifi_scan_reports_it_began(pitboss: api.PitBoss):
    assert await pitboss.start_wifi_scan() == {"scanning": True, "results": None}


async def test_start_wifi_scan_does_not_restart_one_in_flight(
    pitboss: api.PitBoss, conn: FakeTransport
):
    conn.wifi_scan_polls_until_done = 99
    await pitboss.start_wifi_scan()
    await pitboss.get_wifi_scan_status()
    assert conn._wifi_scan_polls == 1

    await pitboss.start_wifi_scan()
    assert conn._wifi_scan_polls == 1


async def test_get_wifi_scan_status_hands_the_results_back_only_once(
    pitboss: api.PitBoss,
):
    """The firmware deletes its stored results when it returns them."""
    await pitboss.start_wifi_scan()
    first = await pitboss.get_wifi_scan_status()
    assert first["results"] == FakeTransport.LOADER_NETWORKS

    second = await pitboss.get_wifi_scan_status()
    assert second["results"] is None


async def test_the_loader_names_the_auth_field_differently(pitboss: api.PitBoss):
    """`authMode` from the loader, `auth` from the `Wifi.Scan` RPC."""
    await pitboss.start_wifi_scan()
    status = await pitboss.get_wifi_scan_status()
    assert "authMode" in status["results"][0]
    assert "auth" not in status["results"][0]

    assert "auth" in (await pitboss.wifi.scan())[0]


async def test_scan_wifi_networks_drives_the_whole_dance(
    pitboss: api.PitBoss, conn: FakeTransport
):
    conn.wifi_scan_polls_until_done = 3
    got = await pitboss.scan_wifi_networks(poll_interval=0)
    assert got == FakeTransport.LOADER_NETWORKS
    assert conn._wifi_scan_polls == 3


async def test_scan_wifi_networks_gives_up_at_the_timeout(
    pitboss: api.PitBoss, conn: FakeTransport
):
    """If a scan never completes, the code must not request the status forever."""
    conn.wifi_scan_polls_until_done = 10**6
    assert await pitboss.scan_wifi_networks(timeout=0.05, poll_interval=0.01) == []


async def test_scan_wifi_networks_starts_a_fresh_scan_each_time(pitboss: api.PitBoss):
    """A result that was already read must not make the next call return an empty list."""
    await pitboss.start_wifi_scan()
    await pitboss.get_wifi_scan_status()  # This read deletes the results.
    assert await pitboss.scan_wifi_networks(poll_interval=0) == (
        FakeTransport.LOADER_NETWORKS
    )


async def test_scan_wifi_networks_stops_when_the_grill_is_not_scanning():
    """No scan runs and there are no results, so do not request the status until the timeout."""
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    idle = AsyncMock(return_value={"scanning": False, "results": None})
    with mock.patch.object(conn, "send_command", idle):
        assert await pitboss.scan_wifi_networks(poll_interval=0) == []
    # One start and one status request, not requests until the timeout.
    assert idle.await_count == 2


async def test_on_vdata_received_strips_the_password():
    """Updates from the grill contained the password that `get_virtual_data()` removes.

    A `PB.SetVirtualData` with a password sends all its params to the
    firmware. The firmware keeps them with no changes and sends them back, on
    the BLE debug log and as `data` in the WebSocket status message. All
    subscribers got the encoded password. The encoding does not protect it:
    the key is `timed_key(uptime)`, and this library can encode and decode it.
    """
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    received = []
    await pitboss.subscribe_vdata(received.append)

    await pitboss._on_vdata_received({"p1T": 165, "psw": "a1b2c3deadbeef"})
    await pitboss._on_vdata_received('{"p2T": 170, "psw": "a1b2c3deadbeef"}')

    assert received == [{"p1T": 165}, {"p2T": 170}]


async def test_board_gated_commands_never_raise_a_bare_keyerror():
    """A board without the command raises `UnsupportedOperation`. It does not crash.

    Before, `set_probe_temperature` sent its slug with no check. The method
    for probe 2 did a check and raised the documented error. Thus, on the 95
    of 137 models with a board that does not have the command, the call
    crashed with `KeyError('set-probe-1-temperature')`. The primer motor had
    the same problem on 26 models.
    """
    checked = 0
    for grill in grills.get_grills():
        if grill.name in grills.UNSUPPORTED_MODELS:
            continue
        pitboss = api.PitBoss(FakeTransport(), grill.name)
        await pitboss.start()
        for op in (
            pitboss.set_probe_temperature(165),
            pitboss.turn_primer_motor_on(),
            pitboss.turn_primer_motor_off(),
            pitboss.set_fan_speed(50),
            pitboss.set_griddle_temperature(api.GriddleSetTemp.LOW),
            pitboss.set_high_temp_alert(400),
            pitboss.set_low_temp_alert(150),
            pitboss.clear_notification(api.NotificationFlag.READY_ALERT),
        ):
            try:
                await op
            except UnsupportedOperation:
                pass  # The documented result for a board without the command.
            except RPCError:
                # This error comes from `FakeTransport._send_mcu_command`,
                # which decodes the hex as UTF-8. It does not come from the
                # code under test. The command was made and sent. This test
                # checks only that.
                pass
        checked += 1
    assert checked > 100  # The test really checked the model data.


async def test_state_arriving_before_start_is_ignored():
    """A transport can connect and get data before `start()` runs.

    Home Assistant connects through `reset_device` during discovery, and
    calls `start()` later. `__init__` registers the state callback, but the
    spec that parses messages exists only after `start()`. Before a fix, a
    message in that time raised `AttributeError` in the transport code,
    where no caller sees it.
    """
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await conn.connect()

    await conn.send_state(STATE_HEX)  # Before start(): ignored, no crash.

    await pitboss.start()
    received = []
    await pitboss.subscribe_state(received.append)
    await conn.send_state(STATE_HEX)  # After start(): parsed as usual.
    assert received and received[0]["moduleIsOn"] is True


async def test_one_raising_state_subscriber_does_not_starve_the_rest():
    """A subscriber that raises an error must not stop the subscribers after it.

    Before, the code did not catch errors for each callback. Thus, the first
    error stopped all later subscribers for that update, and the exception
    went into the transport code.
    """
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    seen = []

    async def bad(state):
        seen.append("bad")
        raise RuntimeError("subscriber blew up")

    async def good(state):
        seen.append("good")

    await pitboss.subscribe_state(bad)
    await pitboss.subscribe_state(good)

    await conn.send_state(STATE_HEX)  # Must not raise an error.

    assert seen == ["bad", "good"]  # The error did not stop the other callback.


async def test_one_raising_vdata_subscriber_does_not_starve_the_rest():
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PBV4PS2")
    await pitboss.start()
    seen = []

    async def bad(vdata):
        seen.append("bad")
        raise RuntimeError("boom")

    await pitboss.subscribe_vdata(bad)
    await pitboss.subscribe_vdata(lambda v: seen.append("good"))

    await pitboss._on_vdata_received({"p1T": 165})

    assert seen == ["bad", "good"]


async def test_pb1100psc2_reaches_the_setpoints_its_board_really_has():
    """pytboss#633, tested from start to end with the real spec, not a fixture.

    With the ten-value list from the model data, the user could not select ten
    of the Celsius setpoints of the board. A request for one of them changed to
    a nearby value, and the integration then showed a target that the user did
    not ask for.
    """
    conn = FakeTransport()
    pitboss = api.PitBoss(conn, "PB1100PSC2")
    await pitboss.start()

    # The nineteen setpoints of the controller in Celsius mode. The board
    # calculates them from its Fahrenheit list, and rounds down.
    assert pitboss.accepted_setpoints(fahrenheit=False) == [
        82, 87, 93, 98, 104, 110, 115, 121, 126, 132,
        137, 143, 148, 162, 176, 190, 204, 232, 260,
    ]  # fmt: skip

    # 104C is one of them. With the ten-value list from the model data (which
    # rounds down to 82/93/107/121/148/176/204/232/246/260), it changed to
    # 107C. The board does not have that setpoint, so the board changed it
    # again, to 110C. The integration then showed a target that nobody asked
    # for.
    pitboss._state["isFahrenheit"] = False
    with mock.patch.object(api.PitBoss, "_send_hex_command", autospec=True) as send_hex:
        await pitboss.set_grill_temperature(104)

    cmd = pitboss.spec.control_board.commands["set-temperature"]
    send_hex.assert_called_once_with(pitboss, cmd(104, False))
    # The PBL code has one parameter, and sends the number with no change.
    # Thus, the board changes it to the nearest value in its own Celsius list.
    # For this reason, the calculated list above must be the same as that list.
    assert cmd(104, False) == cmd(104)


def test_enums_exported_and_match_protocol_values():
    import pytboss

    assert pytboss.GriddleSetTemp is api.GriddleSetTemp
    assert pytboss.NotificationFlag is api.NotificationFlag
    assert {m.name: int(m) for m in api.GriddleSetTemp} == {
        "UNKNOWN": 0,
        "LOW": 1,
        "MEDIUM": 2,
        "HIGH": 3,
    }
    assert {name: int(m) for name, m in api.NotificationFlag.__members__.items()} == {
        "NONE": 0,
        "GRILL_TEMPERATURE_REACHED": 1,
        "PROBE_1_TEMPERATURE_REACHED": 2,
        "PROBE_2_TEMPERATURE_REACHED": 4,
        "PROBE_3_TEMPERATURE_REACHED": 8,
        "PROBE_4_TEMPERATURE_REACHED": 16,
        "HIGH_TEMPERATURE_ALERT": 32,
        "LOW_TEMPERATURE_ALERT": 64,
        "READY_ALERT": 128,
    }


async def test_turn_grill_on_uses_board_command_when_present(
    pitboss: api.PitBoss, conn: FakeTransport
):
    pitboss.spec.control_board.commands["turn-on"] = make_cmd("turn-on")
    assert (await pitboss.turn_grill_on()) is None
    assert conn.last_mcu_command == "turn-on()"


async def test_set_fan_speed(pitboss: api.PitBoss, conn: FakeTransport):
    with pytest.raises(UnsupportedOperation):
        await pitboss.set_fan_speed(50)
    assert conn.last_mcu_command is None

    pitboss.spec.control_board.commands["set-fan-speed"] = make_cmd("set-fan-speed")
    for bad_type in (True, False, 50.5, "50", None):
        with pytest.raises(TypeError):
            await pitboss.set_fan_speed(bad_type)  # type: ignore[arg-type]
    for bad_val in (-1, 101):
        with pytest.raises(ValueError):
            await pitboss.set_fan_speed(bad_val)
    assert conn.last_mcu_command is None

    assert (await pitboss.set_fan_speed(0)) is None
    assert conn.last_mcu_command == "set-fan-speed(0,)"
    assert (await pitboss.set_fan_speed(100)) is None
    assert conn.last_mcu_command == "set-fan-speed(100,)"


async def test_set_griddle_temperature(pitboss: api.PitBoss, conn: FakeTransport):
    with pytest.raises(UnsupportedOperation):
        await pitboss.set_griddle_temperature(api.GriddleSetTemp.MEDIUM)
    assert conn.last_mcu_command is None

    pitboss.spec.control_board.commands["set-griddle-temp"] = make_cmd(
        "set-griddle-temp"
    )
    for bad_type in (True, False, 2.9, "2", None):
        with pytest.raises(TypeError):
            await pitboss.set_griddle_temperature(bad_type)  # type: ignore[arg-type]
    for bad_val in (api.GriddleSetTemp.UNKNOWN, -1, 0, 4):
        with pytest.raises(ValueError):
            await pitboss.set_griddle_temperature(bad_val)
    assert conn.last_mcu_command is None

    assert (await pitboss.set_griddle_temperature(api.GriddleSetTemp.HIGH)) is None
    assert conn.last_mcu_command == "set-griddle-temp(3,)"

    assert (await pitboss.set_griddle_temperature(1)) is None
    assert conn.last_mcu_command == "set-griddle-temp(1,)"


@pytest.mark.parametrize(
    "method_name,slug",
    [
        ("set_high_temp_alert", "set-high-temp-alert"),
        ("set_low_temp_alert", "set-low-temp-alert"),
    ],
)
async def test_temp_alert_commands(
    pitboss: api.PitBoss, conn: FakeTransport, method_name: str, slug: str
):
    method = getattr(pitboss, method_name)
    with pytest.raises(UnsupportedOperation):
        await method(300)
    assert conn.last_mcu_command is None

    pitboss.spec.control_board.commands[slug] = make_cmd(slug)
    for bad_type in (True, False, 300.5, "300", None):
        with pytest.raises(TypeError):
            await method(bad_type)
    with pytest.raises(ValueError):
        await method(-1)
    assert conn.last_mcu_command is None

    assert (await method(300)) is None
    assert conn.last_mcu_command == f"{slug}(300, True)"

    pitboss._state["isFahrenheit"] = False
    assert (await method(150)) is None
    assert conn.last_mcu_command == f"{slug}(150, False)"


async def test_clear_notification(pitboss: api.PitBoss, conn: FakeTransport):
    flag = api.NotificationFlag.HIGH_TEMPERATURE_ALERT
    with pytest.raises(UnsupportedOperation):
        await pitboss.clear_notification(flag)
    assert conn.last_mcu_command is None

    pitboss.spec.control_board.commands["clear-notification"] = make_cmd(
        "clear-notification"
    )
    for bad_type in (True, False, 1.5, "32", None):
        with pytest.raises(TypeError):
            await pitboss.clear_notification(bad_type)  # type: ignore[arg-type]
    for bad_reset in (0, 1, "false", None):
        with pytest.raises(TypeError):
            await pitboss.clear_notification(flag, reset=bad_reset)  # type: ignore[arg-type]
    for bad_val in (api.NotificationFlag.NONE, 0, -1, 256, 0x101):
        with pytest.raises(ValueError):
            await pitboss.clear_notification(bad_val)
    assert conn.last_mcu_command is None

    assert (await pitboss.clear_notification(flag)) is None
    assert conn.last_mcu_command == "clear-notification(32, False)"

    assert (await pitboss.clear_notification(flag, reset=True)) is None
    assert conn.last_mcu_command == "clear-notification(32, True)"

    assert (await pitboss.clear_notification(64)) is None
    assert conn.last_mcu_command == "clear-notification(64, False)"

    combined = (
        api.NotificationFlag.GRILL_TEMPERATURE_REACHED
        | api.NotificationFlag.PROBE_1_TEMPERATURE_REACHED
    )
    assert (await pitboss.clear_notification(combined)) is None
    assert conn.last_mcu_command == "clear-notification(3, False)"


async def test_list_rpcs_falls_back_to_list_ex_on_404(
    pitboss: api.PitBoss, conn: FakeTransport
):
    async def send(method: str, params: dict, *, timeout=None):
        if method == "RPC.List":
            raise RPCError("No handler for RPC.List", code=404)
        if method == "RPC.ListEx":
            return ["PB.GetState", "OTA.Start"]
        raise AssertionError(f"Unexpected RPC: {method}")

    with mock.patch.object(conn, "send_command", side_effect=send) as mock_send:
        assert await pitboss.list_rpcs() == ["PB.GetState", "OTA.Start"]
    assert mock_send.call_args_list == [
        mock.call("RPC.List", {}),
        mock.call("RPC.ListEx", {}),
    ]


async def test_list_rpcs_fallback_narrows_non_list_and_propagates_404(
    pitboss: api.PitBoss, conn: FakeTransport
):
    async def send_none(method: str, params: dict, *, timeout=None):
        if method == "RPC.List":
            raise RPCError("No handler", code=404)

    with mock.patch.object(conn, "send_command", side_effect=send_none):
        assert await pitboss.list_rpcs() == []

    with (
        mock.patch.object(
            conn, "send_command", side_effect=RPCError("No handler", code=404)
        ) as mock_send,
        pytest.raises(RPCError) as ex,
    ):
        await pitboss.list_rpcs()
    assert ex.value.code == 404
    assert mock_send.await_count == 2


@pytest.mark.parametrize(
    "exc",
    [
        RPCError("boom", code=500),
        RPCError("no code", code=None),
        Unauthorized("bad password", code=401),
    ],
)
async def test_list_rpcs_propagates_non_404_error(
    pitboss: api.PitBoss, conn: FakeTransport, exc: RPCError
):
    with (
        mock.patch.object(conn, "send_command", side_effect=exc) as mock_send,
        pytest.raises(type(exc)) as ex,
    ):
        await pitboss.list_rpcs()
    assert ex.value is exc
    assert mock_send.await_count == 1


async def test_password_reset_rpcs(
    pitboss: api.PitBoss, conn: FakeTransport, password: str
):
    with mock.patch.object(
        conn, "send_command", AsyncMock(return_value=None)
    ) as mock_send:
        for bad_time in (True, False, 1.5, "15", None):
            with pytest.raises(TypeError):
                await pitboss.show_reset_password_code(bad_time)  # type: ignore[arg-type]
        for non_pos in (0, -5):
            with pytest.raises(ValueError):
                await pitboss.show_reset_password_code(non_pos)
        mock_send.assert_not_awaited()

        assert (await pitboss.show_reset_password_code()) is None
        assert (await pitboss.show_reset_password_code(30)) is None

        with pytest.raises(TypeError):
            await pitboss.do_reset_password(1234)  # type: ignore[arg-type]
        for empty in ("", "   "):
            with pytest.raises(ValueError):
                await pitboss.do_reset_password(empty)
        assert mock_send.await_count == 2

        assert (await pitboss.do_reset_password("1234")) is None
        assert mock_send.call_args_list == [
            mock.call("PB.ShowResetPasswordCode", {"time": 15}),
            mock.call("PB.ShowResetPasswordCode", {"time": 30}),
            mock.call("PB.DoResetPassword", {"code": "1234"}),
        ]
        assert pitboss._password == b""


async def test_do_reset_password_preserves_password_on_rpc_failure(
    pitboss: api.PitBoss, conn: FakeTransport, password: str
):
    with (
        mock.patch.object(
            conn, "send_command", side_effect=RPCError("wrong code", code=-1)
        ),
        pytest.raises(RPCError),
    ):
        await pitboss.do_reset_password("0000")
    assert pitboss._password == password.encode("utf-8")


def _assert_auth_params(
    params: dict, expected_keys: set[str], password: str, uptime: float = 100.0
) -> None:
    if password:
        assert set(params) == expected_keys | {"psw"}
        assert (
            decode(bytes.fromhex(params["psw"]), key=timed_key(uptime)).decode()
            == password
        )
    else:
        assert set(params) == expected_keys


async def test_mcu_firmware_and_loader_rpcs(
    pitboss: api.PitBoss, conn: FakeTransport, password: str
):
    sent: list[tuple[str, dict]] = []

    async def fake_send(method: str, params: dict, *, timeout=None):
        if method == "PB.GetTime":
            return {"time": 100.0}
        sent.append((method, params))
        return {"status": "ok"}

    with mock.patch.object(conn, "send_command", side_effect=fake_send):
        assert await pitboss.query_mcu_firmware_version() == {"status": "ok"}
        assert await pitboss.load_mcu_firmware(
            "https://fw.example", "mcu.bin", "cert.pem", "r1", "s1"
        ) == {"status": "ok"}
        assert await pitboss.get_mcu_firmware_status() == {"status": "ok"}
        assert await pitboss.abort_mcu_update() == {"status": "ok"}
        assert await pitboss.copy_file("a.js", "b.js") == {"status": "ok"}
        assert await pitboss.load_firmware("https://fw.example", "app.js") == {
            "status": "ok"
        }
        assert await pitboss.get_load_firmware_status() == {"status": "ok"}

    assert [m for m, _ in sent] == [
        "PB.QueryMCUFirmwareVersion",
        "PB.LoadMCUFirmware",
        "PB.LoadMCUFirmwareStatus",
        "PB.AbortMCUUpdate",
        "PBL.CopyFile",
        "PBL.LoadFirmware",
        "PBL.LoadFirmwareStatus",
    ]
    _assert_auth_params(sent[0][1], set(), password)
    _assert_auth_params(
        sent[1][1], {"baseUrl", "otaFile", "certFile", "sign_r", "sign_s"}, password
    )
    assert sent[1][1]["baseUrl"] == "https://fw.example"
    assert sent[1][1]["otaFile"] == "mcu.bin"
    assert sent[1][1]["certFile"] == "cert.pem"
    assert sent[1][1]["sign_r"] == "r1"
    assert sent[1][1]["sign_s"] == "s1"
    _assert_auth_params(sent[2][1], set(), password)
    _assert_auth_params(sent[3][1], set(), password)
    assert sent[4][1] == {"src": "a.js", "dst": "b.js"}
    assert sent[5][1] == {"baseurl": "https://fw.example", "filename": "app.js"}
    assert sent[6][1] == {}


async def test_new_getters_narrow_non_dict_replies(
    pitboss: api.PitBoss, conn: FakeTransport
):
    async def send_none(method: str, params: dict, *, timeout=None):
        if method == "PB.GetTime":
            return {"time": 100.0}
        return None

    with mock.patch.object(conn, "send_command", side_effect=send_none):
        assert await pitboss.query_mcu_firmware_version() == {}
        assert await pitboss.get_mcu_firmware_status() == {}
        assert await pitboss.get_load_firmware_status() == {}
        assert (await pitboss.get_device_certificate_hash()) is None

    replies: tuple[object, ...] = ([], {}, {"hash": None}, {"hash": 123}, {"hash": ""})
    for reply in replies:
        with mock.patch.object(
            conn,
            "send_command",
            side_effect=lambda m, p, *, timeout=None, r=reply: (
                {"time": 100.0} if m == "PB.GetTime" else r
            ),
        ):
            assert (await pitboss.get_device_certificate_hash()) is None


async def test_device_certificate_rpcs(
    pitboss: api.PitBoss, conn: FakeTransport, password: str
):
    sent: list[tuple[str, dict]] = []

    async def fake_send(method: str, params: dict, *, timeout=None):
        if method == "PB.GetTime":
            return {"time": 100.0}
        sent.append((method, params))
        if method == "PB.GetDeviceCertificateHash":
            return {"hash": "deadbeef"}
        return None

    with mock.patch.object(conn, "send_command", side_effect=fake_send):
        assert await pitboss.get_device_certificate_hash() == "deadbeef"
        assert len(sent) == 1
        _assert_auth_params(sent[0][1], set(), password)

        for bad_data in (123, None):
            with pytest.raises(TypeError):
                await pitboss.set_device_certificate(bad_data)  # type: ignore[arg-type]
        for bad_size in (True, False, 1.5, "512", None):
            with pytest.raises(TypeError):
                await pitboss.set_device_certificate("abc", chunk_size=bad_size)  # type: ignore[arg-type]
        for empty_data in ("", b""):
            with pytest.raises(ValueError):
                await pitboss.set_device_certificate(empty_data)
        for non_pos_size in (0, -1):
            with pytest.raises(ValueError):
                await pitboss.set_device_certificate("abc", chunk_size=non_pos_size)
        assert len(sent) == 1  # No RPC sent on validation failures.

        # Non-exact multiple of chunk_size (str).
        await pitboss.set_device_certificate("ABCDEFGH", chunk_size=3)
        # Exact multiple of chunk_size (bytes), ensuring no trailing empty chunk.
        await pitboss.set_device_certificate(b"123456", chunk_size=3)
        # Multi-byte UTF-8 encoded before slicing across chunk boundary.
        utf8_text = "éé"  # 4 bytes in UTF-8: b"\xc3\xa9\xc3\xa9"
        await pitboss.set_device_certificate(utf8_text, chunk_size=3)
        # Default chunk_size=512 produces 2 chunks for 600 bytes.
        await pitboss.set_device_certificate(b"x" * 600)

    cert_calls = [p for m, p in sent[1:] if m == "PB.SetDeviceCertificate"]
    assert len(cert_calls) == len(sent) - 1 == 9
    for params in cert_calls:
        _assert_auth_params(params, {"data", "append"}, password)

    assert [c["append"] for c in cert_calls[:3]] == [False, True, True]
    assert [b64decode(c["data"]) for c in cert_calls[:3]] == [b"ABC", b"DEF", b"GH"]

    assert [c["append"] for c in cert_calls[3:5]] == [False, True]
    assert [b64decode(c["data"]) for c in cert_calls[3:5]] == [b"123", b"456"]

    assert [c["append"] for c in cert_calls[5:7]] == [False, True]
    assert [b64decode(c["data"]) for c in cert_calls[5:7]] == [
        b"\xc3\xa9\xc3",
        b"\xa9",
    ]

    assert [c["append"] for c in cert_calls[7:9]] == [False, True]
    assert [len(b64decode(c["data"])) for c in cert_calls[7:9]] == [512, 88]


def _pbl_temps_hex(
    *,
    p1_target: int = 50,
    p1_temp: int = 70,
    is_fahrenheit: bool = True,
) -> str:
    """Builds a valid 27-byte FE0C temperatures payload for PBL boards."""

    def _digits(val: int) -> list[int]:
        return [val // 100, (val // 10) % 10, val % 10]

    raw = [
        0xFE,
        0x0C,
        *_digits(p1_target),  # bytes 2..4: p1Target
        *_digits(p1_temp),  # bytes 5..7: p1Temp
        *_digits(960),  # bytes 8..10: p2Temp (unplugged)
        *_digits(960),  # bytes 11..13: p3Temp
        *_digits(960),  # bytes 14..16: p4Temp
        *_digits(220),  # bytes 17..19: smokerActTemp
        *_digits(225),  # bytes 20..22: grillSetTemp
        *_digits(220),  # bytes 23..25: grillTemp
        1 if is_fahrenheit else 0,  # byte 26: isFahrenheit
    ]
    return "".join(f"{b:02X}" for b in raw)


def _pbl_status_hex(*, module_is_on: bool) -> str:
    """Builds a valid 44-byte FE0B status payload for PBL boards."""
    raw = [0] * 44
    raw[0] = 0xFE
    raw[1] = 0x0B
    raw[24] = 1 if module_is_on else 0
    return "".join(f"{b:02X}" for b in raw)


@pytest.mark.asyncio
async def test_pbl_p1_target_workaround_lifecycle(conn: FakeTransport):
    """PBL boards suppress stale p1Target until it changes to >= p1Temp."""
    pb = api.PitBoss(conn, "PB1150PS2", password=conn.password)
    await pb.start()
    try:
        assert pb.spec.control_board.name == "PBL"
        received: list[dict[str, Any]] = []
        await pb.subscribe_state(lambda s: received.append(dict(s)))

        # Status-only power-off before any p1Target exists does not add p1Target.
        await pb._on_state_received(_pbl_status_hex(module_is_on=False), None)
        assert "p1Target" not in received[-1]

        # Initial stale default 50F is suppressed even when p1Temp < 50F.
        await pb._on_state_received(
            _pbl_status_hex(module_is_on=True),
            _pbl_temps_hex(p1_target=50, p1_temp=40, is_fahrenheit=True),
        )
        assert received[-1]["p1Target"] is None
        assert await pb.get_probe_targets() == {}

        # Changing p1Target while probe 1 is unplugged (960 -> None) suppresses it.
        await pb._on_state_received(
            None, _pbl_temps_hex(p1_target=160, p1_temp=960, is_fahrenheit=True)
        )
        assert received[-1]["p1Target"] is None

        # Unchanged p1Target stays suppressed even after probe plugs in below it.
        await pb._on_state_received(
            None, _pbl_temps_hex(p1_target=160, p1_temp=70, is_fahrenheit=True)
        )
        assert received[-1]["p1Target"] is None

        # Changing p1Target to == p1Temp boundary is accepted.
        await pb._on_state_received(
            None, _pbl_temps_hex(p1_target=150, p1_temp=150, is_fahrenheit=True)
        )
        assert received[-1]["p1Target"] == 150
        assert await pb.get_probe_targets() == {1: 150}

        # Once accepted, p1Target stays valid even when p1Temp rises above it.
        await pb._on_state_received(
            None, _pbl_temps_hex(p1_target=150, p1_temp=175, is_fahrenheit=True)
        )
        assert received[-1]["p1Target"] == 150

        # A p1Target=None (960) frame does not clobber tracked state.
        await pb._on_state_received(
            None, _pbl_temps_hex(p1_target=960, p1_temp=175, is_fahrenheit=True)
        )
        assert received[-1]["p1Target"] is None
        await pb._on_state_received(
            None, _pbl_temps_hex(p1_target=150, p1_temp=175, is_fahrenheit=True)
        )
        assert received[-1]["p1Target"] == 150

        # Valid -> invalid transition: changing p1Target to < p1Temp suppresses it.
        await pb._on_state_received(
            None, _pbl_temps_hex(p1_target=140, p1_temp=150, is_fahrenheit=True)
        )
        assert received[-1]["p1Target"] is None

        # Unchanged p1Target stays suppressed even if p1Temp later drops below it.
        await pb._on_state_received(
            None, _pbl_temps_hex(p1_target=140, p1_temp=100, is_fahrenheit=True)
        )
        assert received[-1]["p1Target"] is None

        # Accept a new valid target, then test valid -> invalid with unplugged probe.
        await pb._on_state_received(
            None, _pbl_temps_hex(p1_target=165, p1_temp=100, is_fahrenheit=True)
        )
        assert received[-1]["p1Target"] == 165
        await pb._on_state_received(
            None, _pbl_temps_hex(p1_target=170, p1_temp=960, is_fahrenheit=True)
        )
        assert received[-1]["p1Target"] is None

        # Accept 165 again, then verify status-only power-off clears state & resets.
        await pb._on_state_received(
            None, _pbl_temps_hex(p1_target=165, p1_temp=100, is_fahrenheit=True)
        )
        assert received[-1]["p1Target"] == 165
        with mock.patch.object(
            conn,
            "send_command",
            AsyncMock(return_value={"sc_11": _pbl_status_hex(module_is_on=False)}),
        ):
            off_delta = await pb.get_state()
        assert off_delta["moduleIsOn"] is False
        assert "p1Target" not in off_delta
        assert pb._state["p1Target"] is None
        assert await pb.get_probe_targets() == {}

        # A temps-only frame arriving while powered off does not re-accept stale target.
        await pb._on_state_received(
            None, _pbl_temps_hex(p1_target=165, p1_temp=100, is_fahrenheit=True)
        )
        assert received[-1]["p1Target"] is None

        # Combined power-off + stale temps also suppresses p1Target without bouncing.
        await pb._on_state_received(
            _pbl_status_hex(module_is_on=True),
            _pbl_temps_hex(p1_target=165, p1_temp=100, is_fahrenheit=True),
        )
        assert received[-1]["p1Target"] == 165
        await pb._on_state_received(
            _pbl_status_hex(module_is_on=False),
            _pbl_temps_hex(p1_target=165, p1_temp=100, is_fahrenheit=True),
        )
        assert received[-1]["moduleIsOn"] is False
        assert received[-1]["p1Target"] is None

        # After power-off reset, 50F is suppressed even when p1Temp < 50F.
        await pb._on_state_received(
            _pbl_status_hex(module_is_on=True),
            _pbl_temps_hex(p1_target=50, p1_temp=40, is_fahrenheit=True),
        )
        assert received[-1]["p1Target"] is None

        # Status-only power-off via _on_state_received notifies subscribers with None.
        await pb._on_state_received(
            None, _pbl_temps_hex(p1_target=165, p1_temp=100, is_fahrenheit=True)
        )
        assert received[-1]["p1Target"] == 165
        await pb._on_state_received(_pbl_status_hex(module_is_on=False), None)
        assert received[-1]["moduleIsOn"] is False
        assert received[-1]["p1Target"] is None
    finally:
        await pb.stop()


@pytest.mark.asyncio
async def test_pbl_p1_target_workaround_celsius_and_get_state(conn: FakeTransport):
    """PBL workaround handles Celsius conversion and applies in get_state()."""
    pb = api.PitBoss(conn, "PB1150PS2", password=conn.password)
    await pb.start()
    try:
        # Initial 10C == floor((50 - 32) / 1.8) is suppressed even when p1Temp < 10C.
        with mock.patch.object(
            conn,
            "send_command",
            AsyncMock(
                return_value={
                    "sc_11": _pbl_status_hex(module_is_on=True),
                    "sc_12": _pbl_temps_hex(
                        p1_target=10, p1_temp=5, is_fahrenheit=False
                    ),
                }
            ),
        ):
            state = await pb.get_state()
        assert state["p1Target"] is None

        # Non-5F-aligned Celsius target (63C) stays valid without flickering
        # when p1Temp rises above 63C, and maps to 150F (requiring ceil, not floor).
        with mock.patch.object(
            conn,
            "send_command",
            AsyncMock(
                return_value={
                    "sc_12": _pbl_temps_hex(
                        p1_target=63, p1_temp=20, is_fahrenheit=False
                    ),
                }
            ),
        ):
            state = await pb.get_state()
        assert state["p1Target"] == 63

        await pb._on_state_received(
            None, _pbl_temps_hex(p1_target=63, p1_temp=70, is_fahrenheit=False)
        )
        assert pb._state["p1Target"] == 63

        # Switching to Fahrenheit with matching 150F keeps target valid even if
        # p1Temp has exceeded 150F, and reports in Fahrenheit (150).
        await pb._on_state_received(
            None, _pbl_temps_hex(p1_target=150, p1_temp=160, is_fahrenheit=True)
        )
        assert pb._state["p1Target"] == 150

        # Switching back to Celsius with matching 65C reports in Celsius (65).
        await pb._on_state_received(
            None, _pbl_temps_hex(p1_target=65, p1_temp=80, is_fahrenheit=False)
        )
        assert pb._state["p1Target"] == 65

        # Powering off from Celsius resets default unit back to Fahrenheit (50F),
        # so restarting in Celsius suppresses 10C even when p1Temp < 10C.
        await pb._on_state_received(_pbl_status_hex(module_is_on=False), None)
        await pb._on_state_received(
            _pbl_status_hex(module_is_on=True),
            _pbl_temps_hex(p1_target=10, p1_temp=5, is_fahrenheit=False),
        )
        assert pb._state["p1Target"] is None
    finally:
        await pb.stop()


@pytest.mark.asyncio
async def test_pbl_p1_target_workaround_not_applied_to_other_boards(
    conn: FakeTransport,
):
    """Non-PBL boards (including PBL2/PBL3) do not suppress initial p1Target=50."""
    pb = api.PitBoss(conn, "PB850DX", control_board="PBL2")
    await pb.start()
    try:
        await pb._on_state_received(
            None, _pbl_temps_hex(p1_target=50, p1_temp=70, is_fahrenheit=True)
        )
        assert pb._state["p1Target"] == 50
    finally:
        await pb.stop()


@pytest.mark.asyncio
async def test_pbk_get_state_subscribe_and_clear_notification(conn: FakeTransport):
    """`PitBoss` parses `PBK` (`PB22KAMZ`) via `parse_device_status` and binds `clear-notification`."""
    from pytboss import testing

    pb = api.PitBoss(conn, "PB22KAMZ", password=conn.password)
    await pb.start()
    received: list[grills.StateDict] = []
    await pb.subscribe_state(lambda s: received.append(dict(s)))  # type: ignore[arg-type]

    try:
        fe0b = testing.status_frame(
            pb.spec,
            moduleIsOn=True,
            isFahrenheit=True,
            grillTemp=225,
            smokerActTemp=210,
            p1Temp=150,
            p2Temp=165,
            p1Target=190,
            p2Target=200,
            fanState=True,
        )
        fe0c = testing.temperatures_frame(
            pb.spec,
            isFahrenheit=True,
            grillTemp=225,
            grillSetTemp=250,
            smokerActTemp=210,
            p1Temp=150,
            p2Temp=165,
            p1Target=190,
            p2Target=200,
        )

        # `get_state()` merges both frames and returns projected StateDict.
        with mock.patch.object(
            conn,
            "send_command",
            AsyncMock(return_value={"sc_11": fe0b, "sc_12": fe0c}),
        ):
            state = await pb.get_state()
        assert state["moduleIsOn"] is True
        assert state["grillTemp"] == 225
        assert state["grillSetTemp"] == 250
        assert state["p1Temp"] == 150
        assert state["p1Target"] == 190
        assert state["fanState"] is True

        sent_commands: list[str] = []

        async def record_send(method: str, params: dict, *, timeout=None):
            if method == "PB.GetTime":
                return {"time": 100}
            assert method == "PB.SendMCUCommand"
            sent_commands.append(params["command"])
            return None

        with mock.patch.object(conn, "send_command", side_effect=record_send):
            # `clear_notification` uses cached `_device_status` for probe dismiss vs reset.
            await pb.clear_notification(
                api.NotificationFlag.PROBE_1_TEMPERATURE_REACHED
            )
            await pb.clear_notification(
                api.NotificationFlag.PROBE_1_TEMPERATURE_REACHED, reset=True
            )
            await pb.clear_notification(api.NotificationFlag.HIGH_TEMPERATURE_ALERT)
            await pb.clear_notification(
                api.NotificationFlag.LOW_TEMPERATURE_ALERT, reset=True
            )

            # Unsupported or combined flags return "" from JS -> UnsupportedOperation.
            for unsupported in (
                api.NotificationFlag.READY_ALERT,
                api.NotificationFlag.GRILL_TEMPERATURE_REACHED,
                api.NotificationFlag.PROBE_1_TEMPERATURE_REACHED
                | api.NotificationFlag.PROBE_2_TEMPERATURE_REACHED,
            ):
                with pytest.raises(UnsupportedOperation):
                    await pb.clear_notification(unsupported)

            # Other PBK commands work end-to-end.
            await pb.set_fan_speed(50)
            await pb.set_low_temp_alert(150)
            await pb.set_high_temp_alert(350)

        assert sent_commands == [
            "FE0502010900FF",
            "FE0502000000FF",
            "FE220101FF",
            "FE220000FF",
            "FE2132FF",
            "FE22020096FF",
            "FE2203015eFF",
        ]

        # Probe 2 dismiss/reset.
        sent_commands.clear()
        with mock.patch.object(conn, "send_command", side_effect=record_send):
            await pb.clear_notification(
                api.NotificationFlag.PROBE_2_TEMPERATURE_REACHED
            )
            await pb.clear_notification(
                api.NotificationFlag.PROBE_2_TEMPERATURE_REACHED, reset=True
            )
        assert sent_commands == ["FE0503020000FF", "FE0503000000FF"]

        # `_on_state_received` incrementally merges and clears unplugged probes.
        fe0c_unplugged = testing.temperatures_frame(
            pb.spec,
            isFahrenheit=True,
            grillTemp=230,
            grillSetTemp=250,
            p1Temp=960,
            p2Temp=170,
            p1Target=0,
            p2Target=200,
        )
        await pb._on_state_received(None, fe0c_unplugged)
        assert len(received) == 1
        assert received[0]["grillTemp"] == 230
        assert received[0]["grillSetTemp"] == 250
        assert received[0]["moduleIsOn"] is True
        assert received[0]["p1Temp"] is None
        assert received[0]["p1Target"] is None
        assert received[0]["p2Temp"] == 170

        # Malformed payloads do not fire callbacks or clobber `_device_status`.
        prev_status = pb._device_status
        await pb._on_state_received("FE0B00", "FE0C00")
        assert len(received) == 1
        assert pb._device_status == prev_status

        # Empty `get_state()` returns `{}` without clobbering existing state.
        with mock.patch.object(
            conn,
            "send_command",
            AsyncMock(return_value={"sc_11": "", "sc_12": ""}),
        ):
            assert await pb.get_state() == {}
        assert pb._device_status == prev_status
    finally:
        await pb.stop()


@pytest.mark.asyncio
async def test_pbk_clear_notification_before_status_and_whitespace(
    conn: FakeTransport,
):
    """`clear_notification` works before any status packet and rejects whitespace."""
    pb = api.PitBoss(conn, "PB22KAMZ", password=conn.password)
    await pb.start()
    sent_commands: list[str] = []

    async def record_send(method: str, params: dict, *, timeout=None):
        if method == "PB.GetTime":
            return {"time": 100}
        sent_commands.append(params["command"])
        return None

    try:
        with mock.patch.object(conn, "send_command", side_effect=record_send):
            # Alert dismiss works with no prior status; probe dismiss falls back to 0.
            await pb.clear_notification(api.NotificationFlag.HIGH_TEMPERATURE_ALERT)
            await pb.clear_notification(
                api.NotificationFlag.PROBE_1_TEMPERATURE_REACHED
            )
            assert sent_commands == ["FE220101FF", "FE0502000000FF"]

            # Whitespace-only command output raises UnsupportedOperation.
            pb.spec.control_board.commands["clear-notification"] = grills.Command(
                "clear-notification", None, 'return "   ";'
            )
            with pytest.raises(UnsupportedOperation):
                await pb.clear_notification(api.NotificationFlag.HIGH_TEMPERATURE_ALERT)
    finally:
        await pb.stop()


def test_top_level_iot_device_status_exports():
    """`pytboss` exports `IOTDeviceStatus` and its nested TypedDict types."""
    import pytboss

    assert pytboss.IOTDeviceStatus is grills.IOTDeviceStatus
    assert pytboss.IOTTemperature is grills.IOTTemperature
    assert pytboss.IOTProbeStatus is grills.IOTProbeStatus
    assert pytboss.IOTRecipeStatus is grills.IOTRecipeStatus
    assert pytboss.IOTTimerStatus is grills.IOTTimerStatus


@pytest.mark.asyncio
async def test_device_status_public_api_next_gen(conn: FakeTransport):
    """`device_status`, `get_device_status()`, and `subscribe_device_status()` work on next-gen boards."""
    from pytboss import testing

    pb = api.PitBoss(conn, "PB22KAMZ", password=conn.password)
    assert pb.device_status is None

    sync_received: list[grills.IOTDeviceStatus] = []
    async_received: list[grills.IOTDeviceStatus] = []
    state_received: list[grills.StateDict] = []

    def sync_cb(status: grills.IOTDeviceStatus) -> None:
        sync_received.append(status)

    async def async_cb(status: grills.IOTDeviceStatus) -> None:
        async_received.append(status)

    await pb.subscribe_state(lambda s: state_received.append(dict(s)))  # type: ignore[arg-type]
    await pb.subscribe_device_status(sync_cb)
    await pb.subscribe_device_status(async_cb)
    await pb.start()
    try:
        assert pb.device_status is None

        fe0b = testing.status_frame(
            pb.spec,
            moduleIsOn=True,
            isFahrenheit=True,
            grillTemp=225,
            smokerActTemp=210,
            p1Temp=150,
            p2Temp=165,
            p1Target=190,
            p2Target=200,
            fanState=True,
        )
        fe0c = testing.temperatures_frame(
            pb.spec,
            isFahrenheit=True,
            grillTemp=225,
            grillSetTemp=250,
            smokerActTemp=210,
            p1Temp=150,
            p2Temp=165,
            p1Target=190,
            p2Target=200,
        )

        # `get_device_status()` fetches via `PB.GetState`, updates state, and returns a copy.
        with mock.patch.object(
            conn,
            "send_command",
            AsyncMock(return_value={"sc_11": fe0b, "sc_12": fe0c}),
        ):
            fetched = await pb.get_device_status()
        assert fetched is not None
        assert fetched["mode"] != grills.IOTDeviceMode.OFF
        assert fetched["statusFlags"] & grills.IOTStatusFlags.FAN_STATE
        assert fetched["grillTemp"]["temperature"] == 225
        assert fetched["grillTemp"]["setPoint"] == 250
        assert fetched["temperatureUnit"] == "F"
        assert pb._state["grillTemp"] == 225
        assert pb._state["fanState"] is True
        # `get_device_status()` does not fire push subscribers (mirrors `get_state()`).
        assert sync_received == []
        assert async_received == []
        assert state_received == []

        # Mutating the returned dict or `pb.device_status` (including nested
        # `probes` entries) does not affect internal state.
        fetched["grillTemp"]["temperature"] = 999
        fetched["mode"] = grills.IOTDeviceMode.OFF
        fetched["probes"][0]["temperature"] = 999
        cached = pb.device_status
        assert cached is not None
        assert cached["grillTemp"]["temperature"] == 225
        assert cached["mode"] != grills.IOTDeviceMode.OFF
        assert cached["probes"][0]["temperature"] == 150
        cached["grillTemp"]["temperature"] = 888
        cached["probes"][0]["temperature"] = 888
        cached_again = pb.device_status
        assert cached_again is not None
        assert cached_again["grillTemp"]["temperature"] == 225
        assert cached_again["probes"][0]["temperature"] == 150

        # `get_state()` also refreshes `pb.device_status`.
        fe0c_polled = testing.temperatures_frame(
            pb.spec,
            isFahrenheit=True,
            grillTemp=230,
            grillSetTemp=250,
            p1Temp=152,
            p2Temp=167,
            p1Target=190,
            p2Target=200,
        )
        with mock.patch.object(
            conn,
            "send_command",
            AsyncMock(return_value={"sc_11": "", "sc_12": fe0c_polled}),
        ):
            polled_state = await pb.get_state()
        assert polled_state["grillTemp"] == 230
        polled_ds = pb.device_status
        assert polled_ds is not None
        assert polled_ds["grillTemp"]["temperature"] == 230

        # Empty `PB.GetState` returns `None` without clobbering cached `device_status`.
        with mock.patch.object(
            conn,
            "send_command",
            AsyncMock(return_value={"sc_11": "", "sc_12": ""}),
        ):
            assert await pb.get_device_status() is None
        assert pb.device_status == polled_ds

        # Pushed updates invoke both sync and async `subscribe_device_status` callbacks.
        fe0c_next = testing.temperatures_frame(
            pb.spec,
            isFahrenheit=True,
            grillTemp=240,
            grillSetTemp=250,
            p1Temp=155,
            p2Temp=170,
            p1Target=190,
            p2Target=200,
        )
        await pb._on_state_received(None, fe0c_next)
        assert len(sync_received) == 1
        assert len(async_received) == 1
        assert sync_received[0]["grillTemp"]["temperature"] == 240
        assert async_received[0]["grillTemp"]["temperature"] == 240
        # Subscribers share one copy per update, isolated from `pb.device_status`.
        sync_received[0]["grillTemp"]["temperature"] = 777
        latest = pb.device_status
        assert latest is not None
        assert latest["grillTemp"]["temperature"] == 240

        # Malformed payloads do not fire callbacks or overwrite `device_status`.
        await pb._on_state_received("FE0B00", "FE0C00")
        assert len(sync_received) == 1
        assert len(async_received) == 1
        assert pb.device_status == latest
    finally:
        await pb.stop()


@pytest.mark.asyncio
async def test_device_status_public_api_legacy_board(conn: FakeTransport):
    """Legacy boards return `None` from `device_status` and `get_device_status()` and never fire callbacks."""
    pb = api.PitBoss(conn, "PBV4PS2", password=conn.password)
    received: list[grills.IOTDeviceStatus] = []
    await pb.subscribe_device_status(received.append)
    await pb.start()
    try:
        assert pb.device_status is None
        with mock.patch.object(conn, "send_command", AsyncMock()) as mock_send:
            assert await pb.get_device_status() is None
            mock_send.assert_not_awaited()

        await pb._on_state_received(
            "FE0B01070001080001070509060009060009060009060001000000000000000100000000000000000100FF",
            None,
        )
        assert pb.device_status is None
        assert received == []
    finally:
        await pb.stop()


@pytest.mark.asyncio
async def test_subscribe_device_status_error_isolation_and_ordering(
    conn: FakeTransport,
):
    """Subscriber errors are isolated and concurrent updates preserve per-update ordering."""
    from pytboss import testing

    pb = api.PitBoss(conn, "PB22KAMZ", password=conn.password)
    await pb.start()

    events: list[str] = []
    first_state_started = asyncio.Event()
    release_first_state = asyncio.Event()

    async def slow_state_cb(state: grills.StateDict) -> None:
        temp = state.get("grillTemp")
        events.append(f"state1:{temp}")
        if temp == 225:
            first_state_started.set()
            await release_first_state.wait()

    def second_state_cb(state: grills.StateDict) -> None:
        events.append(f"state2:{state.get('grillTemp')}")

    def failing_ds_cb(_status: grills.IOTDeviceStatus) -> None:
        raise RuntimeError("boom")

    async def tracking_ds_cb(status: grills.IOTDeviceStatus) -> None:
        temp = status["grillTemp"]["temperature"]
        # `pb.device_status` must match the update being dispatched (no torn
        # read from a concurrent queued update) and must not deadlock.
        cached = pb.device_status
        assert cached is not None
        assert cached["grillTemp"]["temperature"] == temp
        events.append(f"ds:{temp}")

    await pb.subscribe_state(slow_state_cb)
    await pb.subscribe_state(second_state_cb)
    await pb.subscribe_device_status(failing_ds_cb)
    await pb.subscribe_device_status(tracking_ds_cb)

    try:
        frame1 = testing.temperatures_frame(
            pb.spec, isFahrenheit=True, grillTemp=225, grillSetTemp=250
        )
        frame2 = testing.temperatures_frame(
            pb.spec, isFahrenheit=True, grillTemp=235, grillSetTemp=250
        )

        task1 = asyncio.create_task(pb._on_state_received(None, frame1))
        await first_state_started.wait()
        task2 = asyncio.create_task(pb._on_state_received(None, frame2))
        await asyncio.sleep(0)
        release_first_state.set()
        await asyncio.gather(task1, task2)

        assert events == [
            "state1:225",
            "state2:225",
            "ds:225",
            "state1:235",
            "state2:235",
            "ds:235",
        ]
    finally:
        await pb.stop()
