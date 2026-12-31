"""Makes realistic grill state for tests.

Without this module, code that uses this library tests with state dicts that
people write manually. These tests are fast, and they test the logic of the
caller well. But they do not test this library. If a key gets a new name, if
a field is removed, or if a board never sends a field, the tests still pass.
Nobody knows about the problem until a user reports it.

The functions here make a message for a specific grill, in the format that the
grill sends. Then they give it to the parsing code of that board. Thus, the
state that comes back is the same state that the library makes from a real
grill: the same vendor JavaScript, the same fields for each board, and the
same unit changes. The functions do not imitate the parsing.

    >>> from pytboss import grills, testing
    >>> grill = grills.get_grill("PBV4PS2")
    >>> state = testing.build_state(grill, grillTemp=275, moduleIsOn=True)
    >>> state["grillTemp"]
    275

The messages are made by this module. They are not recorded from a grill.
The field *values* come from this module. The layout and the decoding come
from the board. If a board reads a field at an incorrect position, the value
here is also incorrect. That is intended. See `DROPPED_STATUS_FIELDS` for
the known errors and how the library handles them.

This module is part of the public API. You can import it in your tests. The
library does not import it at runtime.
"""

from __future__ import annotations

import re

from .dsvm import inspect_bytecode_emitted_fields
from .grills import (
    DROPPED_STATUS_FIELDS,
    DROPPED_TEMPERATURE_FIELDS,
    Grill,
    StateDict,
    iot_status_to_state_dict,
)

__all__ = [
    "build_state",
    "encode_flag",
    "encode_temperature",
    "status_frame",
    "temperatures_frame",
]


def encode_temperature(value: int) -> str:
    """Encodes a temperature as the boards send it: one decimal digit in each byte.

    161 becomes "010601". There are three digits, so the range is 0-999. The
    boards use 960 to mean "no value", and the parser changes it to None.
    """
    if not 0 <= value <= 999:
        raise ValueError(f"temperature {value} does not fit in three digits")
    return "".join(f"0{digit}" for digit in f"{value:03d}")


def encode_flag(value: bool) -> str:
    """Encodes a boolean as the boards send it, in one byte."""
    return "01" if value else "00"


class _Frame:
    """A hex payload, with the fields in order.

    The order is important. The parsing code reads each field at a fixed
    position. If a field is missing and its bytes are not kept, all the
    fields after it move. Thus, the code adds the fields in the order that
    the board expects, and only when the message of that board has them.
    """

    def __init__(self, prefix: str) -> None:
        self._parts: list[str] = [prefix]
        self._index: dict[str, int] = {}

    def __str__(self) -> str:
        return "".join(self._parts)

    def __contains__(self, field: str) -> bool:
        return field in self._index

    def add(self, field: str, value: str) -> None:
        if field in self._index:
            raise KeyError(f"{field} is already in the frame")
        self._index[field] = len(self._parts)
        self._parts.append(value)


def _carries(js: str | None, field: str) -> bool:
    """Returns True if the message for this code has bytes for `field`.

    This function reads all the source code, also the code that is commented
    out. This is intentional. If the vendor commented out a field in the
    returned object, the code still *reads* the field from the message. Thus,
    its bytes are still in the message. If this function ignored the field,
    the message would be too short, and all the positions after it would be
    incorrect.

    `ControlBoard.emits` answers a different question: if the parsed result
    will contain the field. The two answers are different, and both are
    necessary. One gives the layout of the message. The other tells you what
    the result will contain.

    Checks for a property definition (`field:`) rather than any substring match,
    so post-processing lines like `temps.p2Target = ftoc(temps.p2Target)` on
    boards that do not read `p2Target` from `parts` (such as PBVA) do not add
    phantom bytes to the frame.
    """
    return bool(js and re.search(rf"\b{re.escape(field)}\s*:", js))


def _live(js: str | None) -> str:
    return re.sub(r"//.*", "", re.sub(r"/\*.*?\*/", "", js or "", flags=re.DOTALL))


