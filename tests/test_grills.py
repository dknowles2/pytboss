import builtins
import copy
import dataclasses
import re
import threading
from contextlib import contextmanager
from math import floor

import pytest
from dukpy import JSRuntimeError

from pytboss import grills as grills_lib
from pytboss import testing
from pytboss.exceptions import InvalidGrill

TEMPERATURE_FIELDS = (
    "p1Target",
    "p2Target",
    "p1Temp",
    "p2Temp",
    "p3Temp",
    "p4Temp",
    "grillSetTemp",
    "grillTemp",
    "smokerActTemp",
)


def f_to_c(temp: int) -> int:
    """Converts a temperature from Fahrenheit to Celsius."""
    if temp is None:
        return temp
    return floor((temp - 32) / 1.8)


class TestCommand:
    def test_call_func(self):
        cmd = grills_lib.Command("my-command", None, "return formatHex(arguments[0]);")
        assert cmd(11) == "0b"

    def test_call_hex(self):
        cmd = grills_lib.Command("my-command", "0C", None)
        assert cmd() == "0C"

    @pytest.mark.parametrize(
        "cmd_dict,want",
        (
            ({"slug": "my-command", "hexadecimal": "0C"}, "0C"),
            ({"slug": "my-command", "function": "return '0C';"}, "0C"),
        ),
        ids=("hex", "function"),
    )
    def test_from_dict_omits_the_key_it_does_not_use(self, cmd_dict, want):
        """The code makes a command from a hex string or a JS function, never from both.

        grills.json keeps only the key that is used. The other key is missing. It
        is not present with a null value.
        """
        assert grills_lib.Command.from_dict(cmd_dict)() == want


class TestController:
    # The names must start with `test_`. If not, pytest finds no tests in
    # this class. Before, the two tests always passed, because they never ran.
    def test_parse_status(self):
        ctrl = grills_lib.ControlBoard("PBx", {}, "return {'foo': message}", None)
        assert ctrl.parse_status("bar") == {"foo": "bar"}

    def test_parse_temperatures(self):
        ctrl = grills_lib.ControlBoard("PBx", {}, "", "return {'foo': message}")
        assert ctrl.parse_temperatures("bar") == {"foo": "bar"}


class JSFunc:
    def __init__(self, js: str):
        self._js = js

    def __str__(self):
        return "\n".join(
            f"{i:3} {line}" for i, line in enumerate(self._js.splitlines())
        )

    def _live(self):
        """Returns the JavaScript code without the parts that are commented out."""
        js = re.sub(r"/\*.*?\*/", "", self._js, flags=re.DOTALL)
        return re.sub(r"//.*", "", js)

    def converts_to_celsius(self):
        """Returns True if this code changes Fahrenheit to Celsius itself.

        Most control boards change the unit internally, and send values in the
        unit of the grill. Some boards always send Fahrenheit, and use an ftoc()
        function in their JavaScript. Read this from the code. Do not keep a list
        of board names. An update of the model data can add a board that changes
        the unit. Also, the two functions of one board are not always the same:
        PBL3 changes the unit in its temperatures reply, but not in its status
        reply.

        Only code that is not commented out has an effect. PBL2 has the same
        conversion code as PBL3, but all of it is commented out. That is the
        difference between the two boards.
        """
        return "ftoc" in self._live()

    def has_key(self, k, ignore_comments=True):
        """Returns True if the code sends `k`.

        With `ignore_comments`, this checks if code that is not commented out
        sets `k` in the object that it returns. Two simpler checks give
        incorrect results:

        * Refuse each key that occurs in a comment. Some functions parse a
          field and also name it in a block that is commented out. PBL2
          comments out a full conversion block that contains p4Temp, but it
          does parse p4Temp. If the test ignored these fields, it would make a
          message with no bytes for that field, and all positions after it
          would move.
        * Find the key in the source without comments. LFS comments out
          p1Target in its object, but still has the line
          `status.p1Target = ftoc(status.p1Target)`. That line changes an
          undefined value, and sends nothing.

        Without `ignore_comments`, this checks if the message has bytes for
        `k`. A field that is commented out still has bytes.
        """
        if not ignore_comments:
            return k in self._js
        return re.search(rf"\b{k}\s*:", self._live()) is not None


@contextmanager
def debug_js(js: JSFunc):
    try:
        yield
    except AssertionError:
        print(js)
        raise


class Message:
    def __init__(self) -> None:
        self._data: list[str] = []
        self._idx: dict[str, int] = {}

    def __str__(self) -> str:
        return "".join(self._data)

    def __contains__(self, k: str) -> bool:
        return k in self._idx

    def __setitem__(self, k: str, v: str) -> None:
        if k not in self:
            raise KeyError(f"{k} not in Message")
        self._data[self._idx[k]] = v

    def add(self, k: str, v: str) -> None:
        if k in self:
            raise KeyError(f"{k} already in Message")
        self._idx[k] = len(self._data)
        self._data.append(v)


def idfn(arg):
    if isinstance(arg, grills_lib.Grill):
        grill = arg
        return f"{grill.control_board.name} {grill.name}"


def all_variants() -> list[grills_lib.Grill]:
    """Returns each pair of model and control board, not one entry for each model.

    Some models are sold with two board generations. get_grills() without a
    filter gives each model one time, so that a list of supported models has no
    duplicates. Thus, the tests would not test the second board.
    """
    boards = {g["control_board"]["name"] for g in grills_lib._get_grills().values()}
    return [grill for board in sorted(boards) for grill in grills_lib.get_grills(board)]


def legacy_variants() -> list[grills_lib.Grill]:
    """Returns variants that use legacy `status_function`/`temperature_function`."""
    return [grill for grill in all_variants() if grill.control_board._status_js_func]


