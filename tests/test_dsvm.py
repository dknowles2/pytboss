"""Tests for the DSVM bytecode interpreter and next-gen bytecode boards."""

from __future__ import annotations

import base64
import struct

import pytest

from pytboss import api, dsvm, grills, testing
from pytboss.dsvm import DSVMError, Opcode
from pytboss.exceptions import UnsupportedOperation


def _pack_section(kind: int, flags: int, payload: bytes) -> bytes:
    return struct.pack("<BBI", kind, flags, len(payload)) + payload


def _build_dsvm(
    code: bytes,
    *,
    local_count: int = 0,
    max_stack: int = 16,
    strings: tuple[str, ...] = (),
    imports: tuple[int, ...] = (),
    internal_offsets: tuple[int, ...] | None = None,
    minor: int = 1,
) -> bytes:
    """Assembles a minimal DSVM v1.0 or v1.1 binary artifact for unit tests."""
    prog_sec = struct.pack("<HHHH", local_count, max_stack, 0, 0)
    str_parts = [struct.pack("<H", len(strings))]
    for s in strings:
        raw = s.encode("utf-8")
        str_parts.append(struct.pack("<I", len(raw)) + raw)
    str_sec = b"".join(str_parts)
    imp_sec = struct.pack("<H", len(imports)) + b"".join(
        struct.pack("<H", i) for i in imports
    )

    sections = [
        _pack_section(1, 1, prog_sec),
        _pack_section(2, 1, str_sec),
        _pack_section(3, 1, imp_sec),
        _pack_section(4, 1, code),
    ]
    if minor >= 1:
        offs = internal_offsets or ()
        fn_sec = struct.pack("<H", len(offs)) + b"".join(
            struct.pack("<I", off) for off in offs
        )
        sections.append(_pack_section(5, 1, fn_sec))

    header = b"DSVM" + struct.pack("<BBHHH", 1, minor, 0, len(sections), 0)
    return header + b"".join(sections)


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def test_load_program_validation_errors():
    with pytest.raises(DSVMError, match="shorter than"):
        dsvm.load_program(b"DSVM")
    with pytest.raises(DSVMError, match="invalid DSVM magic"):
        dsvm.load_program(b"NOPE" + b"\x00" * 16)
    with pytest.raises(DSVMError, match="major version"):
        dsvm.load_program(b"DSVM" + struct.pack("<BBHHH", 2, 0, 0, 4, 0))
    with pytest.raises(DSVMError, match="format version"):
        dsvm.load_program(b"DSVM" + struct.pack("<BBHHH", 1, 2, 0, 4, 0))
    with pytest.raises(DSVMError, match="flags and reserved"):
        dsvm.load_program(b"DSVM" + struct.pack("<BBHHH", 1, 0, 1, 4, 0))
    with pytest.raises(DSVMError, match="not valid base64"):
        dsvm.load_program_b64("!!!not-base64!!!")

    # v1.1 opcode rejected in v1.0 artifact.
    v10_with_nop = _build_dsvm(bytes([Opcode.NOP, Opcode.RETURN_TRUE]), minor=0)
    with pytest.raises(DSVMError, match="requires DSVM format 1.1"):
        dsvm.load_program(v10_with_nop)

    # Trailing bytes after last section rejected.
    valid = _build_dsvm(bytes([Opcode.RETURN_TRUE]))
    with pytest.raises(DSVMError, match="trailing bytes"):
        dsvm.load_program(valid + b"\x00")

    # Control-flow verification rejects fall-off, stack underflow, and merge mismatch.
    with pytest.raises(DSVMError, match="falls off Code"):
        dsvm.load_program(_build_dsvm(bytes([Opcode.NOP])))
    with pytest.raises(DSVMError, match="Stack underflow"):
        dsvm.load_program(_build_dsvm(bytes([Opcode.POP, Opcode.RETURN_TRUE])))
    with pytest.raises(DSVMError, match="inconsistent stack heights"):
        dsvm.load_program(
            _build_dsvm(
                bytes(
                    [
                        Opcode.PUSH_TRUE,
                        Opcode.JMP_IF_TRUE_I8,
                        2,
                        Opcode.PUSH_I8,
                        1,
                        Opcode.RETURN_TRUE,
                    ]
                )
            )
        )