# The order of the fields in the status (FE0B) message, as
# `(field, default, conditional)`. A bool default is a one-byte flag. An int
# default is a three-byte temperature. A str default is raw bytes.
# Conditional fields are fields that the code of some boards does not read.
# The messages of those boards do not have bytes for them.
_STATUS_LAYOUT: tuple[tuple[str, object, bool], ...] = (
    ("p1Target", 191, False),
    ("p2Target", 192, True),
    ("p1Temp", 161, False),
    ("p2Temp", 162, False),
    ("p3Temp", 163, False),
    ("p4Temp", 164, True),
    ("smokerActTemp", 200, True),
    ("grillTemp", 225, False),
    ("condGrillTemp", "01", False),
    ("moduleIsOn", True, False),
    ("err1", False, False),
    ("err2", False, False),
    ("err3", False, False),
    ("highTempErr", False, False),
    ("fanErr", False, False),
    ("hotErr", False, False),
    ("motorErr", False, False),
    ("noPellets", False, False),
    ("erL", False, True),
    ("fanState", False, False),
    ("hotState", False, False),
    ("motorState", False, False),
    ("lightState", False, False),
    ("primeState", False, True),
    ("isFahrenheit", True, False),
    # One byte, not a three-digit temperature. The recipe clock
    # comes after it. If this field had three bytes, all of the
    # clock would move.
    ("recipeStep", "01", False),
)

_TEMPERATURES_LAYOUT: tuple[tuple[str, object, bool], ...] = (
    ("p1Target", 191, False),
    ("p2Target", 192, True),
    ("p1Temp", 161, False),
    ("p2Temp", 162, False),
    ("p3Temp", 163, False),
    ("p4Temp", 164, True),
    ("smokerActTemp", 210, True),
    ("grillSetTemp", 225, False),
    ("grillTemp", 215, False),
    ("isFahrenheit", True, False),
)


def _encode(field: str, value: object) -> str:
    if isinstance(value, bool):
        return encode_flag(value)
    if isinstance(value, int):
        return encode_temperature(value)
    if isinstance(value, str):
        return value
    raise TypeError(f"cannot encode {field}={value!r}")


def _build(
    js: str | None,
    prefix: str,
    layout: tuple[tuple[str, object, bool], ...],
    dropped: frozenset[str],
    values: dict[str, object],
) -> str:
    unknown = set(values) - {field for field, _, _ in layout}
    if unknown:
        raise ValueError(f"not fields of the {prefix} frame: {sorted(unknown)}")
    # To find if the message has a field, each reply uses a different source.
    # If the code uses the wrong source, all positions after the field move.
    # The status message has bytes for fields that the vendor commented out of
    # the returned object, because the code still reads them. Thus, it uses
    # all the source code. The temperatures message does not have these bytes,
    # so it uses only the code that is not commented out.
    source = js if prefix == "FE0B" else _live(js)
    frame = _Frame(prefix)
    for field, default, conditional in layout:
        if conditional and not (
            _carries(source, field)
            # This board reads this field from the wrong bytes. The message
            # has no bytes for it. Thus, the other fields of the reply are at
            # the correct positions.
            and field not in dropped
        ):
            continue
        frame.add(field, _encode(field, values.get(field, default)))
    # The recipe clock is three separate bytes, not a temperature.
    if prefix == "FE0B":
        for part, default in (("recipeHours", "04"), ("recipeMinutes", "0C")):
            frame.add(part, default)
        frame.add("recipeSeconds", "3B")
    frame.add("suffix", "FF")
    return str(frame)