class TestGetGrills:
    def test_plain(self):
        """Tests the three things that this function does, not only that it returned rows.

        `assert len(grills) > 0` passed also when the three things did not
        work. REVIEW.md warns about this type of test. It was the only test for
        the main entry point of the library.
        """
        grills = list(grills_lib.get_grills())
        assert len(grills) > 0

        # Models that are sold with two board generations have one entry for
        # each board in the data. Without a `control_board`, the function gives
        # each model one time. Thus, a list of all supported models has no
        # duplicates.
        names = [g.name for g in grills]
        assert len(names) == len(set(names))

        # Names that are in the data, but that the library cannot control.
        for unsupported in grills_lib.UNSUPPORTED_MODELS:
            assert unsupported not in names

        # Disabled entries (such as cloud-side copy rows) are excluded.
        assert all(g.json.get("enabled") is not False for g in grills)
        assert "PB850DX (Copy)" not in names

        # A board with neither a legacy status function nor a next-gen
        # device_status_function cannot parse status. Thus, get_grills omits it.
        assert all(
            g.control_board._status_js_func or g.control_board.has_device_status_parser
            for g in grills
        )
        assert "PB22KAMZ" in names
        for bytecode_only in ("PB1300CST3", "PB1300MR", "PB1300CS3", "PBV5P3"):
            assert bytecode_only not in names

    def test_with_control_board(self):
        """Tests that the filter works. This is the only thing that this function does here.

        The previous check (that the function returned some grills) passed
        also when the function ignored the argument.
        """
        grills = list(grills_lib.get_grills("PBL"))
        assert len(grills) > 0
        assert {g.control_board.name for g in grills} == {"PBL"}

        # Also check that the filter removes models, and does not return all
        # of them. The models of a different board are a different set, which
        # is not empty.
        other = list(grills_lib.get_grills("PBM"))
        assert other
        assert {g.name for g in other}.isdisjoint({g.name for g in grills})

    @pytest.mark.parametrize("grill", all_variants(), ids=idfn)
    def test_js_commands(self, grill: grills_lib.Grill):
        for cmd in grill.control_board.commands.values():
            cmd(11)

    @pytest.mark.parametrize("grill", all_variants(), ids=idfn)
    def test_has_mpc_is_a_bool(self, grill: grills_lib.Grill):
        """The vendor sends has_mpc as 0 or 1. The library gives it as a bool.

        Use `is`, not `==`. With `==`, 0 and 1 also pass, and nobody would see
        that the value is an int.
        """
        assert grill.has_mpc is True or grill.has_mpc is False

    @pytest.mark.parametrize("grill", legacy_variants(), ids=idfn)
    def test_parse_temperatures(self, grill: grills_lib.Grill):
        assert grill.control_board._temperatures_js_func is not None
        js = JSFunc(grill.control_board._temperatures_js_func)
        dropped = grills_lib.DROPPED_TEMPERATURE_FIELDS.get(
            grill.control_board.name, frozenset()
        )
        # The layout is in `pytboss.testing`, so that there is only one copy.
        # This test checks the same function that callers use to make their
        # state. This test decides what result to *expect*.
        frame = testing.temperatures_frame(grill)
        temps = grill.control_board.parse_temperatures(frame)
        want = {
            "p1Temp": 161,
            "p2Temp": 162,
            "p3Temp": 163,
            "grillSetTemp": 225,
            "grillTemp": 215,
            "isFahrenheit": True,
        }
        if js.has_key("p1Target"):
            want["p1Target"] = 191
        if js.has_key("p2Target"):
            want["p2Target"] = 192
        if js.has_key("p4Temp") and "p4Temp" not in dropped:
            want["p4Temp"] = 164
        if js.has_key("smokerActTemp") and "smokerActTemp" not in dropped:
            want["smokerActTemp"] = 210

        with debug_js(js):
            assert temps == dict(want)

            status = grill.control_board.parse_temperatures(
                testing.temperatures_frame(grill, isFahrenheit=False)
            )
            assert status is not None
            for key in TEMPERATURE_FIELDS:
                if key not in want:
                    continue

                temp = want[key]
                if grill.control_board.name == "PBVA" and key == "grillSetTemp":
                    # PBVA converts setpoints using its own lookup table
                    # (225 F -> 105 C) rather than floor((f - 32) / 1.8).
                    temp = 105
                elif js.converts_to_celsius():
                    temp = f_to_c(want[key])
                assert status[key] == temp, f"{key}: {status[key]} != {temp}"  # type: ignore[literal-required]

    @pytest.mark.parametrize("grill", legacy_variants(), ids=idfn)
    def test_parse_state(self, grill: grills_lib.Grill):
        assert grill.control_board._status_js_func is not None
        js = JSFunc(grill.control_board._status_js_func)
        # See `test_parse_temperatures`. There is one copy of the layout, in
        # the function that callers use. The checks below test it.
        frame = testing.status_frame(grill)
        status = grill.control_board.parse_status(frame)
        want = {
            "moduleIsOn": True,
            "err1": False,
            "err2": False,
            "err3": False,
            "highTempErr": False,
            "fanErr": False,
            "hotErr": False,
            "motorErr": False,
            "noPellets": False,
            "fanState": False,
            "hotState": False,
            "motorState": False,
            "lightState": False,
            "recipeStep": 1,
            "recipeTime": 15179,
        }
        if js.has_key("erL"):
            want["erL"] = False
        if js.has_key("primeState"):
            want["primeState"] = False
        # Most boards send probe temperatures only in the FE0C reply. Some
        # boards also parse them from the FE0B status message.
        if js.has_key("isFahrenheit"):
            want["isFahrenheit"] = True
        if js.has_key("p1Target"):
            want["p1Target"] = 191
        if js.has_key("p1Temp"):
            want["p1Temp"] = 161
            want["p2Temp"] = 162
            want["p3Temp"] = 163
        if js.has_key("p4Temp"):
            want["p4Temp"] = 164

        with debug_js(js):
            assert status == dict(want)

            status = grill.control_board.parse_status(
                testing.status_frame(grill, condGrillTemp="02")
            )
            assert status is not None
            assert "grillSetTemp" not in status

            error_keys = ["err1", "err2", "err3"]
            error_keys += ["highTempErr", "fanErr", "hotErr", "motorErr"]
            error_keys += ["noPellets", "erL"]
            status = grill.control_board.parse_status(
                testing.status_frame(
                    grill, **{k: True for k in error_keys if js.has_key(k, False)}
                )
            )
            assert status is not None
            for key in error_keys:
                if key in status:
                    assert status[key]  # type: ignore[literal-required]

            status = grill.control_board.parse_status(
                testing.status_frame(grill, isFahrenheit=False)
            )
            assert status is not None
            for key in TEMPERATURE_FIELDS:
                if key not in want:
                    continue
                temp = want[key]
                if js.converts_to_celsius():
                    temp = f_to_c(want[key])
                assert status[key] == temp, f"{key}: {status[key]} != {temp}"  # type: ignore[literal-required]


class TestGetGrill:
    def test_valid(self):
        grill = grills_lib.get_grill("PBV4PS2")
        assert grill is not None
        assert grill.name == "PBV4PS2"

    def test_invalid(self):
        with pytest.raises(InvalidGrill):
            grills_lib.get_grill("unknown-grill")


def test_converts_to_celsius_reads_the_routine():
    """Only code that is not commented out has an effect."""
    converting = grills_lib.ControlBoard(
        "PBx", {}, "", "var ftoc = function (t) { return t; };"
    )
    assert converting.converts_temperatures_to_celsius is True

    commented = grills_lib.ControlBoard(
        "PBx", {}, "", "/* var ftoc = function (t) { return t; }; */"
    )
    assert commented.converts_temperatures_to_celsius is False

    line_commented = grills_lib.ControlBoard(
        "PBx", {}, "", "// var ftoc = function (t) { return t; };"
    )
    assert line_commented.converts_temperatures_to_celsius is False


def test_converts_to_celsius_is_per_routine():
    """The two functions of one board can be different. PBL3 is a real example."""
    board = grills_lib.ControlBoard("PBx", {}, "return {};", "ftoc(1);")
    assert board.converts_temperatures_to_celsius is True
    assert board.converts_status_to_celsius is False


def _board(name: str) -> grills_lib.ControlBoard:
    return next(
        g.control_board for g in grills_lib.get_grills() if g.control_board.name == name
    )


def test_emits_reads_the_routines():
    """A field is sent if code that is not commented out in one of the two functions sets its key."""
    board = grills_lib.ControlBoard(
        "PBx", {}, "return {inStatus: 1};", "return {inTemps: 2};"
    )
    assert board.emits("inStatus") is True
    assert board.emits("inTemps") is True
    assert board.emits("neither") is False

    commented = grills_lib.ControlBoard(
        "PBx", {}, "return {/* gone: 1 */};", "// gone: 2"
    )
    assert commented.emits("gone") is False

    # This is the real LFS code. The object is commented out, but a line that
    # is not commented out still sets the field. That line changes an
    # undefined value, and sends nothing.
    lfs_shape = grills_lib.ControlBoard(
        "PBx", {}, "var s = {/* p1Target: x */}; s.p1Target = ftoc(s.p1Target);", ""
    )
    assert lfs_shape.emits("p1Target") is False


def test_emits_on_the_real_boards():
    """The board differences that callers use to make decisions."""
    assert _board("PBL").emits("erL") is True
    for name in ("PBM", "PBM2"):  # Their code has no erL.
        assert _board(name).emits("erL") is False