def test_vm_arithmetic_round_mod_inactive_and_calls():
    # Exercises: PUSH_F64, ROUND (negative half away from zero: -2.5 -> -3),
    # MOD (-7 % 4 == -3 in JS BigInt), inactive propagation, CALL_U8 / RET,
    # and host function calls.
    # Offset 0: CALL_U8 0 -> jumps to helper
    # Offset 2: RETURN_TRUE
    # Offset 3 (helper):
    #   PUSH_F64 -2.5; ROUND; PUSH_I8 4; ADD -> 1; CALL_HOST_U8 0 1 (setFanSpeed(1))
    #   PUSH_I8 -7; PUSH_I8 4; MOD; PUSH_I8 5; ADD -> 2; CALL_HOST_U8 1 1 (setSmokeLevel(2))
    #   PUSH_INACTIVE; PUSH_I8 1; ADD; CALL_HOST_U8 0 1 (inactive -> no-op, keeps fanSpeed=1)
    #   RET
    helper = (
        bytes([Opcode.PUSH_F64])
        + struct.pack("<d", -2.5)
        + bytes([Opcode.ROUND, Opcode.PUSH_I8, 4, Opcode.ADD])
        + bytes([Opcode.CALL_HOST_U8, 0, 1])
        + bytes([Opcode.PUSH_I8, 0xF9, Opcode.PUSH_I8, 4, Opcode.MOD])
        + bytes([Opcode.PUSH_I8, 5, Opcode.ADD])
        + bytes([Opcode.CALL_HOST_U8, 1, 1])
        + bytes([Opcode.PUSH_INACTIVE, Opcode.PUSH_I8, 1, Opcode.ADD])
        + bytes([Opcode.CALL_HOST_U8, 0, 1])
        + bytes([Opcode.RET])
    )
    code = bytes([Opcode.CALL_U8, 0, Opcode.RETURN_TRUE]) + helper
    artifact = _b64(
        _build_dsvm(
            code,
            strings=("status.setFanSpeed", "status.setSmokeLevel"),
            imports=(0, 1),
            internal_offsets=(3,),
        )
    )
    out = dsvm.execute_device_status_bytecode(artifact, "FE0B")
    assert out is not None
    assert out["fanSpeed"] == 1
    assert out["smokeLevel"] == 2

    # Invalid hex (including whitespace) returns None.
    assert dsvm.execute_device_status_bytecode(artifact, "ZZ") is None
    assert dsvm.execute_device_status_bytecode(artifact, "F") is None
    assert dsvm.execute_device_status_bytecode(artifact, "FE  0B") is None
    assert dsvm.execute_device_status_bytecode(artifact, "FE\n\n0B") is None


def test_vm_step_limit_prevents_infinite_loop():
    # JMP_I8 -2 loops forever on itself (offset 0 -> next_offset 2 + (-2) = 0).
    code = bytes([Opcode.JMP_I8, 0xFE])
    artifact = _b64(_build_dsvm(code))
    assert dsvm.execute_device_status_bytecode(artifact, "FE0B") is None


def test_vm_recipe_projection_and_host_called_semantics():
    # `status.setRecipe` populates `recipe` and projects to `recipeStep`/`recipeTime`.
    recipe_code = bytes(
        [
            Opcode.PUSH_I8,
            2,
            Opcode.PUSH_I16,
            0x2C,
            0x01,  # 300s
            Opcode.CALL_HOST_U8,
            0,
            2,
            Opcode.RETURN_TRUE,
        ]
    )
    recipe_b64 = _b64(
        _build_dsvm(recipe_code, strings=("status.setRecipe",), imports=(0,))
    )
    assert dsvm.inspect_bytecode_emitted_fields(recipe_b64) == frozenset(
        {"recipeStep", "recipeTime"}
    )
    iot = dsvm.execute_device_status_bytecode(recipe_b64, "FE0B")
    assert iot is not None
    state = grills.iot_status_to_state_dict(iot)
    assert state["recipeStep"] == 2
    assert state["recipeTime"] == 300

    # A program that invokes a host function (even `removeProbe` on unset probes)
    # succeeds, whereas a bare no-op `RETURN_TRUE` with 0 host calls returns None.
    remove_code = bytes(
        [Opcode.PUSH_I8, 1, Opcode.CALL_HOST_U8, 0, 1, Opcode.RETURN_TRUE]
    )
    remove_b64 = _b64(
        _build_dsvm(remove_code, strings=("status.removeProbe",), imports=(0,))
    )
    assert dsvm.execute_device_status_bytecode(remove_b64, "FE0B") is not None

    noop_b64 = _b64(_build_dsvm(bytes([Opcode.RETURN_TRUE])))
    assert dsvm.execute_device_status_bytecode(noop_b64, "FE0B") is None