def _pbk_status_frame(values: dict[str, object]) -> str:
    """Builds a 49-byte `FE0B` frame for the `PBK` `device_status_function`."""
    module_is_on = bool(values.get("moduleIsOn", True))
    frame = _Frame("FE0B")
    frame.add("p1Target", _encode("p1Target", values.get("p1Target", 191)))
    frame.add("p2Target", _encode("p2Target", values.get("p2Target", 192)))
    frame.add("p1Temp", _encode("p1Temp", values.get("p1Temp", 161)))
    frame.add("p2Temp", _encode("p2Temp", values.get("p2Temp", 162)))
    frame.add("notifications", "00000000")
    frame.add("reserved", "0000")
    frame.add(
        "smokerActTemp", _encode("smokerActTemp", values.get("smokerActTemp", 200))
    )
    frame.add("grillTemp", _encode("grillTemp", values.get("grillTemp", 225)))
    frame.add(
        "condGrillTemp", _encode("condGrillTemp", values.get("condGrillTemp", "01"))
    )
    frame.add("grillPowerStatus", "01" if module_is_on else "02")
    frame.add("grillMode", "01" if module_is_on else "00")
    frame.add("fanSpeed", "00")
    frame.add("smokeLevel", "00")
    for field in ("highTempErr", "fanErr", "hotErr", "motorErr", "noPellets", "erL"):
        frame.add(field, _encode(field, values.get(field, False)))
    for field in ("fanState", "hotState", "motorState", "lightState", "primeState"):
        frame.add(field, _encode(field, values.get(field, False)))
    frame.add("smokeState", "00")
    frame.add("isFahrenheit", _encode("isFahrenheit", values.get("isFahrenheit", True)))
    frame.add("recipeStep", _encode("recipeStep", values.get("recipeStep", "01")))
    frame.add("recipeHours", "04")
    frame.add("recipeMinutes", "0C")
    frame.add("recipeSeconds", "3B")
    frame.add("suffix", "FF")
    return str(frame)


def _pbk_temperatures_frame(values: dict[str, object]) -> str:
    """Builds a 37-byte `FE0C` frame for the `PBK` `device_status_function`."""
    frame = _Frame("FE0C")
    frame.add("p1Target", _encode("p1Target", values.get("p1Target", 191)))
    frame.add("p2Target", _encode("p2Target", values.get("p2Target", 192)))
    frame.add("p1Temp", _encode("p1Temp", values.get("p1Temp", 161)))
    frame.add("p2Temp", _encode("p2Temp", values.get("p2Temp", 162)))
    frame.add("notifications", "00000000")
    frame.add("reserved", "0000")
    frame.add(
        "smokerActTemp", _encode("smokerActTemp", values.get("smokerActTemp", 210))
    )
    frame.add("grillSetTemp", _encode("grillSetTemp", values.get("grillSetTemp", 225)))
    frame.add("grillTemp", _encode("grillTemp", values.get("grillTemp", 215)))
    frame.add("isFahrenheit", _encode("isFahrenheit", values.get("isFahrenheit", True)))
    frame.add("lowTempAlert", "000000")
    frame.add("highTempAlert", "000000")
    frame.add("suffix", "FF")
    return str(frame)


def _pbe2_pbh_status_frame(values: dict[str, object]) -> str:
    """Builds a 47-byte `FE0B` frame for `PBE2` and `PBH` DSVM bytecode."""
    module_is_on = bool(values.get("moduleIsOn", True))
    parts = ["00"] * 47
    parts[0], parts[1] = "FE", "0B"
    parts[27] = "01" if module_is_on else "00"
    parts[28] = "02" if module_is_on else "00"
    for idx, field in (
        (31, "highTempErr"),
        (32, "fanErr"),
        (33, "hotErr"),
        (34, "motorErr"),
        (35, "noPellets"),
        (36, "erL"),
        (37, "fanState"),
        (38, "hotState"),
        (39, "motorState"),
        (40, "lightState"),
    ):
        parts[idx] = _encode(field, values.get(field, False))
    if values.get("primeState"):
        parts[40] = "01"
    parts[46] = "FF"
    return "".join(parts)


