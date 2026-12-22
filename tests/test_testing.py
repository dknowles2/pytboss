"""Tests for the message builders, with the parsing code of each board.

These tests check real values, not only that a parse occurred. A message
with its fields one position off still parses and returns a dict. Thus, a
weaker test would pass with the error that this module most probably has.
"""

import pytest

from pytboss import grills, testing


def idfn(arg):
    if isinstance(arg, grills.Grill):
        return f"{arg.control_board.name} {arg.name}"
    return None


def all_grills() -> list[grills.Grill]:
    return list(grills.get_grills())


def test_encode_temperature_is_one_decimal_digit_per_byte():
    assert testing.encode_temperature(161) == "010601"
    assert testing.encode_temperature(0) == "000000"
    assert testing.encode_temperature(999) == "090909"
    # The value that the boards use for "no value". The parser changes it to
    # None.
    assert testing.encode_temperature(960) == "090600"


def test_encode_temperature_rejects_what_the_wire_cannot_carry():
    with pytest.raises(ValueError):
        testing.encode_temperature(1000)
    with pytest.raises(ValueError):
        testing.encode_temperature(-1)


def test_encode_flag():
    assert testing.encode_flag(True) == "01"
    assert testing.encode_flag(False) == "00"


@pytest.mark.parametrize("grill", all_grills(), ids=idfn)
def test_build_state_round_trips_the_values_it_was_given(grill: grills.Grill):
    """Each board, in its own unit, sends the values that the test gave.

    The usual error here is a message where the fields moved. A field is
    added where the board has no bytes for it, or a field is missing where
    the board has bytes for it. Then one field shows the value of a different
    field. There is no error.
    """
    want = {
        "grillTemp": 275,
        "grillSetTemp": 250,
        "p1Temp": 145,
        "p2Temp": 146,
        "moduleIsOn": True,
    }
    state = testing.build_state(grill, isFahrenheit=True, **want)
    for field, value in want.items():
        assert state.get(field) == value, (
            f"{grill.name} on {grill.control_board.name}: {field} came back "
            f"{state.get(field)!r}, wanted {value} -- a frame laid out wrong "
            f"reads a neighbouring field"
        )


@pytest.mark.parametrize("grill", all_grills(), ids=idfn)
def test_build_state_reports_only_what_the_board_can_report(grill: grills.Grill):
    """The state agrees with `emits()`, which is the answer of the library.

    These are two separate methods for the same question. One reads the
    source of the function, and the other runs it. If they do not agree, one
    of them is incorrect.
    """
    state = testing.build_state(grill)
    board = grill.control_board
    for field in state:
        assert board.emits(field), (
            f"{grill.name}: parsing produced {field}, which emits() denies"
        )


@pytest.mark.parametrize("grill", all_grills(), ids=idfn)
def test_the_no_reading_sentinel_comes_back_as_none(grill: grills.Grill):
    """A disconnected probe sends 960. The result must not be 960."""
    state = testing.build_state(grill, p1Temp=960)
    assert state.get("p1Temp") is None


def test_a_field_no_frame_carries_is_an_error():
    grill = grills.get_grill("PBV4PS2")
    with pytest.raises(ValueError, match="no frame carries"):
        testing.build_state(grill, notARealField=1)


def test_boards_that_convert_hand_back_celsius():
    """Some boards change the unit and some do not. Thus, a caller cannot guess the unit.

    The test checks all the model data, not one model. The code reads from
    the functions of each board if the board changes the unit, and this can
    change after an update of the model data.
    """
    converted = as_sent = 0
    for grill in all_grills():
        state = testing.build_state(grill, isFahrenheit=False, grillTemp=275)
        if state.get("grillTemp") == 135:
            converted += 1
        elif state.get("grillTemp") == 275:
            as_sent += 1
        else:
            pytest.fail(f"{grill.name} reported {state.get('grillTemp')!r}")
    assert converted and as_sent
    assert converted + as_sent == len(all_grills())