@pytest.mark.parametrize("model", ["PB1300CST3", "PB1300CS3", "PBV5P3"])
def test_pbe2_and_pbh_bytecode_boards(model: str):
    grill = grills.get_grill(model)
    board = grill.control_board
    assert board.has_device_status_parser is True
    assert board.device_status_bytecode is not None
    assert board.converts_status_to_celsius is True
    assert board.converts_temperatures_to_celsius is True

    # FE0B + FE0C round-trip in Fahrenheit and Celsius.
    state_f = testing.build_state(
        grill,
        moduleIsOn=True,
        isFahrenheit=True,
        grillTemp=275,
        grillSetTemp=250,
        p1Temp=155,
        p2Temp=165,
        p1Target=190,
        p2Target=200,
        fanErr=True,
        motorErr=True,
        fanState=True,
        lightState=True,
    )
    assert state_f["moduleIsOn"] is True
    assert state_f["isFahrenheit"] is True
    assert state_f["grillTemp"] == 275
    assert state_f["grillSetTemp"] == 250
    assert state_f["p1Temp"] == 155
    assert state_f["p2Temp"] == 165
    assert state_f["p1Target"] == 190
    assert state_f["p2Target"] == 200
    assert state_f["fanErr"] is True
    assert state_f["motorErr"] is True
    assert state_f["fanState"] is True
    assert state_f["lightState"] is True

    # PBE2/PBH emit p3Temp (not p4Temp) and round-trip p3Temp accurately.
    assert board.emits("p3Temp")
    assert not board.emits("p4Temp")
    assert testing.build_state(grill, p3Temp=177)["p3Temp"] == 177

    state_c = testing.build_state(
        grill, isFahrenheit=False, grillTemp=275, grillSetTemp=250
    )
    assert state_c["isFahrenheit"] is False
    assert state_c["grillTemp"] == 135
    assert state_c["grillSetTemp"] == 121

    # 5-level stepped fan speed command.
    assert board.commands["set-fan-speed"](0) == "FE2100FF"
    assert board.commands["set-fan-speed"](25) == "FE2101FF"
    assert board.commands["set-fan-speed"](50) == "FE2102FF"
    assert board.commands["set-fan-speed"](75) == "FE2103FF"
    assert board.commands["set-fan-speed"](100) == "FE2104FF"


def test_pbf_four_probe_bytecode_board():
    grill = grills.get_grill("PB1300MR")
    board = grill.control_board
    assert grill.meat_probes == 4
    assert board.has_device_status_parser is True
    assert board.device_status_bytecode is not None

    state = testing.build_state(
        grill,
        moduleIsOn=True,
        isFahrenheit=True,
        grillTemp=300,
        grillSetTemp=325,
        p1Temp=140,
        p2Temp=150,
        p3Temp=160,
        p4Temp=170,
        p1Target=190,
        p2Target=195,
        motorErr=True,
        primeState=True,
    )
    assert state["moduleIsOn"] is True
    assert state["grillTemp"] == 300
    assert state["grillSetTemp"] == 325
    assert state["p1Temp"] == 140
    assert state["p2Temp"] == 150
    assert state["p3Temp"] == 160
    assert state["p4Temp"] == 170
    assert state["p1Target"] == 190
    assert state["p2Target"] == 195
    assert state["motorErr"] is True
    assert state["primeState"] is True
    assert "noPellets" not in state
    assert not board.emits("noPellets")

    # PBF OFF state and Celsius conversion.
    state_off = testing.build_state(grill, moduleIsOn=False)
    assert state_off["moduleIsOn"] is False
    state_c = testing.build_state(
        grill, isFahrenheit=False, grillTemp=275, grillSetTemp=250
    )
    assert state_c["isFahrenheit"] is False
    assert state_c["grillTemp"] == 135
    assert state_c["grillSetTemp"] == 121

    # Direct fan speed + 4 probe target commands.
    assert board.commands["set-fan-speed"](42) == "FE212aFF"
    assert board.commands["set-probe-3-temperature"](170, True) == "FE0504010700FF"
    assert board.commands["set-probe-4-temperature"](175, True) == "FE0505010705FF"