def _pbe2_pbh_temperatures_frame(values: dict[str, object]) -> str:
    """Builds a 30-byte `FE0C` frame for `PBE2` and `PBH` DSVM bytecode."""
    frame = _Frame("FE0C")
    frame.add("p1Target", _encode("p1Target", values.get("p1Target", 191)))
    frame.add("p2Target", _encode("p2Target", values.get("p2Target", 192)))
    frame.add("p1Temp", _encode("p1Temp", values.get("p1Temp", 161)))
    frame.add("p2Temp", _encode("p2Temp", values.get("p2Temp", 162)))
    # In PBE2/PBH bytecode, both bytes [14:17] and [17:20] write probeIndex 3,
    # so [17:20] wins and sets `p3Temp`.
    frame.add("probe3Ignored", encode_temperature(960))
    frame.add("p3Temp", _encode("p3Temp", values.get("p3Temp", 960)))
    frame.add("reserved", "000000")
    frame.add("grillSetTemp", _encode("grillSetTemp", values.get("grillSetTemp", 225)))
    frame.add("grillTemp", _encode("grillTemp", values.get("grillTemp", 215)))
    frame.add("isFahrenheit", _encode("isFahrenheit", values.get("isFahrenheit", True)))
    return str(frame)


def _pbf_frame(prefix: str, values: dict[str, object]) -> str:
    """Builds a 52-byte `FE0B`/`FE0C` frame for `PBF` DSVM bytecode."""
    module_is_on = bool(values.get("moduleIsOn", True))
    frame = _Frame(prefix)
    frame.add("p1Target", _encode("p1Target", values.get("p1Target", 191)))
    frame.add("p2Target", _encode("p2Target", values.get("p2Target", 192)))
    frame.add("p3Target", "000000")
    frame.add("p4Target", "000000")
    frame.add("p1Temp", _encode("p1Temp", values.get("p1Temp", 161)))
    frame.add("p2Temp", _encode("p2Temp", values.get("p2Temp", 162)))
    frame.add("p3Temp", _encode("p3Temp", values.get("p3Temp", 163)))
    frame.add("p4Temp", _encode("p4Temp", values.get("p4Temp", 164)))
    frame.add("griddle", "00")
    frame.add("notifications", "00")
    frame.add("smartCook", "00")
    frame.add("grillSetTemp", _encode("grillSetTemp", values.get("grillSetTemp", 225)))
    frame.add("grillTemp", _encode("grillTemp", values.get("grillTemp", 215)))
    frame.add("grillPowerStatus", "01" if module_is_on else "00")
    frame.add("grillMode", "02" if module_is_on else "00")
    frame.add("fanSpeed", "00")
    frame.add("smokeLevel", "00")
    for field in ("highTempErr", "fanErr", "hotErr", "motorErr"):
        frame.add(field, _encode(field, values.get(field, False)))
    frame.add("pelletLevel", "00")
    frame.add("erL", _encode("erL", values.get("erL", False)))
    for field in ("fanState", "hotState", "motorState", "lightState", "primeState"):
        frame.add(field, _encode(field, values.get(field, False)))
    frame.add("smokeState", "00")
    frame.add("isFahrenheit", _encode("isFahrenheit", values.get("isFahrenheit", True)))
    return str(frame)


def status_frame(grill: Grill, **values: object) -> str:
    """Returns a status (FE0B) payload that the board of this grill accepts.

    Give the values in the format of the board: temperatures as integers, and
    flags as booleans. If the message of this board does not have a field, the
    field is not added. Its bytes are not set to zero, because the parsing code
    reads by position.
    """
    board = grill.control_board
    if board._status_js_func is None:
        allowed = (
            {f for f, _, _ in _STATUS_LAYOUT} | {f for f, _, _ in _TEMPERATURES_LAYOUT}
            if board.name == "PBF"
            else {f for f, _, _ in _STATUS_LAYOUT}
        )
        unknown = set(values) - allowed
        if unknown:
            raise ValueError(f"not fields of the FE0B frame: {sorted(unknown)}")
        if board.name == "PBK":
            return _pbk_status_frame(values)
        if board.name in ("PBE2", "PBH"):
            return _pbe2_pbh_status_frame(values)
        if board.name == "PBF":
            return _pbf_frame("FE0B", values)
        raise NotImplementedError(f"Unsupported board for status_frame: {board.name}")
    return _build(
        board._status_js_func,
        "FE0B",
        _STATUS_LAYOUT,
        DROPPED_STATUS_FIELDS.get(board.name, frozenset()),
        values,
    )