def test_emits_respects_the_dropped_fields():
    """A field that the code removes after parsing is never sent.

    The LBL functions set smokerActTemp in the two replies, but the code
    removes it from both. The code removes grillTemp only from the status.
    It still comes in the temperatures reply.
    """
    board = _board("LBL")
    assert board.emits("smokerActTemp") is False
    assert board.emits("grillTemp") is True


@contextmanager
def _count_js_reads():
    """Counts the reads of the dukpy runtime `.js` files."""
    reads: list[str] = []
    real_open = builtins.open

    def counting_open(path, *args, **kwargs):
        if str(path).endswith(".js"):
            reads.append(str(path))
        return real_open(path, *args, **kwargs)

    builtins.open = counting_open
    try:
        yield reads
    finally:
        builtins.open = real_open


def test_the_interpreter_is_reused_across_parses():
    """A new interpreter for each parse reads three runtime files each time."""
    board = grills_lib.get_grill("PBV4PS2").control_board
    message = "FE0B" + "0" * 60
    board.parse_status(message)  # Make the interpreter of this thread.

    with _count_js_reads() as reads:
        for _ in range(10):
            board.parse_status(message)
    assert reads == []


def test_reuse_does_not_change_the_result():
    board = grills_lib.get_grill("PBV4PS2").control_board
    message = "FE0B" + "0" * 60
    first = board.parse_status(message)
    assert [board.parse_status(message) for _ in range(20)] == [first] * 20


def test_the_interpreter_survives_a_failed_evaluation():
    """One bad message must not break all the parses after it."""
    board = grills_lib.get_grill("PBV4PS2").control_board
    message = "FE0B" + "0" * 60
    expected = board.parse_status(message)

    with pytest.raises(JSRuntimeError):
        grills_lib._run_js("throw new Error('boom');")

    assert board.parse_status(message) == expected


