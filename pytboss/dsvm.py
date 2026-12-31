"""Pure-Python interpreter for Dansons DSVM (`device_status_bytecode`) programs.

Matches the Pit Boss Android app's `BytecodeVM`, `IOTDeviceStatusBytecodeHost`,
and `DansonsBlueprintBytecodeExecutor` for next-generation control boards
(`PBE2`, `PBF`, `PBH`, `PBK`).
"""

from __future__ import annotations

import base64
import binascii
import copy
import math
import re
import struct
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from enum import IntEnum
from functools import lru_cache
from typing import Any

_I64_MIN = -(1 << 63)
_I64_MAX = (1 << 63) - 1
_JS_MAX_SAFE_INT = (1 << 53) - 1

_MAX_ARTIFACT_BYTES = 4_194_304
_MAX_MESSAGE_BYTES = 1_048_576
_MAX_LOCALS = 4096
_MAX_STACK_DEPTH = 4096
_MAX_STRINGS = 4096
_MAX_STRING_BYTES = 1_048_576
_MAX_IMPORTS = 1024
_MAX_RETURN_STACK_DEPTH = 4096
_MAX_INSTRUCTIONS = 100_000
_MAX_EXECUTION_STEPS = 1_000_000
_MAX_B64_LEN = ((_MAX_ARTIFACT_BYTES + 2) // 3) * 4
_HEX_RE = re.compile(r"^[0-9a-fA-F]*$")

_DEVICE_MODES: dict[str, int] = {
    "OFF": 0,
    "STANDBY": 1,
    "GRILL_MODE_PELLET": 2,
    "GRILL_MODE_CHARCOAL": 3,
    "GRILL_MODE_FAN": 4,
    "AUTO_IGNITION": 5,
    "MANUAL_IGNITION": 6,
    "GRIDDLE_MODE": 7,
}

_GRIDDLE_SET_TEMPS: dict[str, int] = {
    "unknown": 0,
    "low": 1,
    "medium": 2,
    "high": 3,
}

_STATUS_FLAGS: dict[str, int] = {
    "fanState": 1,
    "hotState": 2,
    "motorState": 4,
    "lightState": 8,
    "primeState": 16,
    "smokeState": 32,
    "autoIgnitionState": 64,
    "pelletShutdownState": 128,
}

_ERROR_FLAGS: dict[str, int] = {
    "fanErr": 1,
    "hotErr": 2,
    "motorErr": 4,
    "noPellets": 8,
    "erH": 16,
    "erL": 32,
    "rtdErr": 64,
    "pelletProbeErr": 128,
}

_NOTIFICATION_FLAGS: dict[str, int] = {
    "grillTemperatureReached": 1,
    "probe1TemperatureReached": 2,
    "probe2TemperatureReached": 4,
    "probe3TemperatureReached": 8,
    "probe4TemperatureReached": 16,
    "highTemperatureAlert": 32,
    "lowTemperatureAlert": 64,
    "readyAlert": 128,
}

_SMART_COOK_FLAGS: dict[str, int] = {
    "probe1Smart": 1,
    "probe2Smart": 2,
    "probe3Smart": 4,
    "probe4Smart": 8,
}

_STATUS_FIELDS: tuple[str, ...] = (
    "mode",
    "errorFlags",
    "statusFlags",
    "notificationFlags",
    "smartCookModeFlags",
    "grillTemp",
    "timestamp",
    "temperatureUnit",
    "probes",
    "smokerTemp",
    "recipe",
    "fanSpeed",
    "smokeLevel",
    "griddleSetTemp",
    "pelletLevel",
    "timers",
    "temperatureAlerts",
)


class DSVMError(Exception):
    """Error raised while loading or executing a DSVM bytecode program."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class Opcode(IntEnum):
    """DSVM virtual machine opcodes (format 1.0 and 1.1)."""

    PUSH_I8 = 1
    PUSH_I16 = 2
    PUSH_I32 = 3
    PUSH_I64 = 4
    PUSH_F64 = 5
    PUSH_TRUE = 6
    PUSH_FALSE = 7
    PUSH_STRING_U8 = 8
    PUSH_STRING_U16 = 9
    PUSH_NULL = 10
    PUSH_INACTIVE = 11
    PUSH_MISSING = 12
    POP = 13
    DUP = 14
    NOP = 15
    LOAD_LOCAL_U8 = 16
    LOAD_LOCAL_U16 = 17
    STORE_LOCAL_U8 = 18
    STORE_LOCAL_U16 = 19
    DUP_DEPTH_U8 = 20
    DROP_RANGE = 21

    LOAD_STREAM = 32
    SET_STREAM_OFFSET = 33
    GET_STREAM_OFFSET = 34
    GET_STREAM_LENGTH = 35
    GET_STREAM_READ_ONLY = 36
    READ_STREAM = 37
    WRITE_STREAM = 38

    ADD = 48
    SUB = 49
    MUL = 50
    DIV = 51
    MOD = 52

    TO_FLOAT = 56
    TRUNC = 57
    ROUND = 58
    FLOOR = 59
    CEIL = 60

    BIT_AND = 64
    BIT_OR = 65
    BIT_XOR = 66
    BIT_NOT = 67
    SHL = 68
    SHR = 69

    EQ = 80
    NE = 81
    LT = 82
    LE = 83
    GT = 84
    GE = 85

    AND = 88
    OR = 89
    XOR = 90
    NOT = 91

    JMP_I8 = 96
    JMP_I16 = 97
    JMP_I32 = 98
    JMP_IF_TRUE_I8 = 99
    JMP_IF_TRUE_I16 = 100
    JMP_IF_TRUE_I32 = 101
    JMP_IF_FALSE_I8 = 102
    JMP_IF_FALSE_I16 = 103
    JMP_IF_FALSE_I32 = 104
    JMP_IF_INACTIVE_I8 = 105
    JMP_IF_INACTIVE_I16 = 106
    JMP_IF_INACTIVE_I32 = 107

    CALL_HOST_U8 = 112
    CALL_HOST_U16 = 113
    CALL_U8 = 114
    CALL_U16 = 115
    RET = 116

    RETURN_TRUE = 120
    RETURN_FALSE = 121
    THROW = 122


_V1_1_OPCODES = frozenset(
    {
        Opcode.NOP,
        Opcode.DUP_DEPTH_U8,
        Opcode.DROP_RANGE,
        Opcode.CALL_U8,
        Opcode.CALL_U16,
        Opcode.RET,
    }
)


@dataclass(frozen=True, slots=True)
class _Value:
    kind: str
    value: Any = None
    utf8: bytes = b""


_NULL = _Value("null")
_INACTIVE = _Value("inactive")
_MISSING = _Value("missing")
_TRUE = _Value("boolean", True)
_FALSE = _Value("boolean", False)


@dataclass(slots=True)
class _Stream:
    data: bytearray
    offset: int = 0
    read_only: bool = True


class _BinaryReader:
    """Little-endian binary reader with bounds checks."""

    __slots__ = ("_data", "_error_code", "offset")

    def __init__(self, data: bytes, error_code: str = "INVALID_BYTECODE") -> None:
        self._data = data
        self.offset = 0
        self._error_code = error_code

    @property
    def remaining(self) -> int:
        return len(self._data) - self.offset

    def _require(self, count: int) -> None:
        if count > self.remaining:
            raise DSVMError(
                self._error_code,
                f"Bytecode is truncated at byte offset {self.offset}.",
            )

    def u8(self) -> int:
        self._require(1)
        val = self._data[self.offset]
        self.offset += 1
        return val

    def i8(self) -> int:
        self._require(1)
        val: int = struct.unpack_from("<b", self._data, self.offset)[0]
        self.offset += 1
        return val

    def u16(self) -> int:
        self._require(2)
        val: int = struct.unpack_from("<H", self._data, self.offset)[0]
        self.offset += 2
        return val

    def i16(self) -> int:
        self._require(2)
        val: int = struct.unpack_from("<h", self._data, self.offset)[0]
        self.offset += 2
        return val

    def u32(self) -> int:
        self._require(4)
        val: int = struct.unpack_from("<I", self._data, self.offset)[0]
        self.offset += 4
        return val

    def i32(self) -> int:
        self._require(4)
        val: int = struct.unpack_from("<i", self._data, self.offset)[0]
        self.offset += 4
        return val

    def i64(self) -> int:
        self._require(8)
        val: int = struct.unpack_from("<q", self._data, self.offset)[0]
        self.offset += 8
        return val

    def f64(self) -> float:
        self._require(8)
        val: float = struct.unpack_from("<d", self._data, self.offset)[0]
        self.offset += 8
        return val

    def take(self, length: int) -> bytes:
        if length < 0:
            raise DSVMError(self._error_code, "Invalid byte range length.")
        self._require(length)
        start = self.offset
        self.offset += length
        return self._data[start : self.offset]


@dataclass(frozen=True, slots=True)
class _Instruction:
    offset: int
    next_offset: int
    opcode: Opcode
    operand: Any = None
    second_operand: int | None = None
    branch_target: int | None = None
    pops: int = 0
    pushes: int = 0
    terminates: bool = False
    unconditional_branch: bool = False
    conditional_branch: bool = False
    required_stack_depth: int | None = None


@dataclass(frozen=True, slots=True)
class DSVMProgram:
    """Decoded and validated DSVM bytecode program."""

    local_count: int
    max_stack_depth: int
    strings: tuple[_Value, ...]
    imports: tuple[str, ...]
    internal_function_offsets: tuple[int, ...]
    instructions: Mapping[int, _Instruction]
    code_length: int


# Host function arity table: name -> (min_args, max_args).
_HOST_ARITIES: dict[str, tuple[int, int]] = {
    "status.setMode": (1, 1),
    "status.setGriddleSetTemp": (1, 1),
    "status.setGrillTemperature": (1, 2),
    "status.setSmokerTemperature": (1, 2),
    "status.setRecipe": (2, 2),
    "status.setTimestamp": (1, 1),
    "status.setTemperatureUnit": (1, 1),
    "status.setFanSpeed": (1, 1),
    "status.setSmokeLevel": (1, 1),
    "status.setPelletLevel": (1, 1),
    "status.setTimer": (3, 4),
    "status.setWiredProbe": (2, 3),
    "status.removeProbe": (1, 1),
    "status.setState": (2, 2),
    "status.setError": (2, 2),
    "status.setNotification": (2, 2),
    "status.setSmartCookModeFlag": (2, 2),
    "status.setTemperatureAlert": (2, 2),
}


def _decode_instruction(
    reader: _BinaryReader, offset: int, opcode: Opcode
) -> _Instruction:
    operand: Any = None
    second_operand: int | None = None
    pops = 0
    pushes = 0
    terminates = False
    unconditional_branch = False
    conditional_branch = False
    required_stack_depth: int | None = None

    if opcode == Opcode.PUSH_I8:
        operand = reader.i8()
        pushes = 1
    elif opcode == Opcode.PUSH_I16:
        operand = reader.i16()
        pushes = 1
    elif opcode == Opcode.PUSH_I32:
        operand = reader.i32()
        pushes = 1
    elif opcode == Opcode.PUSH_I64:
        operand = reader.i64()
        pushes = 1
    elif opcode == Opcode.PUSH_F64:
        operand = reader.f64()
        if not math.isfinite(operand):
            raise DSVMError(
                "INVALID_BYTECODE",
                f"PUSH_F64 at Code offset {offset} contains a non-finite value.",
            )
        pushes = 1
    elif opcode in (
        Opcode.PUSH_TRUE,
        Opcode.PUSH_FALSE,
        Opcode.PUSH_NULL,
        Opcode.PUSH_INACTIVE,
        Opcode.PUSH_MISSING,
        Opcode.LOAD_STREAM,
    ):
        pushes = 1
    elif opcode == Opcode.NOP:
        pass
    elif opcode in (Opcode.PUSH_STRING_U8, Opcode.LOAD_LOCAL_U8):
        operand = reader.u8()
        pushes = 1
    elif opcode in (Opcode.PUSH_STRING_U16, Opcode.LOAD_LOCAL_U16):
        operand = reader.u16()
        pushes = 1
    elif opcode == Opcode.STORE_LOCAL_U8:
        operand = reader.u8()
        pops = 1
    elif opcode == Opcode.STORE_LOCAL_U16:
        operand = reader.u16()
        pops = 1
    elif opcode == Opcode.POP:
        pops = 1
    elif opcode == Opcode.DUP:
        pops = 1
        pushes = 2
    elif opcode == Opcode.DUP_DEPTH_U8:
        operand = reader.u8()
        pushes = 1
        required_stack_depth = operand + 2
    elif opcode == Opcode.DROP_RANGE:
        operand = reader.u8()
        second_operand = reader.u8()
        if second_operand == 0:
            raise DSVMError(
                "INVALID_BYTECODE",
                f"DROP_RANGE at Code offset {offset} must remove at least one value.",
            )
        pops = second_operand
        required_stack_depth = operand + second_operand
    elif opcode in (Opcode.SET_STREAM_OFFSET, Opcode.WRITE_STREAM):
        pops = 2
    elif opcode in (
        Opcode.GET_STREAM_OFFSET,
        Opcode.GET_STREAM_LENGTH,
        Opcode.GET_STREAM_READ_ONLY,
        Opcode.READ_STREAM,
        Opcode.TO_FLOAT,
        Opcode.TRUNC,
        Opcode.ROUND,
        Opcode.FLOOR,
        Opcode.CEIL,
        Opcode.BIT_NOT,
        Opcode.NOT,
    ):
        pops = 1
        pushes = 1
    elif opcode in (
        Opcode.ADD,
        Opcode.SUB,
        Opcode.MUL,
        Opcode.DIV,
        Opcode.MOD,
        Opcode.BIT_AND,
        Opcode.BIT_OR,
        Opcode.BIT_XOR,
        Opcode.SHL,
        Opcode.SHR,
        Opcode.EQ,
        Opcode.NE,
        Opcode.LT,
        Opcode.LE,
        Opcode.GT,
        Opcode.GE,
        Opcode.AND,
        Opcode.OR,
        Opcode.XOR,
    ):
        pops = 2
        pushes = 1
    elif opcode == Opcode.CALL_HOST_U8:
        operand = reader.u8()
        second_operand = reader.u8()
        pops = second_operand
    elif opcode == Opcode.CALL_HOST_U16:
        operand = reader.u16()
        second_operand = reader.u8()
        pops = second_operand
    elif opcode == Opcode.CALL_U8:
        operand = reader.u8()
    elif opcode == Opcode.CALL_U16:
        operand = reader.u16()
    elif opcode in (
        Opcode.RET,
        Opcode.RETURN_TRUE,
        Opcode.RETURN_FALSE,
        Opcode.THROW,
    ):
        terminates = True
    elif opcode == Opcode.JMP_I8:
        operand = reader.i8()
        unconditional_branch = True
    elif opcode == Opcode.JMP_I16:
        operand = reader.i16()
        unconditional_branch = True
    elif opcode == Opcode.JMP_I32:
        operand = reader.i32()
        unconditional_branch = True
    elif opcode in (
        Opcode.JMP_IF_TRUE_I8,
        Opcode.JMP_IF_FALSE_I8,
        Opcode.JMP_IF_INACTIVE_I8,
    ):
        operand = reader.i8()
        pops = 1
        conditional_branch = True
    elif opcode in (
        Opcode.JMP_IF_TRUE_I16,
        Opcode.JMP_IF_FALSE_I16,
        Opcode.JMP_IF_INACTIVE_I16,
    ):
        operand = reader.i16()
        pops = 1
        conditional_branch = True
    elif opcode in (
        Opcode.JMP_IF_TRUE_I32,
        Opcode.JMP_IF_FALSE_I32,
        Opcode.JMP_IF_INACTIVE_I32,
    ):
        operand = reader.i32()
        pops = 1
        conditional_branch = True

    next_offset = reader.offset
    is_branch = unconditional_branch or conditional_branch
    branch_target = next_offset + int(operand) if is_branch else None
    return _Instruction(
        offset=offset,
        next_offset=next_offset,
        opcode=opcode,
        operand=operand,
        second_operand=second_operand,
        branch_target=branch_target,
        pops=pops,
        pushes=pushes,
        terminates=terminates,
        unconditional_branch=unconditional_branch,
        conditional_branch=conditional_branch,
        required_stack_depth=required_stack_depth,
    )


def _verify_control_flow(
    instructions: Mapping[int, _Instruction],
    code_len: int,
    max_stack_depth: int,
    internal_offsets: tuple[int, ...],
) -> None:
    """Verifies reachability, stack bounds, and merge heights (matching BytecodeVM)."""
    depths: dict[int, int | None] = {0: 0}
    for fn_off in internal_offsets:
        depths[fn_off] = None
    worklist = list(depths.keys())

    while worklist:
        off = worklist.pop()
        instr = instructions[off]
        depth = depths[off]
        required = (
            instr.required_stack_depth
            if instr.required_stack_depth is not None
            else instr.pops
        )
        if depth is not None and depth < required:
            raise DSVMError(
                "INVALID_BYTECODE",
                f"Stack underflow at Code offset {off} ({instr.opcode.name}).",
            )
        is_call = instr.opcode in (Opcode.CALL_U8, Opcode.CALL_U16)
        next_depth = (
            None if (depth is None or is_call) else depth - instr.pops + instr.pushes
        )
        if next_depth is not None and next_depth > max_stack_depth:
            raise DSVMError(
                "INVALID_BYTECODE",
                f"Stack depth {next_depth} exceeds declared maximum {max_stack_depth} at Code offset {off}.",
            )

        targets: list[int] = []
        if is_call:
            if instr.next_offset >= code_len:
                raise DSVMError(
                    "INVALID_BYTECODE",
                    f"Reachable path falls off Code after offset {off}.",
                )
            targets.append(instr.next_offset)
            targets.append(internal_offsets[int(instr.operand)])
        elif instr.unconditional_branch:
            assert instr.branch_target is not None
            targets.append(instr.branch_target)
        elif instr.conditional_branch:
            assert instr.branch_target is not None
            targets.append(instr.branch_target)
            if instr.next_offset >= code_len:
                raise DSVMError(
                    "INVALID_BYTECODE",
                    f"Reachable path falls off Code after offset {off}.",
                )
            targets.append(instr.next_offset)
        elif not instr.terminates:
            if instr.next_offset >= code_len:
                raise DSVMError(
                    "INVALID_BYTECODE",
                    f"Reachable path falls off Code after offset {off}.",
                )
            targets.append(instr.next_offset)

        for target in targets:
            if target not in depths:
                depths[target] = next_depth
                worklist.append(target)
            elif depths[target] is not None:
                if next_depth is None:
                    depths[target] = None
                    worklist.append(target)
                elif depths[target] != next_depth:
                    raise DSVMError(
                        "INVALID_BYTECODE",
                        f"Control-flow merge at Code offset {target} has inconsistent stack heights.",
                    )


def _validate_instruction_indexes(
    instr: _Instruction,
    local_count: int,
    string_count: int,
    imports: tuple[str, ...],
    internal_fn_count: int,
) -> None:
    op = instr.opcode
    if op in (Opcode.PUSH_STRING_U8, Opcode.PUSH_STRING_U16):
        if instr.operand >= string_count:
            raise DSVMError(
                "INVALID_BYTECODE",
                f"String index [{instr.operand}] out of bounds at offset {instr.offset}.",
            )
    elif op in (
        Opcode.LOAD_LOCAL_U8,
        Opcode.LOAD_LOCAL_U16,
        Opcode.STORE_LOCAL_U8,
        Opcode.STORE_LOCAL_U16,
    ):
        if instr.operand >= local_count:
            raise DSVMError(
                "INVALID_BYTECODE",
                f"Local index [{instr.operand}] out of bounds at offset {instr.offset}.",
            )
    elif op in (Opcode.CALL_HOST_U8, Opcode.CALL_HOST_U16):
        if instr.operand >= len(imports):
            raise DSVMError(
                "INVALID_BYTECODE",
                f"Import index [{instr.operand}] out of bounds at offset {instr.offset}.",
            )
        name = imports[instr.operand]
        min_args, max_args = _HOST_ARITIES[name]
        argc = instr.second_operand or 0
        if not (min_args <= argc <= max_args):
            raise DSVMError(
                "INVALID_BYTECODE",
                f"Host call [{name}] at offset {instr.offset} has invalid arg count {argc}.",
            )
    elif op in (Opcode.CALL_U8, Opcode.CALL_U16) and instr.operand >= internal_fn_count:
        raise DSVMError(
            "INVALID_BYTECODE",
            f"Internal function [{instr.operand}] out of bounds at offset {instr.offset}.",
        )


def load_program(raw: bytes) -> DSVMProgram:
    """Parses and validates a raw DSVM binary artifact."""
    if len(raw) > _MAX_ARTIFACT_BYTES:
        raise DSVMError(
            "RESOURCE_LIMIT",
            f"Bytecode artifact exceeds the {_MAX_ARTIFACT_BYTES}-byte limit.",
        )
    reader = _BinaryReader(raw)
    if reader.remaining < 12:
        raise DSVMError(
            "INVALID_BYTECODE",
            "Bytecode artifact is shorter than the 12-byte DSVM header.",
        )
    if reader.take(4) != b"DSVM":
        raise DSVMError("INVALID_BYTECODE", "Bytecode artifact has invalid DSVM magic.")

    major = reader.u8()
    minor = reader.u8()
    header_flags = reader.u16()
    section_count = reader.u16()
    reserved = reader.u16()

    if major != 1:
        raise DSVMError(
            "INVALID_BYTECODE", f"Unsupported DSVM major version [{major}]."
        )
    if minor > 1:
        raise DSVMError(
            "INVALID_BYTECODE", f"Unsupported DSVM format version [{major}.{minor}]."
        )
    if header_flags != 0 or reserved != 0:
        raise DSVMError(
            "INVALID_BYTECODE", "DSVM header flags and reserved fields must be zero."
        )

    core_count = 5 if minor >= 1 else 4
    if section_count < core_count:
        raise DSVMError(
            "INVALID_BYTECODE", "DSVM artifact is missing one or more core sections."
        )

    sections: dict[int, bytes] = {}
    for idx in range(section_count):
        kind = reader.u8()
        flags = reader.u8()
        length = reader.u32()
        if (flags & ~1) != 0:
            raise DSVMError("INVALID_BYTECODE", f"Section [{idx}] has unknown flags.")
        payload = reader.take(length)
        if idx < core_count:
            if kind != idx + 1 or flags != 1:
                raise DSVMError(
                    "INVALID_BYTECODE",
                    "Core DSVM sections must be required and in canonical order.",
                )
            sections[kind] = payload
        else:
            if 1 <= kind <= core_count:
                raise DSVMError(
                    "INVALID_BYTECODE", f"Duplicate core section kind [{kind}]."
                )
            if flags & 1:
                raise DSVMError(
                    "INVALID_BYTECODE", f"Unknown required section kind [{kind}]."
                )

    if reader.remaining != 0:
        raise DSVMError(
            "INVALID_BYTECODE",
            "Bytecode artifact contains trailing bytes after its final section.",
        )

    # Section 1: Program header (8 bytes).
    prog_bytes = sections[1]
    if len(prog_bytes) != 8:
        raise DSVMError("INVALID_BYTECODE", "Program section must be 8 bytes.")
    prog_reader = _BinaryReader(prog_bytes)
    local_count = prog_reader.u16()
    max_stack_depth = prog_reader.u16()
    prog_flags = prog_reader.u16()
    prog_reserved = prog_reader.u16()
    if prog_flags != 0 or prog_reserved != 0:
        raise DSVMError(
            "INVALID_BYTECODE", "Program flags and reserved fields must be zero."
        )
    if local_count > _MAX_LOCALS:
        raise DSVMError(
            "RESOURCE_LIMIT",
            f"Program local count exceeds the {_MAX_LOCALS}-local limit.",
        )
    if max_stack_depth > _MAX_STACK_DEPTH:
        raise DSVMError(
            "RESOURCE_LIMIT",
            f"Program stack depth exceeds the {_MAX_STACK_DEPTH}-value limit.",
        )

    # Section 2: String pool.
    str_reader = _BinaryReader(sections[2])
    str_count = str_reader.u16()
    if str_count > _MAX_STRINGS:
        raise DSVMError(
            "RESOURCE_LIMIT", f"String pool exceeds the {_MAX_STRINGS}-string limit."
        )
    strings: list[_Value] = []
    total_str_bytes = 0
    for _ in range(str_count):
        str_len = str_reader.u32()
        total_str_bytes += str_len
        if total_str_bytes > _MAX_STRING_BYTES:
            raise DSVMError(
                "RESOURCE_LIMIT",
                f"String pool exceeds the {_MAX_STRING_BYTES}-byte limit.",
            )
        raw_str = str_reader.take(str_len)
        try:
            text = raw_str.decode("utf-8")
        except UnicodeDecodeError as ex:
            raise DSVMError(
                "INVALID_BYTECODE", "String pool contains invalid UTF-8."
            ) from ex
        strings.append(_Value("string", text, raw_str))
    if str_reader.remaining != 0:
        raise DSVMError(
            "INVALID_BYTECODE", "String-pool section contains trailing bytes."
        )

    # Section 3: Function imports.
    imp_reader = _BinaryReader(sections[3])
    imp_count = imp_reader.u16()
    if imp_count > _MAX_IMPORTS:
        raise DSVMError(
            "RESOURCE_LIMIT", f"Import table exceeds the {_MAX_IMPORTS}-import limit."
        )
    imports: list[str] = []
    seen_imports: set[str] = set()
    for i in range(imp_count):
        str_idx = imp_reader.u16()
        if str_idx >= len(strings) or not strings[str_idx].value:
            raise DSVMError(
                "INVALID_BYTECODE",
                f"Import [{i}] references an invalid or empty string.",
            )
        name: str = strings[str_idx].value
        if name in seen_imports:
            raise DSVMError(
                "INVALID_BYTECODE", f"Duplicate host-function import [{name}]."
            )
        if name not in _HOST_ARITIES:
            raise DSVMError(
                "INVALID_BYTECODE", f"Unsupported host-function import [{name}]."
            )
        seen_imports.add(name)
        imports.append(name)
    if imp_reader.remaining != 0:
        raise DSVMError(
            "INVALID_BYTECODE", "Function-import section contains trailing bytes."
        )

    # Section 5 (DSVM 1.1): Internal function table.
    internal_offsets: list[int] = []
    if minor >= 1:
        fn_reader = _BinaryReader(sections[5])
        fn_count = fn_reader.u16()
        for _ in range(fn_count):
            internal_offsets.append(fn_reader.u32())
        if fn_reader.remaining != 0:
            raise DSVMError(
                "INVALID_BYTECODE",
                "Internal-function section contains trailing bytes.",
            )

    # Section 4: Code.
    code = sections[4]
    if not code:
        raise DSVMError("INVALID_BYTECODE", "Code section must not be empty.")
    code_reader = _BinaryReader(code)
    instructions: dict[int, _Instruction] = {}
    imports_tuple = tuple(imports)
    while code_reader.remaining > 0:
        if len(instructions) >= _MAX_INSTRUCTIONS:
            raise DSVMError(
                "RESOURCE_LIMIT",
                f"Code exceeds the {_MAX_INSTRUCTIONS}-instruction limit.",
            )
        offset = code_reader.offset
        raw_op = code_reader.u8()
        if raw_op >= 224:
            raise DSVMError(
                "INVALID_BYTECODE", f"Unknown extended opcode at Code offset {offset}."
            )
        try:
            opcode = Opcode(raw_op)
        except ValueError as ex:
            raise DSVMError(
                "INVALID_BYTECODE",
                f"Unknown opcode [0x{raw_op:02x}] at Code offset {offset}.",
            ) from ex
        if minor == 0 and opcode in _V1_1_OPCODES:
            raise DSVMError(
                "INVALID_BYTECODE",
                f"Opcode [{opcode.name}] at Code offset {offset} requires DSVM format 1.1.",
            )
        instr = _decode_instruction(code_reader, offset, opcode)
        _validate_instruction_indexes(
            instr, local_count, len(strings), imports_tuple, len(internal_offsets)
        )
        instructions[offset] = instr

    # Validate branch targets and internal function offsets.
    code_len = len(code)
    for instr in instructions.values():
        if instr.branch_target is not None and (
            not (0 <= instr.branch_target < code_len)
            or instr.branch_target not in instructions
        ):
            raise DSVMError(
                "INVALID_BYTECODE",
                f"Branch at Code offset {instr.offset} targets invalid offset [{instr.branch_target}].",
            )
    for fn_idx, fn_off in enumerate(internal_offsets):
        if fn_off >= code_len or fn_off not in instructions:
            raise DSVMError(
                "INVALID_BYTECODE",
                f"Internal function [{fn_idx}] targets invalid Code offset [{fn_off}].",
            )

    internal_offsets_tuple = tuple(internal_offsets)
    _verify_control_flow(
        instructions, code_len, max_stack_depth, internal_offsets_tuple
    )

    return DSVMProgram(
        local_count=local_count,
        max_stack_depth=max_stack_depth,
        strings=tuple(strings),
        imports=imports_tuple,
        internal_function_offsets=internal_offsets_tuple,
        instructions=instructions,
        code_length=code_len,
    )


@lru_cache(maxsize=64)
def load_program_b64(bytecode_b64: str) -> DSVMProgram:
    """Decodes base64 DSVM bytecode and caches the validated `DSVMProgram`."""
    if len(bytecode_b64) > _MAX_B64_LEN:
        raise DSVMError(
            "RESOURCE_LIMIT",
            f"Bytecode artifact exceeds the {_MAX_ARTIFACT_BYTES}-byte limit.",
        )
    try:
        raw = base64.b64decode(bytecode_b64, validate=True)
    except (binascii.Error, ValueError) as ex:
        raise DSVMError("INVALID_BYTECODE", "Bytecode is not valid base64.") from ex
    return load_program(raw)


_ERROR_BIT_TO_STATE_FIELD: dict[int, str] = {
    1: "fanErr",
    2: "hotErr",
    4: "motorErr",
    8: "noPellets",
    16: "highTempErr",
    32: "erL",
}

_ERROR_NAME_TO_STATE_FIELD: dict[str, str] = {
    "fanErr": "fanErr",
    "hotErr": "hotErr",
    "motorErr": "motorErr",
    "noPellets": "noPellets",
    "erH": "highTempErr",
    "erL": "erL",
}

_STATE_BIT_TO_STATE_FIELD: dict[int, str] = {
    1: "fanState",
    2: "hotState",
    4: "motorState",
    8: "lightState",
    16: "primeState",
}

_STATE_NAME_TO_STATE_FIELD: dict[str, str] = {
    "fanState": "fanState",
    "hotState": "hotState",
    "motorState": "motorState",
    "lightState": "lightState",
    "primeState": "primeState",
}


@dataclass(frozen=True)
class BytecodeDeviceStatusEmissions:
    """`IOTDeviceStatus` fields and bitmask flags a DSVM bytecode program can emit."""

    fields: frozenset[str]
    status_flags: int
    error_flags: int
    notification_flags: int
    smart_cook_flags: int


_UNKNOWN = object()


def _iter_bytecode_host_calls(
    program: DSVMProgram,
) -> Iterator[tuple[str, list[Any]]]:
    """Yields `(host_name, resolved_args)` for each `CALL_HOST_*` in `program`.

    Tracks constant literals pushed within each basic block to resolve static
    probe indices and flag arguments. Non-constant arguments are `_UNKNOWN`.
    """
    block_starts: set[int] = set(program.internal_function_offsets)
    for instr in program.instructions.values():
        if instr.branch_target is not None:
            block_starts.add(instr.branch_target)

    abstract_stack: list[Any] = []

    for offset in sorted(program.instructions):
        if offset in block_starts:
            abstract_stack.clear()
        instr = program.instructions[offset]
        op = instr.opcode

        if op in (Opcode.PUSH_I8, Opcode.PUSH_I16, Opcode.PUSH_I32, Opcode.PUSH_I64):
            abstract_stack.append(int(instr.operand))
        elif op == Opcode.PUSH_F64:
            abstract_stack.append(float(instr.operand))
        elif op in (Opcode.PUSH_STRING_U8, Opcode.PUSH_STRING_U16):
            abstract_stack.append(program.strings[int(instr.operand)].value)
        elif op == Opcode.PUSH_INACTIVE:
            abstract_stack.append(_INACTIVE)
        elif op == Opcode.PUSH_MISSING:
            abstract_stack.append(_MISSING)
        elif op == Opcode.PUSH_NULL:
            abstract_stack.append(_NULL)
        elif op == Opcode.PUSH_TRUE:
            abstract_stack.append(True)
        elif op == Opcode.PUSH_FALSE:
            abstract_stack.append(False)
        elif op == Opcode.DUP:
            top = abstract_stack[-1] if abstract_stack else _UNKNOWN
            abstract_stack.append(top)
        elif op == Opcode.DUP_DEPTH_U8:
            idx = len(abstract_stack) - 2 - int(instr.operand)
            abstract_stack.append(
                abstract_stack[idx] if 0 <= idx < len(abstract_stack) else _UNKNOWN
            )
        elif op == Opcode.DROP_RANGE:
            depth = int(instr.operand)
            count = int(instr.second_operand or 0)
            start = len(abstract_stack) - depth - count
            if start >= 0:
                del abstract_stack[start : start + count]
            else:
                abstract_stack.clear()
        elif op in (Opcode.CALL_HOST_U8, Opcode.CALL_HOST_U16):
            argc = int(instr.second_operand or 0)
            if len(abstract_stack) >= argc:
                args = abstract_stack[-argc:] if argc else []
                if argc:
                    del abstract_stack[-argc:]
            else:
                args = [_UNKNOWN] * argc
                abstract_stack.clear()
            yield program.imports[int(instr.operand)], args
        elif (
            op in (Opcode.CALL_U8, Opcode.CALL_U16)
            or instr.terminates
            or instr.unconditional_branch
        ):
            abstract_stack.clear()
        else:
            for _ in range(instr.pops):
                if abstract_stack:
                    abstract_stack.pop()
            for _ in range(instr.pushes):
                abstract_stack.append(_UNKNOWN)


def _resolve_flag_bits(flag_arg: Any, table: Mapping[str, int]) -> int:
    if flag_arg is _UNKNOWN:
        mask = 0
        for bit in table.values():
            mask |= bit
        return mask
    if isinstance(flag_arg, bool):
        return 0
    if isinstance(flag_arg, int):
        if 0 < flag_arg <= 0x80000000 and (flag_arg & (flag_arg - 1)) == 0:
            return flag_arg
        return 0
    if isinstance(flag_arg, str):
        return table.get(flag_arg, 0)
    return 0


def _flag_call_enabled_valid(args: list[Any]) -> bool:
    if len(args) < 2:
        return True
    enabled = args[1]
    return enabled is _UNKNOWN or isinstance(enabled, bool)


_HOST_CALL_TO_DEVICE_STATUS_FIELD: dict[str, str] = {
    "status.setMode": "mode",
    "status.setGriddleSetTemp": "griddleSetTemp",
    "status.setGrillTemperature": "grillTemp",
    "status.setSmokerTemperature": "smokerTemp",
    "status.setRecipe": "recipe",
    "status.setTimestamp": "timestamp",
    "status.setTemperatureUnit": "temperatureUnit",
    "status.setFanSpeed": "fanSpeed",
    "status.setSmokeLevel": "smokeLevel",
    "status.setPelletLevel": "pelletLevel",
    "status.setTimer": "timers",
    "status.setWiredProbe": "probes",
    "status.setTemperatureAlert": "temperatureAlerts",
}


@lru_cache(maxsize=64)
def inspect_bytecode_device_status(bytecode_b64: str) -> BytecodeDeviceStatusEmissions:
    """Returns the `IOTDeviceStatus` fields and bitmask flags a bytecode program emits."""
    program = load_program_b64(bytecode_b64)
    fields: set[str] = set()
    status_flags = 0
    error_flags = 0
    notification_flags = 0
    smart_cook_flags = 0

    for name, args in _iter_bytecode_host_calls(program):
        if field_name := _HOST_CALL_TO_DEVICE_STATUS_FIELD.get(name):
            fields.add(field_name)
        elif name == "status.setState":
            if _flag_call_enabled_valid(args) and (
                bits := _resolve_flag_bits(
                    args[0] if args else _UNKNOWN, _STATUS_FLAGS
                )
            ):
                fields.add("statusFlags")
                status_flags |= bits
        elif name == "status.setError":
            if _flag_call_enabled_valid(args) and (
                bits := _resolve_flag_bits(
                    args[0] if args else _UNKNOWN, _ERROR_FLAGS
                )
            ):
                fields.add("errorFlags")
                error_flags |= bits
        elif name == "status.setNotification":
            if _flag_call_enabled_valid(args) and (
                bits := _resolve_flag_bits(
                    args[0] if args else _UNKNOWN, _NOTIFICATION_FLAGS
                )
            ):
                fields.add("notificationFlags")
                notification_flags |= bits
        elif (
            name == "status.setSmartCookModeFlag"
            and _flag_call_enabled_valid(args)
            and (
                bits := _resolve_flag_bits(
                    args[0] if args else _UNKNOWN, _SMART_COOK_FLAGS
                )
            )
        ):
            fields.add("smartCookModeFlags")
            smart_cook_flags |= bits

    return BytecodeDeviceStatusEmissions(
        fields=frozenset(fields),
        status_flags=status_flags,
        error_flags=error_flags,
        notification_flags=notification_flags,
        smart_cook_flags=smart_cook_flags,
    )


@lru_cache(maxsize=64)
def inspect_bytecode_emitted_fields(bytecode_b64: str) -> frozenset[str]:
    """Returns the `StateDict` field names that a DSVM bytecode program can emit."""
    program = load_program_b64(bytecode_b64)
    emitted: set[str] = set()

    for name, args in _iter_bytecode_host_calls(program):
        argc = len(args)
        if name == "status.setMode":
            emitted.add("moduleIsOn")
        elif name == "status.setTemperatureUnit":
            emitted.add("isFahrenheit")
        elif name == "status.setGrillTemperature":
            emitted.add("grillTemp")
            if argc >= 2 and args[1] is not _INACTIVE:
                emitted.add("grillSetTemp")
        elif name == "status.setSmokerTemperature":
            emitted.add("smokerActTemp")
        elif name == "status.setRecipe":
            emitted.update(("recipeStep", "recipeTime"))
        elif name == "status.setWiredProbe":
            idx_arg = args[0] if args else _UNKNOWN
            if (
                isinstance(idx_arg, int)
                and not isinstance(idx_arg, bool)
                and idx_arg in (1, 2, 3, 4)
            ):
                emitted.add(f"p{idx_arg}Temp")
                if idx_arg in (1, 2) and argc >= 3 and args[2] is not _INACTIVE:
                    emitted.add(f"p{idx_arg}Target")
            elif idx_arg is _UNKNOWN:
                emitted.update(
                    ("p1Temp", "p2Temp", "p3Temp", "p4Temp", "p1Target", "p2Target")
                )
        elif name == "status.setError":
            flag_arg = args[0] if args else _UNKNOWN
            if isinstance(flag_arg, int) and not isinstance(flag_arg, bool):
                if mapped := _ERROR_BIT_TO_STATE_FIELD.get(flag_arg):
                    emitted.add(mapped)
            elif isinstance(flag_arg, str):
                if mapped := _ERROR_NAME_TO_STATE_FIELD.get(flag_arg):
                    emitted.add(mapped)
            elif flag_arg is _UNKNOWN:
                emitted.update(_ERROR_BIT_TO_STATE_FIELD.values())
        elif name == "status.setState":
            flag_arg = args[0] if args else _UNKNOWN
            if isinstance(flag_arg, int) and not isinstance(flag_arg, bool):
                if mapped := _STATE_BIT_TO_STATE_FIELD.get(flag_arg):
                    emitted.add(mapped)
            elif isinstance(flag_arg, str):
                if mapped := _STATE_NAME_TO_STATE_FIELD.get(flag_arg):
                    emitted.add(mapped)
            elif flag_arg is _UNKNOWN:
                emitted.update(_STATE_BIT_TO_STATE_FIELD.values())

    return frozenset(emitted)


def inspect_bytecode_symbols(
    bytecode_b64: str,
) -> tuple[frozenset[str], frozenset[str]]:
    """Returns `(imports, strings)` for a DSVM bytecode artifact."""
    program = load_program_b64(bytecode_b64)
    return (
        frozenset(program.imports),
        frozenset(v.value for v in program.strings if isinstance(v.value, str)),
    )


def _make_integer(value: int) -> _Value:
    if value < _I64_MIN or value > _I64_MAX:
        raise DSVMError("EXECUTION_ERROR", "Integer overflow.")
    return _Value("integer", value)


def _make_float(value: float) -> _Value:
    if not math.isfinite(value):
        raise DSVMError("EXECUTION_ERROR", "Floating-point value is not finite.")
    return _Value("float", value)


def _require_numeric(val: _Value, label: str) -> _Value:
    if val.kind not in ("integer", "float"):
        raise DSVMError("EXECUTION_ERROR", f"{label} must be numeric, got {val.kind}.")
    return val


def _numeric_as_float(val: _Value) -> float:
    return float(val.value)


def _require_int(val: _Value, label: str) -> int:
    if val.kind != "integer":
        raise DSVMError("EXECUTION_ERROR", f"{label} must be integer, got {val.kind}.")
    return int(val.value)


def _require_bool(val: _Value) -> bool:
    if val.kind != "boolean":
        raise DSVMError("EXECUTION_ERROR", f"Expected boolean, got {val.kind}.")
    return bool(val.value)


def _require_stream(val: _Value) -> _Stream:
    if val.kind != "stream":
        raise DSVMError("EXECUTION_ERROR", f"Expected stream, got {val.kind}.")
    return val.value  # type: ignore[no-any-return]


def _safe_int(value: int, label: str) -> int:
    if abs(value) > _JS_MAX_SAFE_INT:
        raise DSVMError(
            "EXECUTION_ERROR",
            f"{label} cannot be represented safely by IOTDeviceStatus.",
        )
    return value


def _round_half_away_from_zero(value: float) -> int:
    ax = abs(value)
    floored = math.floor(ax)
    rounded = floored + 1 if ax - floored >= 0.5 else floored
    return -rounded if value < 0 else rounded


class _DeviceStatusHost:
    """Implements `IOTDeviceStatusBytecodeHost` against a plain status dict."""

    def __init__(self, initial_status: Mapping[str, Any] | None = None) -> None:
        self.called = False
        self.status: dict[str, Any] = {
            "mode": 0,
            "errorFlags": 0,
            "statusFlags": 0,
            "notificationFlags": 0,
            "smartCookModeFlags": 0,
            "grillTemp": {"temperature": 0},
            "timestamp": int(time.time() * 1000),
            "temperatureUnit": "F",
        }
        if initial_status is not None:
            for key in _STATUS_FIELDS:
                if key in initial_status:
                    val = initial_status[key]
                    if key in ("timers", "temperatureAlerts") and val is None:
                        continue
                    if val is not None:
                        self.status[key] = copy.deepcopy(val)

        self._dispatch: dict[str, Callable[[list[_Value]], None]] = {
            "status.setMode": self._set_mode,
            "status.setGriddleSetTemp": self._set_griddle_set_temp,
            "status.setGrillTemperature": lambda a: self._set_temperature(
                a, "grillTemp"
            ),
            "status.setSmokerTemperature": lambda a: self._set_temperature(
                a, "smokerTemp"
            ),
            "status.setRecipe": self._set_recipe,
            "status.setTimestamp": lambda a: self._set_int_scalar(a, "timestamp"),
            "status.setTemperatureUnit": self._set_temperature_unit,
            "status.setFanSpeed": lambda a: self._set_num_scalar(a, "fanSpeed"),
            "status.setSmokeLevel": lambda a: self._set_num_scalar(a, "smokeLevel"),
            "status.setPelletLevel": lambda a: self._set_num_scalar(a, "pelletLevel"),
            "status.setTimer": self._set_timer,
            "status.setWiredProbe": self._set_wired_probe,
            "status.removeProbe": self._remove_probe,
            "status.setState": lambda a: self._set_flag(
                a, _STATUS_FLAGS, "statusFlags"
            ),
            "status.setError": lambda a: self._set_flag(a, _ERROR_FLAGS, "errorFlags"),
            "status.setNotification": lambda a: self._set_flag(
                a, _NOTIFICATION_FLAGS, "notificationFlags"
            ),
            "status.setSmartCookModeFlag": lambda a: self._set_flag(
                a, _SMART_COOK_FLAGS, "smartCookModeFlags"
            ),
            "status.setTemperatureAlert": self._set_temperature_alert,
        }

    def invoke(self, name: str, args: list[_Value]) -> None:
        self.called = True
        self._dispatch[name](args)

    @staticmethod
    def _required_inactive(
        args: list[_Value], required_indices: tuple[int, ...]
    ) -> bool:
        for idx in required_indices:
            val = args[idx] if idx < len(args) else _MISSING
            if val.kind == "missing":
                raise DSVMError(
                    "HOST_ERROR", f"Required host argument [{idx}] is Missing."
                )
            if val.kind == "inactive":
                return True
        return False

    @staticmethod
    def _numeric(val: _Value, label: str) -> int | float:
        if val.kind == "integer":
            return _safe_int(int(val.value), label)
        if val.kind == "float" and math.isfinite(val.value):
            return float(val.value)
        raise DSVMError("HOST_ERROR", f"{label} must be Integer or Float.")

    @staticmethod
    def _int_number(val: _Value, label: str) -> int:
        if val.kind != "integer":
            raise DSVMError("HOST_ERROR", f"{label} must be Integer.")
        return _safe_int(int(val.value), label)

    @classmethod
    def _non_negative_int(cls, val: _Value, label: str) -> int:
        num = cls._int_number(val, label)
        if num < 0:
            raise DSVMError("HOST_ERROR", f"{label} must be non-negative.")
        return num

    @staticmethod
    def _string(val: _Value, label: str) -> str:
        if val.kind != "string":
            raise DSVMError("HOST_ERROR", f"{label} must be String.")
        return str(val.value)

    @staticmethod
    def _bool(val: _Value, label: str) -> bool:
        if val.kind != "boolean":
            raise DSVMError("HOST_ERROR", f"{label} must be Boolean.")
        return bool(val.value)

    @classmethod
    def _enum_name_or_int(
        cls, val: _Value, table: Mapping[str, int], label: str
    ) -> int:
        if val.kind == "integer":
            return cls._int_number(val, label)
        if val.kind == "string":
            if val.value in table:
                return table[val.value]
            raise DSVMError("HOST_ERROR", f"{label} name is invalid: {val.value}.")
        raise DSVMError("HOST_ERROR", f"{label} must be Integer or String.")

    def _set_mode(self, args: list[_Value]) -> None:
        if self._required_inactive(args, (0,)):
            return
        self.status["mode"] = self._enum_name_or_int(
            args[0], _DEVICE_MODES, "Device mode"
        )

    def _set_griddle_set_temp(self, args: list[_Value]) -> None:
        if self._required_inactive(args, (0,)):
            return
        self.status["griddleSetTemp"] = self._enum_name_or_int(
            args[0], _GRIDDLE_SET_TEMPS, "Griddle set temperature"
        )

    def _set_temperature(self, args: list[_Value], field_name: str) -> None:
        if self._required_inactive(args, (0,)):
            return
        if args[0].kind == "null":
            return
        entry: dict[str, Any] = {"temperature": self._numeric(args[0], "Temperature")}
        sp = args[1] if len(args) > 1 else _MISSING
        if sp.kind not in ("missing", "inactive"):
            entry["setPoint"] = (
                None if sp.kind == "null" else self._numeric(sp, "Set Point")
            )
        self.status[field_name] = entry

    def _set_recipe(self, args: list[_Value]) -> None:
        if self._required_inactive(args, (0, 1)):
            return
        self.status["recipe"] = {
            "recipeStep": self._int_number(args[0], "Recipe Step"),
            "recipeTime": self._int_number(args[1], "Recipe Time"),
        }

    def _set_int_scalar(self, args: list[_Value], field_name: str) -> None:
        if self._required_inactive(args, (0,)):
            return
        self.status[field_name] = self._int_number(args[0], field_name)

    def _set_num_scalar(self, args: list[_Value], field_name: str) -> None:
        if self._required_inactive(args, (0,)):
            return
        self.status[field_name] = self._numeric(args[0], field_name)

    def _set_temperature_unit(self, args: list[_Value]) -> None:
        if self._required_inactive(args, (0,)):
            return
        unit = self._string(args[0], "Temperature unit")
        if unit not in ("F", "C"):
            raise DSVMError("HOST_ERROR", "Temperature unit must be F or C.")
        self.status["temperatureUnit"] = unit

    def _set_timer(self, args: list[_Value]) -> None:
        if self._required_inactive(args, (0, 1, 2)):
            return
        timer: dict[str, Any] = {
            "timerId": self._non_negative_int(args[0], "Timer ID"),
            "time": self._int_number(args[1], "Timer time"),
            "remaining": self._int_number(args[2], "Timer remaining"),
        }
        end_time = args[3] if len(args) > 3 else _MISSING
        if end_time.kind not in ("missing", "inactive"):
            timer["endTime"] = self._int_number(end_time, "Timer end time")
        timers: list[dict[str, Any]] = self.status.setdefault("timers", [])
        for idx, existing in enumerate(timers):
            if existing.get("timerId") == timer["timerId"]:
                timers[idx] = timer
                return
        timers.append(timer)

    def _set_wired_probe(self, args: list[_Value]) -> None:
        if self._required_inactive(args, (0, 1)):
            return
        probe_idx = self._non_negative_int(args[0], "Probe Index")
        if args[1].kind == "null":
            self._remove_probe_index(probe_idx)
            return
        probe: dict[str, Any] = {
            "probeType": "wired",
            "probeIndex": probe_idx,
            "temperature": self._numeric(args[1], "Probe temperature"),
        }
        sp = args[2] if len(args) > 2 else _MISSING
        if sp.kind not in ("missing", "inactive"):
            probe["setPoint"] = (
                None if sp.kind == "null" else self._numeric(sp, "Probe set point")
            )
        probes: list[dict[str, Any]] = self.status.setdefault("probes", [])
        for idx, existing in enumerate(probes):
            if existing.get("probeIndex") == probe_idx:
                probes[idx] = probe
                return
        probes.append(probe)

    def _remove_probe(self, args: list[_Value]) -> None:
        if self._required_inactive(args, (0,)):
            return
        self._remove_probe_index(self._non_negative_int(args[0], "Probe Index"))

    def _remove_probe_index(self, probe_idx: int) -> None:
        probes = self.status.get("probes")
        if not isinstance(probes, list):
            return
        self.status["probes"] = [p for p in probes if p.get("probeIndex") != probe_idx]

    def _set_flag(
        self, args: list[_Value], table: Mapping[str, int], field_name: str
    ) -> None:
        if self._required_inactive(args, (0, 1)):
            return
        flag_arg = args[0]
        if flag_arg.kind == "string":
            bit = table.get(flag_arg.value)
            if bit is None:
                return
        elif flag_arg.kind == "integer":
            bit = _safe_int(int(flag_arg.value), "Flag identifier")
            if bit <= 0 or bit > 0x80000000 or (bit & (bit - 1)) != 0:
                raise DSVMError(
                    "HOST_ERROR",
                    "Flag identifier must be a single bit in a 32-bit mask.",
                )
        else:
            raise DSVMError("HOST_ERROR", "Flag identifier must be Integer or String.")

        enabled = self._bool(args[1], "Flag value")
        current = int(self.status[field_name])
        self.status[field_name] = (current | bit) if enabled else (current & ~bit)

    def _set_temperature_alert(self, args: list[_Value]) -> None:
        if self._required_inactive(args, (0, 1)):
            return
        alert_type = self._string(args[0], "Temperature alert type")
        if alert_type not in ("high-temperature", "low-temperature"):
            return
        val_arg = args[1]
        if val_arg.kind == "null":
            alerts = self.status.get("temperatureAlerts")
            if isinstance(alerts, dict):
                alerts.pop(alert_type, None)
            return
        alerts = self.status.setdefault("temperatureAlerts", {})
        alerts[alert_type] = self._numeric(val_arg, "Temperature alert")


def _pop(stack: list[_Value], opcode: Opcode) -> _Value:
    if not stack:
        raise DSVMError(
            "EXECUTION_ERROR", f"Operand stack underflow during {opcode.name}."
        )
    return stack.pop()


def _run_program(
    program: DSVMProgram,
    message_bytes: bytes,
    host: _DeviceStatusHost,
) -> bool:
    """Executes `program` on `message_bytes`. Returns True on `RETURN_TRUE`."""
    if len(message_bytes) > _MAX_MESSAGE_BYTES:
        raise DSVMError(
            "RESOURCE_LIMIT",
            f"Device message exceeds the {_MAX_MESSAGE_BYTES}-byte limit.",
        )

    stream = _Stream(bytearray(message_bytes), offset=0, read_only=True)
    stream_val = _Value("stream", stream)
    locals_table: list[_Value] = [_INACTIVE] * program.local_count
    stack: list[_Value] = []
    return_stack: list[int] = []
    pc = 0
    steps = 0
    instructions = program.instructions

    while True:
        if steps >= _MAX_EXECUTION_STEPS:
            raise DSVMError(
                "RESOURCE_LIMIT",
                f"Execution exceeded the {_MAX_EXECUTION_STEPS}-instruction step limit.",
            )
        instr = instructions.get(pc)
        if instr is None:
            raise DSVMError(
                "EXECUTION_ERROR",
                f"Program counter [{pc}] is not an instruction boundary.",
            )
        steps += 1
        next_pc = instr.next_offset
        op = instr.opcode

        if op in (Opcode.PUSH_I8, Opcode.PUSH_I16, Opcode.PUSH_I32, Opcode.PUSH_I64):
            stack.append(_make_integer(int(instr.operand)))
        elif op == Opcode.PUSH_F64:
            stack.append(_make_float(float(instr.operand)))
        elif op == Opcode.PUSH_TRUE:
            stack.append(_TRUE)
        elif op == Opcode.PUSH_FALSE:
            stack.append(_FALSE)
        elif op in (Opcode.PUSH_STRING_U8, Opcode.PUSH_STRING_U16):
            stack.append(program.strings[int(instr.operand)])
        elif op == Opcode.PUSH_NULL:
            stack.append(_NULL)
        elif op == Opcode.PUSH_INACTIVE:
            stack.append(_INACTIVE)
        elif op == Opcode.PUSH_MISSING:
            stack.append(_MISSING)
        elif op == Opcode.NOP:
            pass
        elif op == Opcode.POP:
            _pop(stack, op)
        elif op == Opcode.DUP:
            top = _pop(stack, op)
            stack.append(top)
            stack.append(top)
        elif op == Opcode.DUP_DEPTH_U8:
            depth = int(instr.operand)
            idx = len(stack) - 2 - depth
            if idx < 0 or idx >= len(stack):
                raise DSVMError(
                    "EXECUTION_ERROR",
                    f"DUP_DEPTH_U8 depth {depth} is outside the operand stack.",
                )
            stack.append(stack[idx])
        elif op == Opcode.DROP_RANGE:
            depth = int(instr.operand)
            count = int(instr.second_operand or 0)
            start = len(stack) - depth - count
            if count == 0 or start < 0:
                raise DSVMError(
                    "EXECUTION_ERROR",
                    f"DROP_RANGE depth {depth}, count {count} is outside the operand stack.",
                )
            del stack[start : start + count]
        elif op in (Opcode.LOAD_LOCAL_U8, Opcode.LOAD_LOCAL_U16):
            stack.append(locals_table[int(instr.operand)])
        elif op in (Opcode.STORE_LOCAL_U8, Opcode.STORE_LOCAL_U16):
            locals_table[int(instr.operand)] = _pop(stack, op)
        elif op == Opcode.LOAD_STREAM:
            stack.append(stream_val)
        elif op == Opcode.SET_STREAM_OFFSET:
            offset_val = _pop(stack, op)
            s_val = _pop(stack, op)
            s = _require_stream(s_val)
            new_off = _safe_int(
                _require_int(offset_val, "Stream offset"), "Stream offset"
            )
            if new_off < 0 or new_off > len(s.data):
                raise DSVMError(
                    "EXECUTION_ERROR",
                    f"Stream offset {new_off} is outside 0 through {len(s.data)}.",
                )
            s.offset = new_off
        elif op == Opcode.GET_STREAM_OFFSET:
            s = _require_stream(_pop(stack, op))
            stack.append(_make_integer(s.offset))
        elif op == Opcode.GET_STREAM_LENGTH:
            s = _require_stream(_pop(stack, op))
            stack.append(_make_integer(len(s.data)))
        elif op == Opcode.GET_STREAM_READ_ONLY:
            s = _require_stream(_pop(stack, op))
            stack.append(_TRUE if s.read_only else _FALSE)
        elif op == Opcode.READ_STREAM:
            s = _require_stream(_pop(stack, op))
            if s.offset >= len(s.data):
                raise DSVMError(
                    "EXECUTION_ERROR",
                    f"Cannot read stream byte at offset {s.offset} from a {len(s.data)}-byte stream.",
                )
            byte = s.data[s.offset]
            s.offset += 1
            stack.append(_make_integer(byte))
        elif op == Opcode.WRITE_STREAM:
            byte_val = _pop(stack, op)
            s = _require_stream(_pop(stack, op))
            b = _safe_int(_require_int(byte_val, "Stream byte"), "Stream byte")
            if s.read_only:
                raise DSVMError(
                    "EXECUTION_ERROR", "Cannot write to a read-only DataStream."
                )
            if not 0 <= b <= 255:
                raise DSVMError(
                    "EXECUTION_ERROR", "Stream byte must be between 0 and 255."
                )
            if s.offset < len(s.data):
                s.data[s.offset] = b
            else:
                s.data.append(b)
            s.offset += 1
        elif op in (Opcode.ADD, Opcode.SUB, Opcode.MUL, Opcode.DIV, Opcode.MOD):
            right = _pop(stack, op)
            left = _pop(stack, op)
            if left.kind == "inactive" or right.kind == "inactive":
                stack.append(_INACTIVE)
            elif op == Opcode.MOD:
                a = _require_int(left, "MOD left operand")
                b = _require_int(right, "MOD right operand")
                if b == 0:
                    raise DSVMError("EXECUTION_ERROR", "Modulo by zero.")
                rem = abs(a) % abs(b)
                stack.append(_make_integer(-rem if a < 0 else rem))
            else:
                _require_numeric(left, f"{op.name} left operand")
                _require_numeric(right, f"{op.name} right operand")
                if op == Opcode.DIV:
                    denom = _numeric_as_float(right)
                    if denom == 0.0:
                        raise DSVMError("EXECUTION_ERROR", "Division by zero.")
                    stack.append(_make_float(_numeric_as_float(left) / denom))
                elif left.kind == "integer" and right.kind == "integer":
                    if op == Opcode.ADD:
                        res = int(left.value) + int(right.value)
                    elif op == Opcode.SUB:
                        res = int(left.value) - int(right.value)
                    else:
                        res = int(left.value) * int(right.value)
                    stack.append(_make_integer(res))
                else:
                    lf = _numeric_as_float(left)
                    rf = _numeric_as_float(right)
                    if op == Opcode.ADD:
                        fres = lf + rf
                    elif op == Opcode.SUB:
                        fres = lf - rf
                    else:
                        fres = lf * rf
                    stack.append(_make_float(fres))
        elif op in (
            Opcode.TO_FLOAT,
            Opcode.TRUNC,
            Opcode.ROUND,
            Opcode.FLOOR,
            Opcode.CEIL,
        ):
            val = _pop(stack, op)
            if val.kind == "inactive":
                stack.append(_INACTIVE)
            else:
                _require_numeric(val, f"{op.name} operand")
                if op == Opcode.TO_FLOAT:
                    stack.append(
                        val if val.kind == "float" else _make_float(float(val.value))
                    )
                elif val.kind == "integer":
                    stack.append(val)
                else:
                    fv = float(val.value)
                    if op == Opcode.TRUNC:
                        iv = math.trunc(fv)
                    elif op == Opcode.FLOOR:
                        iv = math.floor(fv)
                    elif op == Opcode.CEIL:
                        iv = math.ceil(fv)
                    else:
                        iv = _round_half_away_from_zero(fv)
                    stack.append(_make_integer(iv))
        elif op in (
            Opcode.BIT_AND,
            Opcode.BIT_OR,
            Opcode.BIT_XOR,
            Opcode.BIT_NOT,
            Opcode.SHL,
            Opcode.SHR,
        ):
            right = _pop(stack, op)
            if right.kind == "inactive":
                if op != Opcode.BIT_NOT:
                    _pop(stack, op)
                stack.append(_INACTIVE)
            elif op == Opcode.BIT_NOT:
                stack.append(_make_integer(~_require_int(right, "BIT_NOT operand")))
            else:
                left = _pop(stack, op)
                if left.kind == "inactive":
                    stack.append(_INACTIVE)
                else:
                    a = _require_int(left, f"{op.name} left operand")
                    b = _require_int(right, f"{op.name} right operand")
                    if op == Opcode.BIT_AND:
                        stack.append(_make_integer(a & b))
                    elif op == Opcode.BIT_OR:
                        stack.append(_make_integer(a | b))
                    elif op == Opcode.BIT_XOR:
                        stack.append(_make_integer(a ^ b))
                    else:
                        if not 0 <= b <= 63:
                            raise DSVMError(
                                "EXECUTION_ERROR",
                                "Shift amount must be between 0 and 63.",
                            )
                        stack.append(
                            _make_integer(a << b if op == Opcode.SHL else a >> b)
                        )
        elif op in (Opcode.EQ, Opcode.NE, Opcode.LT, Opcode.LE, Opcode.GT, Opcode.GE):
            right = _pop(stack, op)
            left = _pop(stack, op)
            if left.kind == "inactive" or right.kind == "inactive":
                stack.append(_INACTIVE)
            elif left.kind == "missing" or right.kind == "missing":
                raise DSVMError(
                    "EXECUTION_ERROR", "Missing cannot participate in comparisons."
                )
            elif left.kind == "stream" or right.kind == "stream":
                raise DSVMError(
                    "EXECUTION_ERROR", "DataStream cannot participate in comparisons."
                )
            else:
                eq_only = op in (Opcode.EQ, Opcode.NE)
                order: int | None = None
                equal = False
                if left.kind == "null" or right.kind == "null":
                    equal = left.kind == "null" and right.kind == "null"
                elif left.kind in ("integer", "float") and right.kind in (
                    "integer",
                    "float",
                ):
                    if left.kind == "integer" and right.kind == "integer":
                        a_v, b_v = int(left.value), int(right.value)
                        order = -1 if a_v < b_v else (1 if a_v > b_v else 0)
                    else:
                        a_f, b_f = _numeric_as_float(left), _numeric_as_float(right)
                        order = -1 if a_f < b_f else (1 if a_f > b_f else 0)
                    equal = order == 0
                elif left.kind == "string" and right.kind == "string":
                    order = (
                        -1
                        if left.utf8 < right.utf8
                        else (1 if left.utf8 > right.utf8 else 0)
                    )
                    equal = order == 0
                elif left.kind == "boolean" and right.kind == "boolean":
                    if not eq_only:
                        raise DSVMError(
                            "EXECUTION_ERROR",
                            "Boolean values support only EQ and NE comparisons.",
                        )
                    equal = bool(left.value) is bool(right.value)
                else:
                    raise DSVMError(
                        "EXECUTION_ERROR",
                        f"{op.name} operands have incompatible types.",
                    )

                if op == Opcode.EQ:
                    result_bool = equal
                elif op == Opcode.NE:
                    result_bool = not equal
                elif op == Opcode.LT:
                    result_bool = order is not None and order < 0
                elif op == Opcode.LE:
                    result_bool = order is not None and order <= 0
                elif op == Opcode.GT:
                    result_bool = order is not None and order > 0
                else:
                    result_bool = order is not None and order >= 0
                stack.append(_TRUE if result_bool else _FALSE)
        elif op in (Opcode.AND, Opcode.OR, Opcode.XOR, Opcode.NOT):
            right = _pop(stack, op)
            if right.kind == "inactive":
                if op != Opcode.NOT:
                    _pop(stack, op)
                stack.append(_INACTIVE)
            elif op == Opcode.NOT:
                stack.append(_FALSE if _require_bool(right) else _TRUE)
            else:
                left = _pop(stack, op)
                if left.kind == "inactive":
                    stack.append(_INACTIVE)
                else:
                    lb = _require_bool(left)
                    rb = _require_bool(right)
                    if op == Opcode.AND:
                        res_b = lb and rb
                    elif op == Opcode.OR:
                        res_b = lb or rb
                    else:
                        res_b = lb != rb
                    stack.append(_TRUE if res_b else _FALSE)
        elif op in (Opcode.JMP_I8, Opcode.JMP_I16, Opcode.JMP_I32):
            assert instr.branch_target is not None
            next_pc = instr.branch_target
        elif op in (
            Opcode.JMP_IF_TRUE_I8,
            Opcode.JMP_IF_TRUE_I16,
            Opcode.JMP_IF_TRUE_I32,
        ):
            val = _pop(stack, op)
            if val.kind != "inactive" and _require_bool(val):
                assert instr.branch_target is not None
                next_pc = instr.branch_target
        elif op in (
            Opcode.JMP_IF_FALSE_I8,
            Opcode.JMP_IF_FALSE_I16,
            Opcode.JMP_IF_FALSE_I32,
        ):
            val = _pop(stack, op)
            if val.kind != "inactive" and not _require_bool(val):
                assert instr.branch_target is not None
                next_pc = instr.branch_target
        elif op in (
            Opcode.JMP_IF_INACTIVE_I8,
            Opcode.JMP_IF_INACTIVE_I16,
            Opcode.JMP_IF_INACTIVE_I32,
        ):
            val = _pop(stack, op)
            if val.kind == "inactive":
                assert instr.branch_target is not None
                next_pc = instr.branch_target
        elif op in (Opcode.CALL_HOST_U8, Opcode.CALL_HOST_U16):
            argc = int(instr.second_operand or 0)
            if len(stack) < argc:
                raise DSVMError(
                    "EXECUTION_ERROR", f"Operand stack underflow during {op.name}."
                )
            start = len(stack) - argc
            call_args = stack[start:]
            del stack[start:]
            host.invoke(program.imports[int(instr.operand)], call_args)
        elif op in (Opcode.CALL_U8, Opcode.CALL_U16):
            if len(return_stack) >= _MAX_RETURN_STACK_DEPTH:
                raise DSVMError(
                    "RESOURCE_LIMIT",
                    f"Return stack exceeds the {_MAX_RETURN_STACK_DEPTH}-entry limit.",
                )
            return_stack.append(next_pc)
            next_pc = program.internal_function_offsets[int(instr.operand)]
        elif op == Opcode.RET:
            if not return_stack:
                raise DSVMError(
                    "EXECUTION_ERROR", "RET executed with an empty return stack."
                )
            next_pc = return_stack.pop()
        elif op == Opcode.RETURN_TRUE:
            return True
        elif op == Opcode.RETURN_FALSE:
            return False
        elif op == Opcode.THROW:
            raise DSVMError(
                "EXECUTION_ERROR", "Bytecode program terminated with an error."
            )

        if len(stack) > program.max_stack_depth:
            raise DSVMError(
                "EXECUTION_ERROR",
                f"Operand stack depth {len(stack)} exceeds declared maximum {program.max_stack_depth}.",
            )
        pc = next_pc


def execute_device_status_bytecode(
    bytecode_b64: str,
    message: str,
    current_status: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Executes a board's DSVM `device_status_bytecode` against a hex `message`.

    Returns the updated `IOTDeviceStatus` dict when the program succeeds
    (`RETURN_TRUE`) and invokes at least one host function, or `None` if
    `message` is not valid hex, the program rejects the message
    (`RETURN_FALSE`), makes no host calls (such as `PBK` skipping short or
    unknown frames), or fails execution.
    """
    if (
        not isinstance(message, str)
        or len(message) % 2 != 0
        or len(message) > _MAX_MESSAGE_BYTES * 2
        or not _HEX_RE.fullmatch(message)
    ):
        return None
    message_bytes = bytes.fromhex(message)
    try:
        program = load_program_b64(bytecode_b64)
        host = _DeviceStatusHost(current_status)
        if _run_program(program, message_bytes, host) and host.called:
            return host.status
    except DSVMError:
        return None
    return None