def test_pbk_differential_js_vs_bytecode():
    """Compares `PBK`'s JS `device_status_function` against its DSVM bytecode."""
    grill = grills.get_grill("PB22KAMZ")
    board = grill.control_board
    assert board._device_status_js_func is not None
    assert board.device_status_bytecode is not None

    js_only_board = grills.ControlBoard(
        name=board.name,
        commands=board.commands,
        _status_js_func=None,
        _temperatures_js_func=None,
        platform_id=board.platform_id,
        _device_status_js_func=board._device_status_js_func,
        device_status_bytecode=None,
    )

    for is_f in (True, False):
        fe0b = testing.status_frame(
            grill,
            moduleIsOn=True,
            isFahrenheit=is_f,
            grillTemp=225,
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
        fe0c = testing.temperatures_frame(
            grill,
            isFahrenheit=is_f,
            grillTemp=225,
            grillSetTemp=250,
            p1Temp=150,
            p2Temp=165,
            p1Target=190,
            p2Target=200,
        )
        vm_iot = board.parse_device_status(fe0b)
        vm_iot = board.parse_device_status(fe0c, current_status=vm_iot)
        js_iot = js_only_board.parse_device_status(fe0b)
        js_iot = js_only_board.parse_device_status(fe0c, current_status=js_iot)
        assert vm_iot is not None and js_iot is not None

        vm_state = grills.iot_status_to_state_dict(vm_iot)
        js_state = grills.iot_status_to_state_dict(js_iot)
        # PBK's bytecode omits `smokerActTemp` (kamado has no separate smoker
        # chamber); every other StateDict field must match identically.
        js_state.pop("smokerActTemp", None)
        assert vm_state == js_state


@pytest.mark.asyncio
async def test_pbf_pitboss_api_end_to_end():
    from unittest import mock

    from tests.test_api import FakeTransport

    conn = FakeTransport()
    pb = api.PitBoss(conn, "PB1300MR")
    await pb.start()
    sent: list[str] = []

    async def record_send(method: str, params: dict, *, timeout=None):
        if method == "PB.GetState":
            return {
                "sc_11": testing.status_frame(
                    pb.spec,
                    moduleIsOn=True,
                    isFahrenheit=True,
                    grillTemp=275,
                    grillSetTemp=300,
                    p1Temp=150,
                    p1Target=185,
                    p3Temp=160,
                    p4Temp=170,
                ),
                "sc_12": "",
            }
        sent.append(params["command"])
        return None

    try:
        with mock.patch.object(conn, "send_command", side_effect=record_send):
            state = await pb.get_state()
            assert state["moduleIsOn"] is True
            assert state["grillTemp"] == 275
            assert state["grillSetTemp"] == 300
            assert state["p3Temp"] == 160
            assert state["p4Temp"] == 170

            await pb.set_probe_target(3, 175)
            await pb.set_probe_target(4, 180)
            await pb.clear_notification(
                api.NotificationFlag.PROBE_1_TEMPERATURE_REACHED
            )
            with pytest.raises(UnsupportedOperation):
                await pb.clear_notification(
                    api.NotificationFlag.PROBE_3_TEMPERATURE_REACHED
                )
        assert sent == [
            "FE0504010705FF",
            "FE0505010800FF",
            "FE0502010805FF",
        ]
    finally:
        await pb.stop()