def test_each_thread_gets_its_own_interpreter():
    """`get_grill` runs in `asyncio.to_thread`, so parsing can occur on different threads."""
    board = grills_lib.get_grill("PBV4PS2").control_board
    message = "FE0B" + "0" * 60
    expected = board.parse_status(message)
    results: list[object] = []

    def parse_on_this_thread() -> None:
        results.append(board.parse_status(message))

    threads = [threading.Thread(target=parse_on_this_thread) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert results == [expected] * 4


def test_set_temperature_converts_celsius_when_the_unit_flag_says_so():
    """Boards with an MCU that always uses Fahrenheit change the unit in the command JS.

    The vendor function has the parameters (temp, is_fahrenheit). It changes
    a Celsius value to Fahrenheit only when the flag is `false`. Without the
    flag, the function sends a Celsius setpoint with no change, and the
    board reads it as Fahrenheit.
    """
    # PB1000R1 uses PBV. The temperature code of PBV has ftoc().
    cmd = grills_lib.get_grill("PB1000R1").control_board.commands["set-temperature"]
    assert cmd(225, True) == "FE0501020205FF"  # F mode: no change.
    assert cmd(100, False) == "FE0501020100FF"  # 100C -> 212F, changed to 210.
    assert cmd(100) == "FE0501010000FF"  # No flag: sent with no change, as 100F.


def test_probe_commands_convert_celsius_when_the_unit_flag_says_so():
    # PB1020DX uses PBL3. The probe functions of PBL3 have the same flag.
    board = grills_lib.get_grill("PB1020DX").control_board
    cmd = board.commands["set-probe-1-temperature"]
    assert cmd(160, True) == "FE0502010600FF"  # F mode: no change.
    assert cmd(70, False) == "FE0502010600FF"  # 70C -> 158F, changed to 160.


def test_boards_without_the_unit_flag_ignore_it():
    """The PBL function has one parameter. The second flag must have no effect."""
    cmd = grills_lib.get_grill("PB1600PS1").control_board.commands["set-temperature"]
    assert cmd(110, False) == cmd(110)


def test_frozen_types_are_hashable():
    """`frozen=True` makes the class hashable, but the list and dict fields stopped this.

    The generated `__hash__` used all fields. `commands` and `json` are
    dicts, and `temp_increments` is a list. Thus, `hash(grill)` raised
    `TypeError`. If you used a set to remove duplicate models (the usual
    method for a frozen type), it failed at runtime.
    """
    grills = list(grills_lib.get_grills())
    deduped = set(grills)
    assert len(deduped) == len(grills)  # All models hash, and no two are equal.

    g1 = grills_lib.get_grill("PB1600PS1")
    g2 = grills_lib.get_grill("PB1600PS1")
    assert g1 == g2
    assert hash(g1) == hash(g2)  # Equal objects must have equal hashes.
    assert len({g1, g2}) == 1
    assert hash(g1.control_board) == hash(g2.control_board)


def test_a_truncated_frame_is_rejected_not_parsed_into_a_falsy_state():
    """The vendor check `parts < N` does not work. The code must still refuse a short message.

    On the 14 boards where the check compares the Array object to a number
    (always false), a short message read past its end. It returned a status
    with all fields set to false values. That status went into the stored
    state, and set `moduleIsOn` and all error flags to False. The parse
    must return None.
    """
    cb = grills_lib.get_grill("PB1600PS1").control_board  # PBL: bad check.
    # A full message parses. A message with only the header does not parse.
    full = cb.parse_status(
        "FE0B01060501090101090209060009060002020002020501010000000000000000000101010001"
        "01040C3B1F"
    )
    assert full is not None and full["moduleIsOn"] is True
    assert cb.parse_status("FE0B00000000") is None  # 6 bytes, needs 44
    assert cb.parse_temperatures("FE0C0000") is None  # 4 bytes, needs 27


def test_every_board_accepts_a_frame_at_its_length_threshold():
    """The check must refuse only messages that are really too short."""
    for grill in grills_lib.get_grills():
        cb = grill.control_board
        for js in (cb._status_js_func, cb._temperatures_js_func):
            n = grills_lib._min_frame_bytes(js)
            if n is None:
                continue
            assert not grills_lib._is_truncated("f" * (2 * n), js)  # Minimum: OK.
            assert grills_lib._is_truncated("f" * (2 * n - 2), js)  # Too short.


def test_a_disconnected_probe_reads_none_not_minus_18_on_converting_boards():
    """On the ftoc boards, `ftoc(null)` returned -18 for a disconnected probe.

    `convertTemperature` changes 960 (no value) to null. ftoc checks for
    `undefined` and `960`, but not for `null`. Thus,
    `Math.floor((null - 32) / 1.8)` = -18 (JavaScript uses 0 for null). A
    Celsius grill showed -18 C for each disconnected probe, not None.
    """
    sentinel_frame = "FE0C" + "090600" * 20 + "00"  # All fields are 960.
    for name in ("PBA", "LFS", "PBE", "PBL3", "PBM", "PBM2", "PBT", "PBV", "PBV2"):
        cb = next(
            g.control_board
            for g in grills_lib.get_grills()
            if g.control_board.name == name
        )
        out = cb.parse_temperatures(sentinel_frame)
        assert out is not None and not out["isFahrenheit"]  # The Celsius code ran.
        assert -18 not in out.values(), (
            f"{name}: {[k for k, v in out.items() if v == -18]}"
        )


def test_a_real_temperature_still_converts_after_the_sentinel_fix():
    """The fix must change only the 960 value, not real values."""
    cb = next(
        g.control_board
        for g in grills_lib.get_grills()
        if g.control_board.name == "PBA"
    )
    # p1Temp at position 8 is 225 (F). All the other values are 960.
    frame = "FE0C" + "000000000000020205" + "090600" * 6 + "00"
    out = cb.parse_temperatures(frame)
    assert out is not None
    assert out["p1Temp"] == 107  # 225 F -> 107 C. The fix does not change it.
    assert out["p2Temp"] is None  # The 960 value is now None, not -18.


def _celsius_temps_frame(fahrenheit: int = 212) -> str:
    """A 30-byte FE0C message with `fahrenheit` in the grill and smoker fields, in Celsius mode.

    Each byte holds one decimal digit of the value. Thus, the value must have
    three digits. All temperatures in these fields have three digits.
    """
    parts = ["00"] * 30
    parts[0], parts[1] = "FE", "0C"
    for off in (20, 26):  # smokerActTemp, grillTemp.
        parts[off], parts[off + 1], parts[off + 2] = (
            f"0{digit}" for digit in f"{fahrenheit:03d}"
        )
    parts[29] = "00"  # isFahrenheit = false.
    return "".join(parts)


@pytest.mark.parametrize(
    "fahrenheit,celsius",
    [
        # This value divides with no remainder. Thus, it cannot show the
        # difference between floor and round.
        (212, 100),
        # 181/1.8 = 100.55. The board's ftoc rounds it down to 100, but `round`
        # gives 101. Without this case, somebody could change the code to use
        # `round`, and the tests would still pass. Then smokerActTemp would be
        # one degree different from grillTemp, but they must be the same.
        (213, 100),
    ],
)
def test_smoker_temp_is_converted_to_celsius_like_its_siblings(fahrenheit, celsius):
    """PBA, PBE and PBT change all temperature fields, except p4Temp and smokerActTemp.

    Those two stayed in Fahrenheit, but the other fields of the same reply
    changed to Celsius. Thus, one message had temperatures in two units. On a
    Celsius grill, smokerActTemp was approximately 2 times too high.
    """
    frame = _celsius_temps_frame(fahrenheit)
    for name in ("PBA", "PBE", "PBT"):
        cb = next(
            g.control_board
            for g in grills_lib.get_grills()
            if g.control_board.name == name
        )
        out = cb.parse_temperatures(frame)
        assert out is not None and out["isFahrenheit"] is False
        # grillTemp (changed by the board) and smokerActTemp (changed here) must
        # now be the same: both 212 F -> 100 C.
        assert out["grillTemp"] == celsius
        assert out["smokerActTemp"] == celsius


def test_pbva_does_not_report_the_setpoint_as_probe_4():
    """On PBVA, p4Temp uses the same position as grillSetTemp. The board has two probes.

    The code reads the two fields from bytes 14-16 of the FE0C message. Thus,
    p4Temp showed the grill setpoint as a probe value. The conversion code
    also does not change it. Thus, on a Celsius grill, the incorrect value
    stayed in Fahrenheit, but grillSetTemp was in Celsius.
    """
    cb = grills_lib.get_grill("PBV30DS").control_board
    # One digit in each byte: setpoint 250 F at 14-16, grill 225 F at
    # 17-19, isFahrenheit at 20.
    frame = "FE0C" + "00" * 12 + "020500" + "020205" + "01" + "FF"
    out = cb.parse_temperatures(frame)
    assert out is not None
    assert "p4Temp" not in out
    assert out["grillSetTemp"] == 250

    celsius = cb.parse_temperatures(frame[:-4] + "00" + "FF")
    assert celsius is not None
    assert "p4Temp" not in celsius
    assert celsius["grillSetTemp"] == 120  # 250 F, from the table of the board.


def test_a_fahrenheit_frame_leaves_the_missed_fields_untouched():
    """No second conversion. On a Fahrenheit grill, the value is already correct."""
    frame = _celsius_temps_frame()[:-2] + "01"  # isFahrenheit = true.
    cb = next(
        g.control_board
        for g in grills_lib.get_grills()
        if g.control_board.name == "PBA"
    )
    out = cb.parse_temperatures(frame)
    assert out is not None and out["isFahrenheit"] is True
    assert out["smokerActTemp"] == 212  # Stays in Fahrenheit, which is correct.


def test_an_overridden_model_reports_its_board_s_real_setpoints():
    """pytboss#633: the list for PB1100PSC2 in the model data is not the list of the board.

    The vendor gives the ten-value list that 58 models (most of them PBC or
    PBV) share. The real board has nineteen steps, as the other PBL models
    already have. Thus, users could not select ten of its setpoints with
    `set_grill_temperature()`, which changes the value to the nearest value in
    the list before it sends it.
    """
    grill = grills_lib.get_grill("PB1100PSC2")
    assert grill.temp_increments == [
        180,
        190,
        200,
        210,
        220,
        230,
        240,
        250,
        260,
        270,
        280,
        290,
        300,
        325,
        350,
        375,
        400,
        450,
        500,
    ]

    # The same list as the other models on this board. We did not make up
    # these numbers.
    assert grill.temp_increments == grills_lib.get_grill("PB1150PS2").temp_increments

    # 475F is in the model data, but it is not in this list.
    assert 475 not in grill.temp_increments

    # The raw vendor entry does not change. `grills.json` is generated, and
    # callers use `Grill.json` to get fields that have no attribute.
    assert grill.json["temp_increment"] == "180/200/225/250/300/350/400/450/475/500"


def test_an_override_is_copied_rather_than_shared():
    """Each `Grill` gets its own list, so no caller can change the table."""
    first = grills_lib.get_grill("PB1100PSC2")
    assert first.temp_increments is not None
    first.temp_increments.append(999)

    second = grills_lib.get_grill("PB1100PSC2")
    assert second.temp_increments is not None
    assert 999 not in second.temp_increments


def test_models_without_an_override_still_read_the_catalogue():
    """The override applies only to one model, not to all models."""
    assert "PB1100PSC3" not in grills_lib.TEMP_INCREMENT_OVERRIDES
    grill = grills_lib.get_grill("PB1100PSC3")
    assert grill.temp_increments == [
        int(t) for t in grill.json["temp_increment"].split("/")
    ]


@pytest.mark.parametrize("name", sorted(grills_lib.TEMP_INCREMENT_OVERRIDES))
def test_every_override_names_a_real_model_and_stays_in_its_range(name: str):
    """A key with a spelling mistake would never apply, and there would be no error."""
    grill = grills_lib.get_grill(name)
    increments = grills_lib.TEMP_INCREMENT_OVERRIDES[name]
    assert grill.temp_increments == list(increments)
    assert list(increments) == sorted(increments)
    assert increments[0] == grill.min_temp
    assert increments[-1] == grill.max_temp


@pytest.mark.parametrize("grill", all_variants(), ids=idfn)
def test_new_metadata_fields_match_json_and_are_hashable(grill: grills_lib.Grill):
    """New metadata fields match raw JSON, reject bools for ints, and stay hashable."""
    raw = grill.json
    assert grill.has_recipe_functionality is bool(raw.get("has_recipe_functionality"))
    assert grill.has_fc_functionality is bool(raw.get("has_fc_functionality"))
    assert grill.smoke_mode_temps == grills_lib._parse_temp_steps(
        raw.get("smoke_mode_temps")
    )
    assert grill.smoke_mode_temps_celsius == grills_lib._parse_temp_steps(
        raw.get("smoke_mode_temps_celsius")
    )
    for attr, key in (
        ("fan_mode_min_speed", "fan_mode_min_speed"),
        ("fan_mode_max_speed", "fan_mode_max_speed"),
        ("fan_mode_speed_step", "fan_mode_speed_step"),
    ):
        val = getattr(grill, attr)
        expected = raw.get(key)
        assert val == expected
        assert val is None or (isinstance(val, int) and not isinstance(val, bool))

    pid = grill.control_board.platform_id
    assert pid == raw["control_board"].get("platform_id")
    assert pid is None or (isinstance(pid, int) and not isinstance(pid, bool))

    # Hash and equality contract: two copies of the same grill are equal and hash equal.
    same = grills_lib.Grill.from_dict(raw)
    assert grill == same
    assert hash(grill) == hash(same)
    assert hash(grill.control_board) == hash(same.control_board)


def test_grill_from_dict_parses_smoke_fan_and_platform_fields():
    raw = {
        "name": "PB_TEST",
        "lights": 1,
        "has_mpc": 0,
        "min_temp": 180,
        "max_temp": 500,
        "meat_probes": 2,
        "temp_increment": "180/225/500",
        "celsius_temp_increment": None,
        "has_recipe_functionality": 1,
        "has_fc_functionality": 0,
        "smoke_mode_temps": "150/160/170",
        "smoke_mode_temps_celsius": [65, 70, 75],
        "fan_mode_min_speed": 20,
        "fan_mode_max_speed": 100,
        "fan_mode_speed_step": 5,
        "control_board": {
            "name": "PBL",
            "platform_id": 5,
            "control_board_commands": [],
            "status_function": "return {};",
            "temperature_function": "return {};",
        },
    }
    grill = grills_lib.Grill.from_dict(raw)
    assert grill.celsius_temp_increments == []
    assert grill.has_recipe_functionality is True
    assert grill.has_fc_functionality is False
    assert grill.smoke_mode_temps == [150, 160, 170]
    assert grill.smoke_mode_temps_celsius == [65, 70, 75]
    assert grill.fan_mode_min_speed == 20
    assert grill.fan_mode_max_speed == 100
    assert grill.fan_mode_speed_step == 5
    assert grill.control_board.platform_id == 5

    # Two grills differing only in a hash=False list field compare unequal
    # while sharing the same hash.
    other = grills_lib.Grill.from_dict({**raw, "smoke_mode_temps": "150/160"})
    assert grill != other
    assert hash(grill) == hash(other)


def test_grill_from_dict_omitted_optional_fields_use_defaults():
    raw = {
        "name": "PB_MIN",
        "lights": 0,
        "has_mpc": 0,
        "min_temp": 180,
        "max_temp": 500,
        "meat_probes": 1,
        "temp_increment": "180/500",
        "control_board": {
            "name": "PBL",
            "control_board_commands": [],
            "status_function": "return {};",
            "temperature_function": "return {};",
        },
    }
    grill = grills_lib.Grill.from_dict(raw)
    assert grill.celsius_temp_increments == []
    assert grill.has_recipe_functionality is False
    assert grill.has_fc_functionality is False
    assert grill.smoke_mode_temps == []
    assert grill.smoke_mode_temps_celsius == []
    assert grill.fan_mode_min_speed is None
    assert grill.fan_mode_max_speed is None
    assert grill.fan_mode_speed_step is None
    assert grill.control_board.platform_id is None


@pytest.mark.parametrize(
    "raw,want",
    [
        (None, []),
        ("", []),
        ("150/ 160 /170/", [150, 160, 170]),
        ("150/²/٣/-10/bad/170", [150, 170]),
        ([150, True, False, -5, "160", 170], [150, 170]),
        (123, []),
    ],
)
def test_parse_temp_steps_edge_cases(raw, want):
    assert grills_lib._parse_temp_steps(raw) == want


@pytest.mark.parametrize(
    "raw,want",
    [
        (None, None),
        (True, None),
        (False, None),
        ("5", None),
        (5.0, None),
        (-1, -1),
        (0, 0),
        (500, 500),
    ],
)
def test_optional_int_edge_cases(raw, want):
    result = grills_lib._optional_int(raw)
    assert result == want
    assert (result is None) == (want is None)
    if want is not None:
        assert type(result) is int


def test_grill_from_dict_still_fails_loudly_on_bad_temp_increment():
    raw = {
        "name": "PB_BAD",
        "lights": 0,
        "has_mpc": 0,
        "min_temp": 180,
        "max_temp": 500,
        "meat_probes": 1,
        "temp_increment": "180/bad/500",
        "control_board": {
            "name": "PBL",
            "control_board_commands": [],
            "status_function": "return {};",
            "temperature_function": "return {};",
        },
    }
    with pytest.raises(ValueError):
        grills_lib.Grill.from_dict(raw)


def test_grill_and_control_board_positional_construction_preserved():
    """Adding new fields at the end does not break existing positional callers."""
    board = grills_lib.ControlBoard("PBx", {}, "return {};", "return {};")
    assert board.platform_id is None
    grill = grills_lib.Grill("PB_TEST", board, True, False, 180, 500, 2, [180], {}, [])
    assert grill.has_recipe_functionality is False
    assert grill.has_fc_functionality is False
    assert grill.smoke_mode_temps == []
    assert grill.smoke_mode_temps_celsius == []
    assert grill.fan_mode_min_speed is None
    assert grill.fan_mode_max_speed is None
    assert grill.fan_mode_speed_step is None


def test_iot_device_status_enums():
    import pytboss

    assert pytboss.IOTDeviceMode is grills_lib.IOTDeviceMode
    assert pytboss.IOTErrorFlags is grills_lib.IOTErrorFlags
    assert pytboss.IOTStatusFlags is grills_lib.IOTStatusFlags
    assert pytboss.IOTSmartCookModeFlags is grills_lib.IOTSmartCookModeFlags

    assert {m.name: m.value for m in grills_lib.IOTDeviceMode} == {
        "OFF": 0,
        "STANDBY": 1,
        "GRILL_MODE_PELLET": 2,
        "GRILL_MODE_CHARCOAL": 3,
        "GRILL_MODE_FAN": 4,
        "AUTO_IGNITION": 5,
        "MANUAL_IGNITION": 6,
        "GRIDDLE_MODE": 7,
    }
    assert {k: v.value for k, v in grills_lib.IOTErrorFlags.__members__.items()} == {
        "NONE": 0,
        "FAN_ERR": 1,
        "HOT_ERR": 2,
        "MOTOR_ERR": 4,
        "NO_PELLETS": 8,
        "ER_H": 16,
        "ER_L": 32,
        "RTD_ERR": 64,
        "PELLET_PROBE_ERR": 128,
    }
    assert {k: v.value for k, v in grills_lib.IOTStatusFlags.__members__.items()} == {
        "NONE": 0,
        "FAN_STATE": 1,
        "HOT_STATE": 2,
        "MOTOR_STATE": 4,
        "LIGHT_STATE": 8,
        "PRIME_STATE": 16,
        "SMOKE_STATE": 32,
        "AUTO_IGNITION_STATE": 64,
        "PELLET_SHUTDOWN_STATE": 128,
    }
    assert {
        k: v.value for k, v in grills_lib.IOTSmartCookModeFlags.__members__.items()
    } == {
        "NONE": 0,
        "PROBE_1_SMART": 1,
        "PROBE_2_SMART": 2,
        "PROBE_3_SMART": 4,
        "PROBE_4_SMART": 8,
    }


def test_parse_device_status_not_implemented_and_whitespace_handling():
    for raw_fn, raw_bc in ((None, ""), ("   ", " \t\n "), ("", None)):
        board = grills_lib.ControlBoard.from_dict(
            {
                "name": "PB_LEGACY",
                "control_board_commands": [],
                "status_function": "return {};",
                "temperature_function": "return {};",
                "device_status_function": raw_fn,
                "device_status_bytecode": raw_bc,
            }
        )
        assert board.has_device_status_parser is False
        assert board.device_status_bytecode is None
        with pytest.raises(NotImplementedError):
            board.parse_device_status("FE0B01")

    # Omitted optional keys and positional constructor + hash/equality.
    b1 = grills_lib.ControlBoard("PBx", {}, "return {};", "return {};", 7)
    b2 = grills_lib.ControlBoard("PBx", {}, "return {};", "return {};", 7, "return 1;")
    assert b1 != b2
    assert len({b1, b2}) == 2


def test_parse_device_status_full_parser_and_status_api():
    js_func = """
    // Exercise modern JS syntax (const/let, pellet identifiers, parenthesized
    // expressions, arrow functions) without regex corruption.
    const pellet = 80;
    const isNotUnplugged = (v) => v !== 960;
    if (!parser.startsWith("FE10")) {
        return false;
    }
    const len = parser.parseHex();
    if (len < 13) {
        return false;
    }
    parser.setPosition(2);
    const grillTemp = parser.getTemperature();
    const probe1Temp = parser.get14BitValue();
    const probe2Temp = parser.get14BitValue();
    const modeByte = parser.getByte();
    const unitByte = parser.getByte();
    const flagsByte = parser.getByte();
    const extraByte = parser.getByte();

    const fanOn = (flagsByte & 1) !== 0;
    const lightOn = (flagsByte & 2) !== 0;
    status.mode = modeByte;
    status.pelletLevel = pellet;
    status.temperatureUnit = unitByte === 1 ? "F" : "C";
    status.grillTemp = {
        temperature: unitByte === 1
            ? grillTemp
            : parser.convertFtoC(grillTemp, isNotUnplugged),
        setPoint: parser.convertCtoF(63, isNotUnplugged)
    };
    status.setWiredProbe(1, probe1Temp, 165);
    status.setWiredProbe(2, probe2Temp, 170);
    status.setState(status.States.fanState, fanOn);
    status.setState(status.States.lightState, lightOn);
    status.setError(status.Errors.noPellets, (flagsByte & 4) !== 0);
    status.setNotification(status.Notifications.readyAlert, (flagsByte & 8) !== 0);
    status.setSmartCookModeFlag(1, (flagsByte & 16) !== 0);
    status.griddleSetTemp = status.GriddleSetTemps.medium;
    status.setTimer({ timerId: "main", seconds: extraByte });
    status.setTempAlert("high", 450);
    return true;
    """
    board = grills_lib.ControlBoard.from_dict(
        {
            "name": "PB_NEXTGEN",
            "control_board_commands": [],
            "status_function": None,
            "temperature_function": None,
            "device_status_function": js_func,
            "device_status_bytecode": "RFNWTQ==",
        }
    )
    assert board.has_device_status_parser is True
    assert board.device_status_bytecode == "RFNWTQ=="

    # Build 13-byte FE10 payload:
    # bytes 0..1: FE 10
    # bytes 2..4: grillTemp = 225 -> 02 02 05
    # bytes 5..6: 14-bit probe1 = 22 -> 22 + 8192 = 8214 = (64 << 7) | 22
    #             even high byte (0x40) + bit 7 set on low byte (0x16 | 0x80 = 0x96)
    #             so removing `& 127` would yield 150 instead of 22
    # bytes 7..8: 14-bit probe2 = 0 (unplugged -> null) -> 00 00
    # byte 9: mode = 2 (GRILL_MODE_PELLET)
    # byte 10: unit = 1 (F)
    # byte 11: flags = 1 | 4 | 8 | 16 = 29 (0x1D)
    # byte 12: extra = 60 (0x3C)
    payload = "FE10" + "020205" + "4096" + "0000" + "02" + "01" + "1D" + "3C"

    # Wrong prefix or mid-string match (>= 13 bytes) returns None.
    assert board.parse_device_status("FE0B00") is None
    assert board.parse_device_status("00" + payload) is None

    result = board.parse_device_status(payload)
    assert result is not None
    assert result["mode"] == grills_lib.IOTDeviceMode.GRILL_MODE_PELLET
    assert result["pelletLevel"] == 80
    assert result["temperatureUnit"] == "F"
    assert result["grillTemp"] == {"temperature": 225, "setPoint": 150}
    assert result["probes"] == [
        {
            "probeType": "wired",
            "probeIndex": 1,
            "temperature": 22,
            "setPoint": 165,
        }
    ]
    assert result["statusFlags"] == grills_lib.IOTStatusFlags.FAN_STATE
    assert result["errorFlags"] == grills_lib.IOTErrorFlags.NO_PELLETS
    assert result["notificationFlags"] == 128
    assert (
        result["smartCookModeFlags"] == grills_lib.IOTSmartCookModeFlags.PROBE_1_SMART
    )
    assert result["griddleSetTemp"] == 2
    assert result["timers"] == [{"timerId": "main", "seconds": 60}]
    assert result["temperatureAlerts"] == {"high": 450}

    # Incremental update via current_status preserves unaffected fields, clears
    # flags, updates timers, removes probe 1, and does not mutate caller dict.
    snapshot = copy.deepcopy(result)
    payload2 = "FE10" + "020205" + "0000" + "0000" + "00" + "00" + "02" + "00"
    result2 = board.parse_device_status(payload2, current_status=result)
    assert result == snapshot
    assert result2 is not None
    assert result2["mode"] == grills_lib.IOTDeviceMode.OFF
    assert result2["temperatureUnit"] == "C"
    assert result2["grillTemp"]["temperature"] == 107  # floor((225 - 32) / 1.8)
    assert result2["probes"] == []
    assert result2["statusFlags"] == grills_lib.IOTStatusFlags.LIGHT_STATE
    assert result2["errorFlags"] == grills_lib.IOTErrorFlags.NONE
    assert result2["notificationFlags"] == 0
    assert result2["smartCookModeFlags"] == grills_lib.IOTSmartCookModeFlags.NONE
    assert result2["griddleSetTemp"] == 2
    assert result2["timers"] == [{"timerId": "main", "seconds": 0}]
    assert result2["temperatureAlerts"] == {"high": 450}


def test_parse_device_status_edge_cases_and_shadowing_safety():
    js_func = """
    // Before parseHex, getters return null.
    const beforeHex = [parser.getByte(), parser.getTemperature(), parser.get14BitValue()];
    const rawParts = parseHexMessage(parser.message);
    const rawTemp = convertTemperature(rawParts, 0);

    parser.parseHex();
    // 14-bit negative value: 8190 - 8192 = -2 -> 0x3F 0x7E
    parser.setPosition(3);
    const neg14 = parser.get14BitValue();
    // 14-bit zero value: 8192 - 8192 = 0 -> 0x40 0x00
    const zero14 = parser.get14BitValue();
    // EOF checks: 1 byte left -> get14BitValue/getTemperature null, getByte ok, then null.
    const eof14 = parser.get14BitValue();
    const eofTemp = parser.getTemperature();
    const lastByte = parser.getByte();
    const pastEof = parser.getByte();

    // convertFtoC / convertCtoF edge cases.
    const conv = [
        parser.convertFtoC(null),
        parser.convertFtoC(960),
        parser.convertFtoC(225, (v) => false),
        parser.convertCtoF(null),
        parser.convertCtoF(960),
        parser.convertCtoF(63, (v) => false)
    ];

    // Probe/timer/alert/flag/isDeviceOn/reset helpers.
    status.removeProbe(1); // safe when probes unset
    status.setWiredProbe(1, 0, undefined);
    const p1ZeroTemp = status.getProbe(1) ? status.getProbe(1).temperature : null;
    status.setWiredProbe(2, 100, 150);
    status.setProbe({ probeType: "wired", probeIndex: 1, temperature: 55 });
    const p1 = status.getProbe(1);
    const pMiss = status.getProbe(99) === undefined;
    status.removeProbe(2);

    status.setTimer({ timerId: "a", seconds: 10 });
    status.setTimer({ timerId: "b", seconds: 20 });
    const tA = status.getTimer("a");
    const tMiss = status.getTimer("missing") === undefined;

    const alertUnset = status.getTempAlert("low");
    status.setTempAlert("low", null); // no-op when unset
    const alertsStillUnset = status.temperatureAlerts === undefined;
    status.setTempAlert("zero", 0);
    const alertProtoIsNull = status.getTempAlert("toString") === null;
    const alertZero = status.getTempAlert("zero");
    status.setTempAlert("zero", null);
    const alertCleared = status.getTempAlert("zero");

    const onOff = status.isDeviceOn();
    status.mode = status.Modes.STANDBY;
    const onStandby = status.isDeviceOn();
    status.mode = status.Modes.GRILL_MODE_PELLET;
    const onPellet = status.isDeviceOn();
    const hasFalseChecks = [
        status.hasState(status.States.fanState),
        status.hasError(status.Errors.fanErr),
        status.hasNotification(status.Notifications.readyAlert),
        status.hasSmartCookModeFlag(2)
    ];
    status.setState(status.States.fanState, true);
    status.setError(status.Errors.fanErr, true);
    status.setNotification(status.Notifications.readyAlert, true);
    status.setSmartCookModeFlag(2, true);
    const hasChecks = [
        status.hasState(status.States.fanState),
        status.hasError(status.Errors.fanErr),
        status.hasNotification(status.Notifications.readyAlert),
        status.hasSmartCookModeFlag(2),
        status.Modes[2],
        status.Errors[1],
        status.States[8],
        status.Notifications[128],
        status.GriddleSetTemps[3]
    ];

    status.recipe = {
        beforeHex: beforeHex,
        rawTemp: rawTemp,
        neg14: neg14,
        zero14: zero14,
        eof14: eof14,
        eofTemp: eofTemp,
        lastByte: lastByte,
        pastEof: pastEof,
        conv: conv,
        p1ZeroTemp: p1ZeroTemp,
        p1Temp: p1.temperature,
        pMiss: pMiss,
        tASec: tA.seconds,
        tMiss: tMiss,
        alerts: [alertUnset, alertZero, alertCleared],
        alertsStillUnset: alertsStillUnset,
        alertProtoIsNull: alertProtoIsNull,
        onStates: [onOff, onStandby, onPellet],
        hasFalseChecks: hasFalseChecks,
        hasChecks: hasChecks
    };
    return 1;
    """
    board = grills_lib.ControlBoard.from_dict(
        {
            "name": "PB_EDGE",
            "control_board_commands": [],
            "status_function": None,
            "temperature_function": None,
            "device_status_function": js_func,
        }
    )
    # 8 bytes: [02, 02, 05] (225) + [3F, 7E] (-2) + [40, 00] (0) + [AA] (lastByte)
    result = board.parse_device_status(
        "0202053F7E4000AA",
        # Unknown/shadowing keys like "toJSON" are ignored; None fields normalized.
        current_status={
            "toJSON": "must-not-shadow",
            "timers": None,
            "temperatureAlerts": None,
        },
    )
    assert result is not None
    assert "toJSON" not in result
    r = result["recipe"]
    assert r["beforeHex"] == [None, None, None]
    assert r["rawTemp"] == 225
    assert r["neg14"] == -2
    assert r["zero14"] == 0
    assert r["eof14"] is None
    assert r["eofTemp"] is None
    assert r["lastByte"] == 0xAA
    assert r["pastEof"] is None
    assert r["conv"] == [None, 960, 225, None, 960, 63]
    assert r["p1ZeroTemp"] == 0
    assert r["p1Temp"] == 55
    assert r["pMiss"] is True
    assert r["tASec"] == 10
    assert r["tMiss"] is True
    assert r["alerts"] == [None, 0, None]
    assert r["alertsStillUnset"] is True
    assert r["alertProtoIsNull"] is True
    assert r["onStates"] == [False, False, True]
    assert r["hasFalseChecks"] == [False, False, False, False]
    assert r["hasChecks"] == [
        True,
        True,
        True,
        True,
        "GRILL_MODE_PELLET",
        "fanErr",
        "lightState",
        "readyAlert",
        "high",
    ]
    assert len(result["probes"]) == 1
    assert len(result["timers"]) == 2
    assert result["temperatureAlerts"] == {}

    # reset() clears all 15 non-persistent fields while preserving timers &
    # non-empty temperatureAlerts, and None fields in current_status are omitted.
    reset_board = grills_lib.ControlBoard.from_dict(
        {
            "name": "PB_RESET",
            "control_board_commands": [],
            "status_function": None,
            "temperature_function": None,
            "device_status_function": "status.reset(); return true;",
        }
    )
    populated_status = {
        "mode": int(grills_lib.IOTDeviceMode.GRILL_MODE_PELLET),
        "errorFlags": int(grills_lib.IOTErrorFlags.FAN_ERR),
        "statusFlags": int(grills_lib.IOTStatusFlags.FAN_STATE),
        "notificationFlags": 128,
        "smartCookModeFlags": int(grills_lib.IOTSmartCookModeFlags.PROBE_1_SMART),
        "grillTemp": {"temperature": 225, "setPoint": 250},
        "timestamp": 1,
        "temperatureUnit": "C",
        "probes": [{"probeType": "wired", "probeIndex": 1, "temperature": 150}],
        "smokerTemp": {"temperature": 200},
        "recipe": {"step": 1},
        "fanSpeed": 50,
        "smokeLevel": 3,
        "griddleSetTemp": 2,
        "pelletLevel": 80,
        "timers": [{"timerId": "a", "seconds": 10}],
        "temperatureAlerts": {"high": 450},
    }
    after_reset = reset_board.parse_device_status("FE", current_status=populated_status)
    assert after_reset is not None
    assert after_reset["mode"] == grills_lib.IOTDeviceMode.OFF
    assert after_reset["errorFlags"] == 0
    assert after_reset["statusFlags"] == 0
    assert after_reset["notificationFlags"] == 0
    assert after_reset["smartCookModeFlags"] == 0
    assert after_reset["grillTemp"] == {"temperature": 0}
    assert after_reset["temperatureUnit"] == "F"
    assert after_reset["timestamp"] > 1
    for cleared_key in (
        "probes",
        "smokerTemp",
        "recipe",
        "fanSpeed",
        "smokeLevel",
        "griddleSetTemp",
        "pelletLevel",
    ):
        assert cleared_key not in after_reset
    assert after_reset["timers"] == [{"timerId": "a", "seconds": 10}]
    assert after_reset["temperatureAlerts"] == {"high": 450}

    clean_nulls = reset_board.parse_device_status(
        "FE", current_status={"timers": None, "temperatureAlerts": None}
    )
    assert clean_nulls is not None
    assert "timers" not in clean_nulls
    assert "temperatureAlerts" not in clean_nulls

    # Falsy implicit undefined return yields None.
    silent_board = grills_lib.ControlBoard.from_dict(
        {
            "name": "PB_SILENT",
            "control_board_commands": [],
            "status_function": None,
            "temperature_function": None,
            "device_status_function": "status.mode = 2;",
        }
    )
    assert silent_board.parse_device_status("FE") is None


def test_command_this_context_and_clear_notification():
    """`Command` binds `this.status` and `this.getCommandText` for next-gen commands."""
    pbk = grills_lib.get_grill("PB22KAMZ").control_board
    pbf = grills_lib.get_grill("PB1300MR").control_board

    for board in (pbk, pbf):
        clear = board.commands["clear-notification"]
        # High/low temperature alerts work with no prior status.
        assert clear(32, False) == "FE220101FF"
        assert clear(32, True) == "FE220100FF"
        assert clear(64, False) == "FE220001FF"
        assert clear(64, True) == "FE220000FF"
        # Unsupported flags return empty string.
        assert clear(128, False) == ""
        assert clear(1, False) == ""

        # Probe notifications read `this.status` and delegate via `this.getCommandText`.
        status_f = {
            "temperatureUnit": "F",
            "probes": [
                {
                    "probeType": "wired",
                    "probeIndex": 1,
                    "temperature": 160,
                    "setPoint": 190,
                },
                {
                    "probeType": "wired",
                    "probeIndex": 2,
                    "temperature": 170,
                    "setPoint": 205,
                },
            ],
        }
        assert clear(2, False, status=status_f) == "FE0502010900FF"
        assert clear(2, True, status=status_f) == "FE0502000000FF"
        assert clear(4, False, status=status_f) == "FE0503020005FF"
        assert clear(4, True, status=status_f) == "FE0503000000FF"

        # Celsius setpoint converts to Fahrenheit when re-sending probe target.
        status_c = {
            "temperatureUnit": "C",
            "probes": [
                {
                    "probeType": "wired",
                    "probeIndex": 1,
                    "temperature": 70,
                    "setPoint": 88,
                },
            ],
        }
        assert clear(2, False, status=status_c) == "FE0502010900FF"

    # Guard against recursive `getCommandText` calls and missing slugs.
    loop_cmd = grills_lib.Command("loop", None, 'return this.getCommandText("loop");')
    with pytest.raises(JSRuntimeError, match="recursion limit"):
        loop_cmd(commands={"loop": loop_cmd})
    missing_cmd = grills_lib.Command(
        "missing", None, 'return this.getCommandText("nope");'
    )
    with pytest.raises(JSRuntimeError, match="Unknown command"):
        missing_cmd(commands={})

    # Prototype property names are rejected as unknown commands, and bracket
    # access (`this['getCommandText']`) still enters the context template.
    proto_cmd = grills_lib.Command(
        "proto", None, 'return this["getCommandText"]("toString");'
    )
    with pytest.raises(JSRuntimeError, match="Unknown command"):
        proto_cmd(commands={})

    # `_siblings` is stored outside dataclass fields so `dataclasses.asdict()`
    # does not recurse through `ControlBoard.commands`.
    grill = grills_lib.get_grill("PB22KAMZ")
    as_dict = dataclasses.asdict(grill)
    assert as_dict["name"] == "PB22KAMZ"
    assert dataclasses.asdict(pbk.commands["clear-notification"])["slug"] == (
        "clear-notification"
    )


def test_pbk_parse_device_status_and_state_projection():
    """`PBK` (`PB22KAMZ`) parses `FE0B`/`FE0C`, projects to `StateDict`, and reports `emits`."""
    grill = grills_lib.get_grill("PB22KAMZ")
    board = grill.control_board
    assert board.has_device_status_parser is True
    assert board.converts_status_to_celsius is True
    assert board.converts_temperatures_to_celsius is True

    # `emits()` reflects PBK's live `device_status_function`.
    for expected in (
        "moduleIsOn",
        "isFahrenheit",
        "grillTemp",
        "grillSetTemp",
        "smokerActTemp",
        "p1Temp",
        "p2Temp",
        "p1Target",
        "p2Target",
        "fanErr",
        "hotErr",
        "motorErr",
        "noPellets",
        "highTempErr",
        "erL",
        "fanState",
        "hotState",
        "motorState",
        "lightState",
        "primeState",
    ):
        assert board.emits(expected), f"PBK should emit {expected}"
    for absent in (
        "err1",
        "err2",
        "err3",
        "p3Temp",
        "p4Temp",
        "recipeStep",
        "recipeTime",
    ):
        assert not board.emits(absent), f"PBK should not emit {absent}"

    fe0b = testing.status_frame(
        grill,
        moduleIsOn=True,
        isFahrenheit=True,
        grillTemp=225,
        smokerActTemp=210,
        p1Temp=150,
        p2Temp=165,
        p1Target=190,
        p2Target=200,
        fanErr=True,
        hotErr=True,
        motorErr=True,
        noPellets=True,
        highTempErr=True,
        erL=True,
        fanState=True,
        hotState=True,
        motorState=True,
        lightState=True,
        primeState=True,
    )
    iot = board.parse_device_status(fe0b)
    assert iot is not None
    assert iot["mode"] == grills_lib.IOTDeviceMode.GRILL_MODE_PELLET
    # Commented-out probes 3 and 4 must not appear as phantom entries in Fahrenheit.
    assert [p["probeIndex"] for p in iot["probes"]] == [1, 2]

    fe0c = testing.temperatures_frame(
        grill,
        isFahrenheit=True,
        grillTemp=225,
        grillSetTemp=250,
        smokerActTemp=210,
        p1Temp=150,
        p2Temp=960,
        p1Target=190,
        p2Target=0,
    )
    iot2 = board.parse_device_status(fe0c, current_status=iot)
    assert iot2 is not None
    state = grills_lib.iot_status_to_state_dict(iot2)
    assert state["moduleIsOn"] is True
    assert state["isFahrenheit"] is True
    assert state["grillTemp"] == 225
    assert state["grillSetTemp"] == 250
    assert state["smokerActTemp"] == 210
    assert state["p1Temp"] == 150
    assert state["p1Target"] == 190
    assert state["p2Temp"] is None
    assert state["p2Target"] is None
    assert state["fanErr"] is True
    assert state["hotErr"] is True
    assert state["motorErr"] is True
    assert state["noPellets"] is True
    assert state["highTempErr"] is True
    assert state["erL"] is True
    assert state["fanState"] is True
    assert state["hotState"] is True
    assert state["motorState"] is True
    assert state["lightState"] is True
    assert state["primeState"] is True

    # Celsius mode converts all wire Fahrenheit temperatures via `convertFtoC`.
    fe0c_c = testing.temperatures_frame(
        grill,
        isFahrenheit=False,
        grillTemp=225,
        grillSetTemp=250,
        smokerActTemp=212,
        p1Temp=150,
        p1Target=190,
    )
    iot_c = board.parse_device_status(fe0c_c)
    assert iot_c is not None
    state_c = grills_lib.iot_status_to_state_dict(iot_c)
    assert state_c["isFahrenheit"] is False
    assert state_c["grillTemp"] == 107
    assert state_c["grillSetTemp"] == 121
    assert state_c["smokerActTemp"] == 100
    assert state_c["p1Temp"] == 65
    assert state_c["p1Target"] == 87

    # OFF mode and frame length thresholds.
    fe0b_off = testing.status_frame(grill, moduleIsOn=False)
    iot_off = board.parse_device_status(fe0b_off)
    assert iot_off is not None
    assert grills_lib.iot_status_to_state_dict(iot_off)["moduleIsOn"] is False
    assert board.parse_device_status(fe0b[:-2]) is None  # 48 bytes < 49
    assert board.parse_device_status("FE0C" + "00" * 28) is None  # 30 bytes < 31
    assert board.parse_device_status("FE0C" + "00" * 29) is not None  # 31 bytes OK

    # STANDBY and OFF both map to `moduleIsOn = False`.
    assert (
        grills_lib.iot_status_to_state_dict({"mode": grills_lib.IOTDeviceMode.OFF})[
            "moduleIsOn"
        ]
        is False
    )
    assert (
        grills_lib.iot_status_to_state_dict({"mode": grills_lib.IOTDeviceMode.STANDBY})[
            "moduleIsOn"
        ]
        is False
    )
    assert (
        grills_lib.iot_status_to_state_dict(
            {"mode": grills_lib.IOTDeviceMode.GRILL_MODE_CHARCOAL}
        )["moduleIsOn"]
        is True
    )