def temperatures_frame(grill: Grill, **values: object) -> str:
    """Returns a temperatures (FE0C) payload that the board of this grill accepts."""
    board = grill.control_board
    if board._temperatures_js_func is None:
        allowed = (
            {f for f, _, _ in _STATUS_LAYOUT} | {f for f, _, _ in _TEMPERATURES_LAYOUT}
            if board.name == "PBF"
            else {f for f, _, _ in _TEMPERATURES_LAYOUT}
        )
        unknown = set(values) - allowed
        if unknown:
            raise ValueError(f"not fields of the FE0C frame: {sorted(unknown)}")
        if board.name == "PBK":
            return _pbk_temperatures_frame(values)
        if board.name in ("PBE2", "PBH"):
            return _pbe2_pbh_temperatures_frame(values)
        if board.name == "PBF":
            return _pbf_frame("FE0C", values)
        raise NotImplementedError(
            f"Unsupported board for temperatures_frame: {board.name}"
        )
    return _build(
        board._temperatures_js_func,
        "FE0C",
        _TEMPERATURES_LAYOUT,
        DROPPED_TEMPERATURE_FIELDS.get(board.name, frozenset()),
        values,
    )


def build_state(grill: Grill, **values: object) -> StateDict:
    """Returns the state that this grill would send, parsed by the code of its board.

    The function makes and parses the two messages. Then it combines them, as
    the API does for a request. The boards send two separate replies, and each
    reply has only part of the state.

    The function puts each field in `values` into each message that has that
    field. Thus, a caller can ask for `grillTemp=275`, and does not have to
    know which reply of the board has that field.
    """
    every_field = {f for f, _, _ in _STATUS_LAYOUT} | {
        f for f, _, _ in _TEMPERATURES_LAYOUT
    }
    # Check the names first, not for each message. A field can be in only
    # one reply. Thus, one message alone cannot tell if a name is a spelling
    # mistake, or a field of the other message.
    if unknown := set(values) - every_field:
        raise ValueError(f"no frame carries: {sorted(unknown)}")

    board = grill.control_board
    if (
        board._status_js_func is None
        and board._temperatures_js_func is None
        and board.has_device_status_parser
    ):
        allowed = (
            inspect_bytecode_emitted_fields(board.device_status_bytecode)
            if board.device_status_bytecode
            else None
        )
        if board.name == "PBF":
            iot = board.parse_device_status(status_frame(grill, **values))
            return (
                iot_status_to_state_dict(iot, allowed_fields=allowed)
                if iot is not None
                else StateDict()
            )
        status_fields = {field for field, _, _ in _STATUS_LAYOUT}
        temp_fields = {field for field, _, _ in _TEMPERATURES_LAYOUT}
        iot = board.parse_device_status(
            status_frame(
                grill, **{k: v for k, v in values.items() if k in status_fields}
            )
        )
        if (
            parsed_iot := board.parse_device_status(
                temperatures_frame(
                    grill, **{k: v for k, v in values.items() if k in temp_fields}
                ),
                current_status=iot,
            )
        ) is not None:
            iot = parsed_iot
        return (
            iot_status_to_state_dict(iot, allowed_fields=allowed)
            if iot is not None
            else StateDict()
        )

    state = StateDict()
    for build, parse, layout in (
        (status_frame, board.parse_status, _STATUS_LAYOUT),
        (
            temperatures_frame,
            board.parse_temperatures,
            _TEMPERATURES_LAYOUT,
        ),
    ):
        fields = {field for field, _, _ in layout}
        frame = build(grill, **{k: v for k, v in values.items() if k in fields})
        if parsed := parse(frame):
            state.update(parsed)  # type: ignore[typeddict-item]
    return state
