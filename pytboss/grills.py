"""Functions to read the grill data."""

import json
import math
import re
import threading
from collections.abc import Collection, Container, Iterable, Mapping
from dataclasses import dataclass, field
from enum import IntEnum, IntFlag
from functools import cache
from importlib import resources
from typing import Any, Literal, TypedDict, cast

from dukpy.evaljs import JSInterpreter

from .dsvm import (
    DSVMError,
    execute_device_status_bytecode,
    inspect_bytecode_device_status,
    inspect_bytecode_emitted_fields,
    inspect_bytecode_symbols,
)
from .exceptions import InvalidGrill

_INTERPRETERS = threading.local()
"""One JavaScript interpreter for each thread.

`dukpy.evaljs()` makes a new interpreter for each call, and each interpreter
reads three `.js` files from disk. To parse one state reply, the code runs two
functions. Thus, one request causes six file reads, and an asyncio caller does
these reads on its event loop.

It is safe to use one interpreter again. Each function is complete by itself
and runs as a global script. An interpreter continues to work after a failed
run. Each thread has its own interpreter, because the code calls `get_grill()`
through `asyncio.to_thread`. Thus, the parsing can occur on different threads,
and the documentation does not say that a QuickJS context is thread-safe.
"""


def _run_js(code: str, **kwargs: Any) -> Any:
    """Runs `code` on the interpreter of this thread."""
    interpreter = getattr(_INTERPRETERS, "interpreter", None)
    if interpreter is None:
        interpreter = JSInterpreter()
        _INTERPRETERS.interpreter = interpreter
    return interpreter.evaljs(code, **kwargs)


@cache
def _get_grills() -> dict[str, Any]:
    """Loads the grill data, and puts the control board data in each grill.

    grills.json keeps each control board one time. Each grill refers to its board
    by name. 147 models share twenty boards. When each model had a full copy of
    its board, the file was more than three times larger. The code attaches the
    shared board object, not a copy. The board data was the same for all models
    on a board. Thus, callers get the same structure as before, and all models on
    one board share one dict.
    """
    data = json.loads(resources.files(__package__).joinpath("grills.json").read_text())
    control_boards = data["control_boards"]
    grills = data["grills"]
    for grill in grills.values():
        grill["control_board"] = control_boards[grill["control_board"]]
    return grills


UNSUPPORTED_MODELS = (
    "PBX - test 1",  # The data format is not standard.
)

# The Louisiana Grills boards (LBL, LFS) use parsing code that was copied from
# the PitBoss code. The vendor did not change it for their shorter message,
# which has no smoker temperature field. Thus, the code removes two fields:
#
#   * smokerActTemp has no bytes of its own. In the FE0B message, it uses the
#     same position as p4Temp. In FE0C, it uses the position of the grill
#     setpoint. Thus, the combined value would change with the message that
#     arrived last. The two values are both incorrect. The LFS models have four
#     meat probes, so p4Temp is a real probe, not a chamber sensor. The LBL
#     models have two probes, so the value is always 960 (None).
#   * The grill temperature bytes are 20-22. These are also the bytes of
#     moduleIsOn (21) and err1 (22). Each byte in these messages holds one
#     digit, so no message can give correct values for both.
#
# The code removes the two fields after parsing. It does not change the
# positions to values that we guess. Thus, the vendor code stays the same as
# in grills.json. The grill temperatures come from the FE0C reply. All other
# boards already work this way. PBL also comments out the same switch block in
# its status code.
DROPPED_STATUS_FIELDS = {
    "LBL": frozenset({"smokerActTemp", "grillSetTemp", "grillTemp"}),
    "LFS": frozenset({"smokerActTemp", "grillSetTemp", "grillTemp"}),
}

DROPPED_TEMPERATURE_FIELDS = {
    "LBL": frozenset({"smokerActTemp"}),
    "LFS": frozenset({"smokerActTemp"}),
    # On PBVA, p4Temp also has no bytes of its own. In the FE0C message, it
    # uses the same position as grillSetTemp. The models with this board have
    # two meat probes. Thus, p4Temp shows the grill setpoint as a probe value.
    # The conversion code also does not change it, so on a Celsius grill the
    # incorrect value also stays in Fahrenheit. The status code does not give
    # p4Temp (all its temperature code is commented out).
    "PBVA": frozenset({"p4Temp"}),
}

# The temperature code of these boards sets these fields, but does not
# change them with its `ftoc` function. Thus, they stay in Fahrenheit, but
# all the other fields change to Celsius. One reply then has temperatures in
# two units, and nothing shows which unit each field uses. The code changes
# these fields to Celsius here, but only when the message uses Celsius.
# `grills.json` is generated, and you must not edit it manually (see
# REVIEW.md). `DROPPED_*_FIELDS` uses the same structure (one entry for each
# board) for the same type of error in the vendor code.
UNCONVERTED_FAHRENHEIT_FIELDS = {
    "PBA": frozenset({"p4Temp", "smokerActTemp"}),
    "PBE": frozenset({"p4Temp", "smokerActTemp"}),
    "PBT": frozenset({"p4Temp", "smokerActTemp"}),
}

# Lists of temperature setpoints. When the code parses the model data, these
# lists replace `temp_increment`. The key is the model name. The board ignores
# setpoints that are not in its own list. `set_grill_temperature()` changes
# the value to the nearest value in this list. Thus, if the list is
# incorrect, the user cannot select some real setpoints, or the code sends
# setpoints that the board ignores.
#
# In the model data, the list for `PB1100PSC2` is
# `180/200/225/250/300/350/400/450/475/500`. But a real board has nineteen
# steps (pytboss#633): each 10F from 180 to 300, then 325/350/375/400/450/500.
# The other `PBL` models `PB850PS2`, `PB1150PS2` and `PB1600PS1` already have
# this list.
#
# The two lists are both real. A firmware update in January 2021 for the Pro
# Series PID controllers changed the steps to 10F up to 300F, and removed 225F
# and 475F. Users had to send the controllers in, or replace them. This code
# uses the new list, because it is the only list that somebody checked. Thus,
# a PB1100PSC2 with the old firmware gets a list with too many steps, and the
# board ignores the setpoints that it does not have. The code cannot select the
# list by firmware version. `get_firmware_version()` gives the version of the
# WiFi module, not of the controller MCU, and no RPC gives the step table of
# the board.
#
# `PB1100PSC3` is the only other `PBL` model with the ten-value list. We do
# not change it, because nobody has reported a problem. We do not know that
# its board has only ten steps.
#
# The change is here, not in the data. `grills.json` is generated each week,
# and you must not edit it manually (see REVIEW.md). REVIEW.md says that
# `from_dict` is the place to change how the code uses a value.
TEMP_INCREMENT_OVERRIDES = {
    "PB1100PSC2": (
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
    ),
}
"""The values are tuples, not lists. The code copies the value into each
`Grill` for the model. If the value was a shared list, one caller could change
it, and that change would go into the table for all later callers."""

# Spelling mistakes in the vendor's command names (slugs), and the correct
# name for each.
_COMMAND_SLUG_OVERRIDES = {
    "set-prove-1-temperature": "set-probe-1-temperature",
}


_COMMAND_JS_TMPL = """\
function command() {
    var formatHex = function(n) {
        var t = '0' + parseInt(n).toString(16);
        return t.substring(t.length - 2)
    };
    var formatDecimal = function(n) {
        var t = '000' + parseInt(n).toString(10);
        return t.substring(t.length - 3);
    };
    %s
}
command.apply(null, dukpy['args']);
"""

_IOT_DEVICE_STATUS_JS = """\
    var makeEnum = function(pairs) {
        var obj = {};
        for (var i = 0; i < pairs.length; i++) {
            var name = pairs[i][0];
            var val = pairs[i][1];
            obj[name] = val;
            obj[val] = name;
        }
        return obj;
    };
    var IOTDeviceMode = makeEnum([
        ['OFF', 0],
        ['STANDBY', 1],
        ['GRILL_MODE_PELLET', 2],
        ['GRILL_MODE_CHARCOAL', 3],
        ['GRILL_MODE_FAN', 4],
        ['AUTO_IGNITION', 5],
        ['MANUAL_IGNITION', 6],
        ['GRIDDLE_MODE', 7]
    ]);
    var IOTErrorFlags = makeEnum([
        ['none', 0],
        ['fanErr', 1],
        ['hotErr', 2],
        ['motorErr', 4],
        ['noPellets', 8],
        ['erH', 16],
        ['erL', 32],
        ['rtdErr', 64],
        ['pelletProbeErr', 128]
    ]);
    // PBK's vendor JS references `status.Errors.motErr` instead of `motorErr`.
    IOTErrorFlags.motErr = IOTErrorFlags.motorErr;
    var IOTStatusFlags = makeEnum([
        ['none', 0],
        ['fanState', 1],
        ['hotState', 2],
        ['motorState', 4],
        ['lightState', 8],
        ['primeState', 16],
        ['smokeState', 32],
        ['autoIgnitionState', 64],
        ['pelletShutdownState', 128]
    ]);
    var IOTNotificationFlags = makeEnum([
        ['none', 0],
        ['grillTemperatureReached', 1],
        ['probe1TemperatureReached', 2],
        ['probe2TemperatureReached', 4],
        ['probe3TemperatureReached', 8],
        ['probe4TemperatureReached', 16],
        ['highTemperatureAlert', 32],
        ['lowTemperatureAlert', 64],
        ['readyAlert', 128]
    ]);
    var IOTSmartCookModeFlags = makeEnum([
        ['none', 0],
        ['probe1Smart', 1],
        ['probe2Smart', 2],
        ['probe3Smart', 4],
        ['probe4Smart', 8]
    ]);
    var GriddleSetTemp = makeEnum([
        ['unknown', 0],
        ['low', 1],
        ['medium', 2],
        ['high', 3]
    ]);

    var STATUS_FIELDS = [
        'mode',
        'errorFlags',
        'statusFlags',
        'notificationFlags',
        'smartCookModeFlags',
        'grillTemp',
        'timestamp',
        'temperatureUnit',
        'probes',
        'smokerTemp',
        'recipe',
        'fanSpeed',
        'smokeLevel',
        'griddleSetTemp',
        'pelletLevel',
        'timers',
        'temperatureAlerts'
    ];

    function IOTDeviceStatus(init) {
        this.reset();
        this.timers = undefined;
        this.temperatureAlerts = undefined;
        if (init != null && typeof init === 'object') {
            for (var i = 0; i < STATUS_FIELDS.length; i++) {
                var k = STATUS_FIELDS[i];
                if (Object.prototype.hasOwnProperty.call(init, k)) {
                    var val = init[k];
                    if ((k === 'timers' || k === 'temperatureAlerts') && val == null) {
                        this[k] = undefined;
                    } else if (val !== undefined) {
                        this[k] = val;
                    }
                }
            }
        }
    }
    Object.defineProperty(IOTDeviceStatus.prototype, 'Errors', {
        get: function() { return IOTErrorFlags; }
    });
    Object.defineProperty(IOTDeviceStatus.prototype, 'Modes', {
        get: function() { return IOTDeviceMode; }
    });
    Object.defineProperty(IOTDeviceStatus.prototype, 'States', {
        get: function() { return IOTStatusFlags; }
    });
    Object.defineProperty(IOTDeviceStatus.prototype, 'Notifications', {
        get: function() { return IOTNotificationFlags; }
    });
    Object.defineProperty(IOTDeviceStatus.prototype, 'GriddleSetTemps', {
        get: function() { return GriddleSetTemp; }
    });
    IOTDeviceStatus.prototype.reset = function() {
        this.mode = IOTDeviceMode.OFF;
        this.errorFlags = IOTErrorFlags.none;
        this.statusFlags = IOTStatusFlags.none;
        this.notificationFlags = IOTNotificationFlags.none;
        this.smartCookModeFlags = IOTSmartCookModeFlags.none;
        this.grillTemp = { temperature: 0 };
        this.timestamp = Date.now();
        this.temperatureUnit = 'F';
        this.probes = undefined;
        this.smokerTemp = undefined;
        this.recipe = undefined;
        this.fanSpeed = undefined;
        this.smokeLevel = undefined;
        this.griddleSetTemp = undefined;
        this.pelletLevel = undefined;
    };
    IOTDeviceStatus.prototype.getProbe = function(probeIndex) {
        if (this.probes == null) {
            return undefined;
        }
        for (var i = 0; i < this.probes.length; i++) {
            if (this.probes[i].probeIndex === probeIndex) {
                return this.probes[i];
            }
        }
        return undefined;
    };
    IOTDeviceStatus.prototype.setProbe = function(probe) {
        if (!this.probes) {
            this.probes = [];
        }
        for (var i = 0; i < this.probes.length; i++) {
            if (this.probes[i].probeIndex === probe.probeIndex) {
                this.probes[i] = probe;
                return;
            }
        }
        this.probes.push(probe);
    };
    IOTDeviceStatus.prototype.setWiredProbe = function(probeIndex, temperature, setPoint) {
        if (temperature != null) {
            this.setProbe({
                probeType: 'wired',
                probeIndex: probeIndex,
                temperature: temperature,
                setPoint: setPoint
            });
        } else {
            this.removeProbe(probeIndex);
        }
    };
    IOTDeviceStatus.prototype.removeProbe = function(probeIndex) {
        if (!this.probes) {
            return;
        }
        var kept = [];
        for (var i = 0; i < this.probes.length; i++) {
            if (this.probes[i].probeIndex !== probeIndex) {
                kept.push(this.probes[i]);
            }
        }
        this.probes = kept;
    };
    IOTDeviceStatus.prototype.getTimer = function(timerId) {
        if (this.timers == null) {
            return undefined;
        }
        for (var i = 0; i < this.timers.length; i++) {
            if (this.timers[i].timerId === timerId) {
                return this.timers[i];
            }
        }
        return undefined;
    };
    IOTDeviceStatus.prototype.setTimer = function(timer) {
        if (!this.timers) {
            this.timers = [];
        }
        for (var i = 0; i < this.timers.length; i++) {
            if (this.timers[i].timerId === timer.timerId) {
                this.timers[i] = timer;
                return;
            }
        }
        this.timers.push(timer);
    };
    IOTDeviceStatus.prototype.hasError = function(flag) {
        return (this.errorFlags & flag) !== 0;
    };
    IOTDeviceStatus.prototype.setError = function(flag, enabled) {
        this.errorFlags = enabled ? (this.errorFlags | flag) : (this.errorFlags & ~flag);
    };
    IOTDeviceStatus.prototype.hasState = function(flag) {
        return (this.statusFlags & flag) !== 0;
    };
    IOTDeviceStatus.prototype.setState = function(flag, enabled) {
        this.statusFlags = enabled ? (this.statusFlags | flag) : (this.statusFlags & ~flag);
    };
    IOTDeviceStatus.prototype.hasNotification = function(flag) {
        return (this.notificationFlags & flag) !== 0;
    };
    IOTDeviceStatus.prototype.setNotification = function(flag, enabled) {
        this.notificationFlags = enabled
            ? (this.notificationFlags | flag)
            : (this.notificationFlags & ~flag);
    };
    IOTDeviceStatus.prototype.hasSmartCookModeFlag = function(flag) {
        return (this.smartCookModeFlags & flag) !== 0;
    };
    IOTDeviceStatus.prototype.setSmartCookModeFlag = function(flag, enabled) {
        this.smartCookModeFlags = enabled
            ? (this.smartCookModeFlags | flag)
            : (this.smartCookModeFlags & ~flag);
    };
    // Intentionally a no-op when clearing an alert on unset `temperatureAlerts`
    // (avoids creating `{ [key]: null }`).
    IOTDeviceStatus.prototype.setTempAlert = function(key, val) {
        if (val == null) {
            if (this.temperatureAlerts != null) {
                delete this.temperatureAlerts[key];
            }
            return;
        }
        if (this.temperatureAlerts == null) {
            this.temperatureAlerts = {};
        }
        this.temperatureAlerts[key] = val;
    };
    IOTDeviceStatus.prototype.getTempAlert = function(key) {
        if (
            this.temperatureAlerts != null &&
            Object.prototype.hasOwnProperty.call(this.temperatureAlerts, key) &&
            this.temperatureAlerts[key] != null
        ) {
            return this.temperatureAlerts[key];
        }
        return null;
    };
    IOTDeviceStatus.prototype.isDeviceOn = function() {
        return this.mode !== IOTDeviceMode.OFF && this.mode !== IOTDeviceMode.STANDBY;
    };
    IOTDeviceStatus.prototype.toJSON = function() {
        var out = {};
        for (var k in this) {
            if (Object.prototype.hasOwnProperty.call(this, k) && this[k] !== undefined) {
                out[k] = this[k];
            }
        }
        return out;
    };
"""

_CONTEXT_COMMAND_JS_TMPL = (
    """\
(function(args, initialStatus, siblingCommands) {
"""
    + _IOT_DEVICE_STATUS_JS
    + """\
    var formatHex = function(n) {
        var t = '0' + parseInt(n).toString(16);
        return t.substring(t.length - 2);
    };
    var formatDecimal = function(n) {
        var t = '000' + parseInt(n).toString(10);
        return t.substring(t.length - 3);
    };
    var depth = 0;
    var ctx = {
        status: new IOTDeviceStatus(initialStatus),
        getCommandText: function(slug) {
            if (depth >= 8) {
                throw new Error('Command recursion limit exceeded');
            }
            var spec =
                siblingCommands &&
                Object.prototype.hasOwnProperty.call(siblingCommands, slug)
                    ? siblingCommands[slug]
                    : null;
            if (!spec) {
                throw new Error('Unknown command: ' + slug);
            }
            if (spec.hex) {
                return spec.hex;
            }
            if (!spec.js) {
                throw new Error('Command has no implementation: ' + slug);
            }
            var subArgs = Array.prototype.slice.call(arguments, 1);
            var runner = new Function(
                'formatHex',
                'formatDecimal',
                'return function() {\\n' + spec.js + '\\n};'
            )(formatHex, formatDecimal);
            depth += 1;
            try {
                return runner.apply(ctx, subArgs);
            } finally {
                depth -= 1;
            }
        }
    };
    function command() {
        %s
    }
    return command.apply(ctx, args);
})(dukpy['args'], dukpy['status'], dukpy['commands']);
"""
)

_CONTROLLER_JS_TMPL = """\
function parse(message) {
    var convertTemperature = function(parts, startIndex) {
        var temp = (
            parts[startIndex] * 100 +
            parts[startIndex + 1] * 10 +
            parts[startIndex + 2]
        );
        return temp === 960 ? null : temp;
    };
    var parseHexMessage = function(data) {
        var parsed = [];
        for (var i = 0; i < data.length; i+=2) {
            parsed.push(parseInt(data.substring(i, i+2), 16));
        }
        return parsed;
    };
    %s
}
parse(dukpy['message']);
"""

_FN_RE = re.compile(r"(.+ ?= ?)(\(.[^\)]+\))( ?=>)?(.+)")

# On the boards that change the unit, the `ftoc` function returns the value
# with no change if `typeof temp === "undefined" || temp === 960`. The value
# 960 means that a probe is disconnected. But `convertTemperature` (in the
# template) already changed 960 to `null`, and the check does not include
# `null`. Thus, `ftoc(null)` runs `Math.floor((null - 32) / 1.8)`, and
# JavaScript uses 0 for `null`. A disconnected probe then shows -18 (degrees
# C), not None. All the `=== 960` checks in the vendor code are this check
# (no other code compares to 960). Thus, if the check also includes `null`,
# the result is None, as the vendor intended. This does not change
# `grills.json`, which is generated (see REVIEW.md).
_FTOC_SENTINEL_RE = re.compile(r"(\w+)\s*===\s*960\b")


def _scrub_js(s: str | None) -> str | None:
    if s is None:
        return s
    s = _FN_RE.sub(r"\1 function \2\4", s)
    s = _FTOC_SENTINEL_RE.sub(r"\1 === 960 || \1 === null", s)
    s = s.replace("let ", "var ")
    s = s.replace("const ", "var ")
    return s


def _non_empty_str(value: Any) -> str | None:
    """Returns `value` if it is a non-whitespace string, else `None`."""
    if isinstance(value, str) and value.strip():
        return value
    return None


_DEVICE_STATUS_JS_TMPL = (
    """\
(function(message, initialStatus) {
"""
    + _IOT_DEVICE_STATUS_JS
    + """\
    var fahrenheitToCelsius = function(v) {
        return v === 960 ? 960 : Math.floor((v - 32) / 1.8);
    };
    var celsiusToFahrenheit = function(v) {
        return v === 960 ? 960 : Math.floor((32 + Math.ceil(v * 1.8) + 4) / 5) * 5;
    };

    var convertTemperature = function(parts, startIndex) {
        return (
            parts[startIndex] * 100 +
            parts[startIndex + 1] * 10 +
            parts[startIndex + 2]
        );
    };
    var parseHexMessage = function(_data) {
        var parsed = [];
        for (var i = 0; i < _data.length; i += 2) {
            parsed.push(parseInt(_data.substring(i, i + 2), 16));
        }
        return parsed;
    };

    function GrillMessageParser(msg) {
        this.message = msg;
        this._parsed = null;
        this._currentIndex = 0;
    }
    GrillMessageParser.prototype.startsWith = function(prefix) {
        return this.message.indexOf(prefix) === 0;
    };
    GrillMessageParser.prototype.setPosition = function(pos) {
        this._currentIndex = pos;
    };
    GrillMessageParser.prototype.parseHex = function() {
        this._parsed = [];
        for (var i = 0; i < this.message.length; i += 2) {
            this._parsed.push(parseInt(this.message.substring(i, i + 2), 16));
        }
        return this._parsed.length;
    };
    GrillMessageParser.prototype.getTemperature = function() {
        if (this._parsed == null || this._currentIndex + 2 >= this._parsed.length) {
            return null;
        }
        var val = (
            this._parsed[this._currentIndex] * 100 +
            this._parsed[this._currentIndex + 1] * 10 +
            this._parsed[this._currentIndex + 2]
        );
        this._currentIndex += 3;
        return val;
    };
    GrillMessageParser.prototype.get14BitValue = function() {
        if (this._parsed == null || this._currentIndex + 1 >= this._parsed.length) {
            return null;
        }
        var val = (
            (this._parsed[this._currentIndex] << 7) |
            (this._parsed[this._currentIndex + 1] & 127)
        );
        this._currentIndex += 2;
        return val !== 0 ? val - 8192 : null;
    };
    GrillMessageParser.prototype.getByte = function() {
        if (this._parsed == null || this._currentIndex >= this._parsed.length) {
            return null;
        }
        var val = this._parsed[this._currentIndex];
        this._currentIndex += 1;
        return val;
    };
    GrillMessageParser.prototype.convertFtoC = function(val, predicate) {
        if (val == null) {
            return null;
        }
        if (predicate && !predicate(val)) {
            return val;
        }
        return fahrenheitToCelsius(val);
    };
    GrillMessageParser.prototype.convertCtoF = function(val, predicate) {
        if (val == null) {
            return null;
        }
        if (predicate && !predicate(val)) {
            return val;
        }
        return celsiusToFahrenheit(val);
    };

    var parser = new GrillMessageParser(message);
    var status = new IOTDeviceStatus(initialStatus);
    var updated = (function(parser, status) {
        %s
    })(parser, status);
    return updated ? status.toJSON() : null;
})(dukpy['message'], dukpy['current_status']);
"""
)


class IOTDeviceMode(IntEnum):
    """Operating mode reported in next-generation `IOTDeviceStatus` payloads."""

    OFF = 0
    STANDBY = 1
    GRILL_MODE_PELLET = 2
    GRILL_MODE_CHARCOAL = 3
    GRILL_MODE_FAN = 4
    AUTO_IGNITION = 5
    MANUAL_IGNITION = 6
    GRIDDLE_MODE = 7


class IOTErrorFlags(IntFlag):
    """Error bitmask flags in next-generation `IOTDeviceStatus` payloads."""

    NONE = 0
    FAN_ERR = 1
    HOT_ERR = 2
    MOTOR_ERR = 4
    NO_PELLETS = 8
    ER_H = 16
    ER_L = 32
    RTD_ERR = 64
    PELLET_PROBE_ERR = 128


class IOTStatusFlags(IntFlag):
    """Component state bitmask flags in next-generation `IOTDeviceStatus` payloads."""

    NONE = 0
    FAN_STATE = 1
    HOT_STATE = 2
    MOTOR_STATE = 4
    LIGHT_STATE = 8
    PRIME_STATE = 16
    SMOKE_STATE = 32
    AUTO_IGNITION_STATE = 64
    PELLET_SHUTDOWN_STATE = 128


class IOTSmartCookModeFlags(IntFlag):
    """Smart cook mode bitmask flags in next-generation `IOTDeviceStatus` payloads."""

    NONE = 0
    PROBE_1_SMART = 1
    PROBE_2_SMART = 2
    PROBE_3_SMART = 4
    PROBE_4_SMART = 8


class IOTTemperature(TypedDict, total=False):
    """Temperature reading and optional setpoint in `IOTDeviceStatus`."""

    temperature: int | float
    """Current temperature in the grill's active unit."""

    setPoint: int | float | None
    """Target setpoint temperature, if active."""


class IOTProbeStatus(TypedDict, total=False):
    """Status of one meat probe in `IOTDeviceStatus`."""

    probeType: str
    """Probe connection type (for example `"wired"`)."""

    probeIndex: int
    """One-based probe index."""

    temperature: int | float
    """Current probe temperature in the grill's active unit."""

    setPoint: int | float | None
    """Target temperature for the probe, if active."""


class IOTRecipeStatus(TypedDict, total=False):
    """Active recipe progress in `IOTDeviceStatus`."""

    recipeStep: int
    """Current recipe step number."""

    recipeTime: int
    """Remaining time for the current recipe step, in seconds."""


class IOTTimerStatus(TypedDict, total=False):
    """Active timer entry in `IOTDeviceStatus`."""

    timerId: int
    """Timer identifier."""

    time: int
    """Configured timer duration."""

    remaining: int
    """Remaining timer duration."""

    endTime: int
    """Timer end timestamp, if set."""


class IOTDeviceStatus(TypedDict, total=False):
    """Parsed next-generation `IOTDeviceStatus` payload."""

    mode: int
    """Operating mode (`IOTDeviceMode`)."""

    errorFlags: int
    """Error bitmask (`IOTErrorFlags`)."""

    statusFlags: int
    """Component state bitmask (`IOTStatusFlags`)."""

    notificationFlags: int
    """Notification bitmask (`NotificationFlag`)."""

    smartCookModeFlags: int
    """Per-probe smart cook mode bitmask (`IOTSmartCookModeFlags`)."""

    grillTemp: IOTTemperature
    """Current grill chamber temperature and optional setpoint."""

    timestamp: int
    """Timestamp in milliseconds since the Unix epoch."""

    temperatureUnit: Literal["F", "C"]
    """Temperature unit reported by the board (`"F"` or `"C"`)."""

    probes: list[IOTProbeStatus]
    """Connected meat probes."""

    smokerTemp: IOTTemperature
    """Current smoker chamber temperature and optional setpoint."""

    recipe: IOTRecipeStatus
    """Active recipe step and remaining time."""

    fanSpeed: int | float
    """Current fan speed percentage."""

    smokeLevel: int | float
    """Current smoke level."""

    griddleSetTemp: int
    """Target griddle heat level (`GriddleSetTemp`)."""

    pelletLevel: int | float
    """Current pellet hopper level."""

    timers: list[IOTTimerStatus]
    """Active timers."""

    temperatureAlerts: dict[str, int | float]
    """Active temperature alert thresholds (`high-temperature`, `low-temperature`)."""


class StateDict(TypedDict, total=False):
    """State of the grill."""

    p1Target: int | None
    """Target temperature for meat probe 1."""

    p2Target: int | None
    """Target temperature for meat probe 2."""

    p1Temp: int | None
    """Current temperature of meat probe 1 (if present)."""

    p2Temp: int | None
    """Current temperature of meat probe 2 (if present)."""

    p3Temp: int
    """Current temperature of meat probe 3 (if present)."""

    p4Temp: int
    """Current temperature of meat probe 4 (if present)."""

    smokerActTemp: int
    """Current temperature of the smoker."""

    grillSetTemp: int
    """Target temperature for the grill."""

    grillTemp: int
    """Current temperature of the grill."""

    moduleIsOn: bool
    """Whether the control module is powered on."""

    err1: bool
    """Whether there is an error with meat probe 1."""

    err2: bool
    """Whether there is an error with meat probe 2."""

    err3: bool
    """Whether there is an error with meat probe 3."""

    highTempErr: bool
    """Whether the temperature is too high."""

    fanErr: bool
    """Whether there was an error with the fan."""

    hotErr: bool
    """Whether there was an error with the igniter."""

    motorErr: bool
    """Whether there was an error with the auger."""

    noPellets: bool
    """Whether the pellet hopper is empty."""

    erL: bool
    """Whether there was an error in the start-up cycle."""

    fanState: bool
    """Whether the fan is currently on."""

    hotState: bool
    """Whether the igniter is currently on."""

    motorState: bool
    """Whether the auger is currently on."""

    lightState: bool
    """Whether the light is currently on."""

    primeState: bool
    """Whether the prime mode is on."""

    isFahrenheit: bool
    """Whether the temperature readings are in Fahrenheit."""

    recipeStep: int
    """The current recipe step number."""

    recipeTime: int
    """The time remaining for this recipe step (in seconds)."""


def _drop_fields(state: StateDict | None, fields: Container[str]) -> StateDict | None:
    """Removes the fields that a control board reads from the wrong bytes."""
    if state is None:
        return None
    return cast(StateDict, {k: v for k, v in state.items() if k not in fields})


def _convert_missed_fields(
    state: StateDict | None, fields: Collection[str]
) -> StateDict | None:
    """Changes the fields that the vendor code left in Fahrenheit to the unit of the message.

    This occurs only when the reply uses Celsius (`isFahrenheit` is false),
    as in the board's own `if (!status.isFahrenheit)` conversion code. The
    fields in `fields` are the fields that the board code does not change.
    The calculation is the same as in `ftoc`: `floor((f - 32) / 1.8)`. The
    value 960 is already `None` here, so the code changes only real values.

    This function changes `state` directly, and returns the same object.
    `_drop_fields` does not do this. It is safe where the code calls it,
    because `_drop_fields` runs first and gives a dict that no other code
    uses. But it is not safe to call it directly on a parse result.
    """
    if state is None or state.get("isFahrenheit") is not False:
        return state
    for key in fields:
        value = state.get(key)  # type: ignore[call-overload]
        if isinstance(value, int) and not isinstance(value, bool):
            state[key] = math.floor((value - 32) / 1.8)  # type: ignore[literal-required]
    return state


def _to_int_temp(value: Any) -> int | None:
    """Converts an `int` or finite `float` temperature to an `int` via `floor`."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return math.floor(value)
    return None


def iot_status_to_state_dict(
    iot_status: Mapping[str, Any],
    *,
    allowed_fields: Container[str] | None = None,
) -> StateDict:
    """Projects a next-generation `IOTDeviceStatus` dict into a `StateDict`.

    When `allowed_fields` is provided, keys not in `allowed_fields` are omitted
    so boards that never set a particular bit (for example `noPellets` on
    `PBF`) do not emit always-False fields.
    """
    state = StateDict()

    mode = iot_status.get("mode")
    if isinstance(mode, int) and not isinstance(mode, bool):
        state["moduleIsOn"] = mode not in (IOTDeviceMode.OFF, IOTDeviceMode.STANDBY)

    unit = iot_status.get("temperatureUnit")
    if unit in ("F", "C"):
        state["isFahrenheit"] = unit == "F"

    grill_temp = iot_status.get("grillTemp")
    if isinstance(grill_temp, Mapping):
        if (temp := _to_int_temp(grill_temp.get("temperature"))) is not None:
            state["grillTemp"] = temp
        if (set_point := _to_int_temp(grill_temp.get("setPoint"))) is not None:
            state["grillSetTemp"] = set_point

    # PBK's vendor JS writes `status.smokeTemp` instead of `status.smokerTemp`.
    smoker_temp = iot_status.get("smokerTemp")
    if not isinstance(smoker_temp, Mapping):
        smoker_temp = iot_status.get("smokeTemp")
    if (
        isinstance(smoker_temp, Mapping)
        and (temp := _to_int_temp(smoker_temp.get("temperature"))) is not None
    ):
        state["smokerActTemp"] = temp

    if "probes" in iot_status:
        state["p1Temp"] = None
        state["p2Temp"] = None
        state["p1Target"] = None
        state["p2Target"] = None
        probes = iot_status.get("probes")
        if isinstance(probes, list):
            for probe in probes:
                if not isinstance(probe, Mapping):
                    continue
                idx = probe.get("probeIndex")
                if idx not in (1, 2, 3, 4) or isinstance(idx, bool):
                    continue
                if (temp := _to_int_temp(probe.get("temperature"))) is not None:
                    state[f"p{idx}Temp"] = temp  # type: ignore[literal-required]
                if (
                    idx in (1, 2)
                    and (set_point := _to_int_temp(probe.get("setPoint"))) is not None
                ):
                    state[f"p{idx}Target"] = set_point  # type: ignore[literal-required]

    error_flags = iot_status.get("errorFlags")
    if isinstance(error_flags, int) and not isinstance(error_flags, bool):
        state["fanErr"] = bool(error_flags & IOTErrorFlags.FAN_ERR)
        state["hotErr"] = bool(error_flags & IOTErrorFlags.HOT_ERR)
        state["motorErr"] = bool(error_flags & IOTErrorFlags.MOTOR_ERR)
        state["noPellets"] = bool(error_flags & IOTErrorFlags.NO_PELLETS)
        state["highTempErr"] = bool(error_flags & IOTErrorFlags.ER_H)
        state["erL"] = bool(error_flags & IOTErrorFlags.ER_L)

    status_flags = iot_status.get("statusFlags")
    if isinstance(status_flags, int) and not isinstance(status_flags, bool):
        state["fanState"] = bool(status_flags & IOTStatusFlags.FAN_STATE)
        state["hotState"] = bool(status_flags & IOTStatusFlags.HOT_STATE)
        state["motorState"] = bool(status_flags & IOTStatusFlags.MOTOR_STATE)
        state["lightState"] = bool(status_flags & IOTStatusFlags.LIGHT_STATE)
        state["primeState"] = bool(status_flags & IOTStatusFlags.PRIME_STATE)

    recipe = iot_status.get("recipe")
    if isinstance(recipe, Mapping):
        step = recipe.get("recipeStep")
        if isinstance(step, int) and not isinstance(step, bool):
            state["recipeStep"] = step
        remaining = recipe.get("recipeTime")
        if isinstance(remaining, int) and not isinstance(remaining, bool):
            state["recipeTime"] = remaining

    if allowed_fields is not None:
        return cast(StateDict, {k: v for k, v in state.items() if k in allowed_fields})
    return state


@dataclass
class Command:
    """A control board command."""

    slug: str
    """Serialized name of the command."""

    _hex: str | None
    """Hexadecimal command."""

    _js_func: str | None
    """JavaScript function body that creates the hexadecimal command."""

    @classmethod
    def from_dict(cls, cmd_dict) -> "Command":
        """Creates a Command from a JSON dict.

        :param cmd_dict: A `control_board_commands` entry from `grills.json`.
            It has a `slug` key, and a `hexadecimal` key or a `function` key.
            The code makes a command from one of the two keys, never from
            both. Thus, the key that is not used can be missing.
        """
        js_func = _scrub_js(cmd_dict.get("function"))
        return cls(
            slug=cmd_dict["slug"],
            _hex=cmd_dict.get("hexadecimal"),
            _js_func=js_func,
        )

    def __call__(
        self,
        *args: Any,
        status: dict[str, Any] | IOTDeviceStatus | None = None,
        commands: Mapping[str, "Command"] | None = None,
    ) -> str:
        """Returns a hexadecimal command string.

        :param status: Optional `IOTDeviceStatus` dict bound to `this.status`.
        :param commands: Optional sibling command map for `this.getCommandText`.
            Defaults to the commands of the owning `ControlBoard`.
        :raise NotImplementedError: If this command has no fixed hexadecimal
            value and no JavaScript function to make one.
        """
        if self._hex:
            return self._hex

        if self._js_func is None:
            raise NotImplementedError

        if "this" not in self._js_func:
            return _run_js(_COMMAND_JS_TMPL % self._js_func, args=args)

        sibling_map: Mapping[str, Command] | None = (
            commands if commands is not None else getattr(self, "_siblings", None)
        )
        serialized_siblings = (
            {
                slug: {"hex": cmd._hex, "js": cmd._js_func}
                for slug, cmd in sibling_map.items()
            }
            if sibling_map
            else {}
        )
        return _run_js(
            _CONTEXT_COMMAND_JS_TMPL % self._js_func,
            args=args,
            status=status,
            commands=serialized_siblings,
        )


def _live_code(js: str | None) -> str:
    """Returns the JavaScript code without the parts that are commented out."""
    if not js:
        return ""
    return re.sub(r"//.*", "", re.sub(r"/\*.*?\*/", "", js, flags=re.DOTALL))


def _min_frame_bytes(js: str | None) -> int | None:
    """Returns the minimum number of bytes that the vendor code checks for.

    Returns None if the code has no check.

    Each vendor function starts with `if (parts < N) return null`. This check
    must refuse a message that is too short. But `parts` is an Array, and
    JavaScript changes `Array < N` to `NaN < N`, which is always false. Thus,
    the check never works. Then, for a short message, the code reads past the
    end (each `parts[i]` is `undefined`). It returns a state with all fields
    set to false values, not nothing. `parts` is the hex text split into byte
    pairs, so the intended minimum is `N` bytes. This function gets `N`, and
    `parse_*` does the check. We cannot fix the vendor code, because
    `grills.json` is generated, and you must not edit it manually (see
    REVIEW.md)."""
    m = re.search(r"\bparts(?:\.length)?\s*<\s*(\d+)", _live_code(js))
    return int(m.group(1)) if m else None


def _is_truncated(message: str, js: str | None) -> bool:
    """Returns True if `message` is shorter than the vendor code needs.

    This does the `parts < N` check that does not work in the vendor code.
    The vendor code splits the hex text into byte pairs. Thus, if a message
    has fewer than `N` bytes, the code reads past the end. This function
    accepts a message with `N` bytes or more.
    """
    min_bytes = _min_frame_bytes(js)
    if min_bytes is None:
        return False
    # `parseHexMessage` reads two characters at a time, so the number of bytes
    # is `ceil(len/2)`.
    return (len(message) + 1) // 2 < min_bytes


@dataclass(frozen=True)
class ControlBoard:
    """Specifications for a control board that connects through UART."""

    name: str
    """Name of the control board."""

    commands: dict[str, Command] = field(hash=False)
    """Controller commands, with their slug as the key.

    This field is not in the hash, because a dict cannot be hashed. Thus,
    `frozen=True` makes the class hashable, as it must. Equality still
    compares all fields. If two boards are equal, the fields in the hash are
    also equal. Thus, if `a == b`, then `hash(a) == hash(b)`, as Python
    requires."""

    _status_js_func: str | None
    """JavaScript function body that parses a status reply."""

    _temperatures_js_func: str | None
    """JavaScript function body that parses a temperatures reply."""

    platform_id: int | None = None
    """Numeric platform identifier assigned by the vendor, if present."""

    _device_status_js_func: str | None = None
    """JavaScript function body for next-gen `IOTDeviceStatus` parsing, if present."""

    device_status_bytecode: str | None = None
    """Base64-encoded DSVM bytecode (`device_status_bytecode`), if present."""

    @classmethod
    def from_dict(cls, ctrl_dict) -> "ControlBoard":
        """Creates a ControlBoard from a JSON dict.

        :param ctrl_dict: A `control_board` entry from `grills.json`, with
            `name`, `control_board_commands`, `status_function`,
            `temperature_function`, and optional `platform_id`,
            `device_status_function`, and `device_status_bytecode` keys.
        """
        commands = {
            _COMMAND_SLUG_OVERRIDES.get(c["slug"], c["slug"]): Command.from_dict(c)
            for c in ctrl_dict["control_board_commands"]
        }
        for cmd in commands.values():
            # Attached outside dataclass fields so `dataclasses.asdict()` does
            # not recurse through `ControlBoard.commands`.
            object.__setattr__(cmd, "_siblings", commands)
        return cls(
            name=ctrl_dict["name"],
            commands=commands,
            _status_js_func=_scrub_js(ctrl_dict["status_function"]),
            _temperatures_js_func=_scrub_js(ctrl_dict["temperature_function"]),
            platform_id=_optional_int(ctrl_dict.get("platform_id")),
            _device_status_js_func=_non_empty_str(
                ctrl_dict.get("device_status_function")
            ),
            device_status_bytecode=_non_empty_str(
                ctrl_dict.get("device_status_bytecode")
            ),
        )

    def _evaljs(self, js_func: str, message: str) -> StateDict | None:
        js = _CONTROLLER_JS_TMPL % js_func
        return _run_js(js, message=message)

    def _bytecode_converts_to_celsius(self) -> bool:
        if not self.device_status_bytecode:
            return False
        try:
            imports, strings = inspect_bytecode_symbols(self.device_status_bytecode)
        except DSVMError:
            return False
        return "status.setTemperatureUnit" in imports and "C" in strings

    @property
    def converts_temperatures_to_celsius(self) -> bool:
        """Returns True if the temperatures code changes Fahrenheit values itself.

        Most boards change the unit internally, and send values in the unit of
        the grill. Some boards always send Fahrenheit, and their JavaScript
        changes the unit with an `ftoc()` function (or `convertFtoC()` / DSVM
        bytecode on next-generation boards). Callers must know which type of
        board it is, to know the unit of a value or the unit to send.

        The code reads the JavaScript or bytecode. It does not use a list of
        board names. An update of the model data can add a board that changes
        the unit, and only code that is not commented out has an effect. For
        example, PBL2 has all of the PBL3 conversion code, but it is commented
        out. That is the only difference between the two boards.
        """
        if self.device_status_bytecode:
            return self._bytecode_converts_to_celsius()
        return "ftoc" in _live_code(
            self._temperatures_js_func
        ) or "convertFtoC" in _live_code(self._device_status_js_func)

    @property
    def converts_status_to_celsius(self) -> bool:
        """Returns True if the status code changes Fahrenheit values itself.

        The two functions of one board are not always the same. For example,
        PBL3 changes the unit in its temperatures reply, but not in its status
        reply.
        """
        if self.device_status_bytecode:
            return self._bytecode_converts_to_celsius()
        return "ftoc" in _live_code(
            self._status_js_func
        ) or "convertFtoC" in _live_code(self._device_status_js_func)

    def _emits_from_bytecode(self, field: str) -> bool:
        """Returns True if `device_status_bytecode` emits `field`."""
        if not self.device_status_bytecode:
            return False
        try:
            return field in inspect_bytecode_emitted_fields(self.device_status_bytecode)
        except DSVMError:
            return False

    def _emits_from_device_status(self, field: str) -> bool:
        """Returns True if `_device_status_js_func` can produce `field`."""
        live = _live_code(self._device_status_js_func)
        if not live:
            return False
        if field in ("fanState", "hotState", "motorState", "lightState", "primeState"):
            return bool(re.search(rf"\bsetState\(\s*status\.States\.{field}\b", live))
        if field in ("fanErr", "hotErr", "noPellets", "erL"):
            return bool(re.search(rf"\bsetError\(\s*status\.Errors\.{field}\b", live))
        if field == "highTempErr":
            return bool(re.search(r"\bsetError\(\s*status\.Errors\.erH\b", live))
        if field == "motorErr":
            return bool(
                re.search(r"\bsetError\(\s*status\.Errors\.(?:motorErr|motErr)\b", live)
            )
        if field == "moduleIsOn":
            return bool(re.search(r"\bstatus\.mode\s*=(?!=)", live))
        if field == "isFahrenheit":
            return bool(re.search(r"\bstatus\.temperatureUnit\s*=(?!=)", live))
        if field == "grillTemp":
            return bool(
                re.search(
                    r"\bstatus\.grillTemp(?:\.temperature\s*=(?!=)|\s*=(?!=)\s*\{)",
                    live,
                )
            )
        if field == "grillSetTemp":
            return bool(
                re.search(r"\bgrillTemp\.setPoint\s*=(?!=)|\bsetPoint\s*:", live)
            )
        if field == "smokerActTemp":
            return bool(re.search(r"\bstatus\.smoke(?:r)?Temp\s*=(?!=)", live))
        if m := re.fullmatch(r"p([1-4])Temp", field):
            idx = m.group(1)
            return bool(
                re.search(rf"\bsetWiredProbe\(\s*{idx}\b", live)
                and re.search(rf"\bp{idx}Temp\s*=(?!=)(?!\s*parser\.convert)", live)
            )
        if m := re.fullmatch(r"p([1-2])Target", field):
            idx = m.group(1)
            return bool(
                re.search(rf"\bsetWiredProbe\(\s*{idx}\b", live)
                and re.search(rf"\bp{idx}Target\s*=(?!=)(?!\s*parser\.convert)", live)
            )
        return False

    def emits(self, field: str) -> bool:
        """Returns True if the code of this board can send `field`.

        Different boards send different state fields. PBM and PBM2 do not send
        `erL`. Most boards do not send `primeState`. Some probe fields exist
        only on some board generations. A caller that makes one entity for each
        field must know which fields this board can send. If not, the entity
        always shows "unknown".

        Returns True if code that is not commented out in one of the parsing
        functions sets the key in the object that it returns, and the code does
        not remove the field after parsing (`DROPPED_*_FIELDS`). The code reads
        the JavaScript. It does not use a list of board names (as in
        `converts_temperatures_to_celsius`). An update of the model data can
        add or remove a field, and only code that is not commented out has an
        effect. The type of assignment is also important. LFS comments out
        `p1Target` in its status object, but keeps the line
        `status.p1Target = ftoc(status.p1Target)`. That line changes an
        undefined value, and sends nothing.

        "Can send" does not mean "always sends". Some fields occur only in some
        conditions. For example, `grillSetTemp` occurs only while the grill has
        a setpoint.
        """
        key = re.compile(rf"\b{re.escape(field)}\s*:")
        if field not in DROPPED_STATUS_FIELDS.get(
            self.name, frozenset()
        ) and key.search(_live_code(self._status_js_func)):
            return True
        if field not in DROPPED_TEMPERATURE_FIELDS.get(
            self.name, frozenset()
        ) and key.search(_live_code(self._temperatures_js_func)):
            return True
        if self.device_status_bytecode:
            return self._emits_from_bytecode(field)
        return self._emits_from_device_status(field)

    def _emits_device_status_from_js(
        self,
        item: str | IOTStatusFlags | IOTErrorFlags | IOTSmartCookModeFlags,
    ) -> bool:
        live = _live_code(self._device_status_js_func)
        if not live:
            return False
        if isinstance(item, IOTStatusFlags):
            if not item:
                return False
            js_names = {
                IOTStatusFlags.FAN_STATE: "fanState",
                IOTStatusFlags.HOT_STATE: "hotState",
                IOTStatusFlags.MOTOR_STATE: "motorState",
                IOTStatusFlags.LIGHT_STATE: "lightState",
                IOTStatusFlags.PRIME_STATE: "primeState",
                IOTStatusFlags.SMOKE_STATE: "smokeState",
                IOTStatusFlags.AUTO_IGNITION_STATE: "autoIgnitionState",
                IOTStatusFlags.PELLET_SHUTDOWN_STATE: "pelletShutdownState",
            }
            for flag, js_name in js_names.items():
                if (item & flag) and not re.search(
                    rf"\bsetState\(\s*status\.States\.{js_name}\b", live
                ):
                    return False
            return (int(item) & ~sum(int(f) for f in js_names)) == 0
        if isinstance(item, IOTErrorFlags):
            if not item:
                return False
            js_patterns = {
                IOTErrorFlags.FAN_ERR: r"fanErr",
                IOTErrorFlags.HOT_ERR: r"hotErr",
                IOTErrorFlags.MOTOR_ERR: r"(?:motorErr|motErr)",
                IOTErrorFlags.NO_PELLETS: r"noPellets",
                IOTErrorFlags.ER_H: r"erH",
                IOTErrorFlags.ER_L: r"erL",
                IOTErrorFlags.RTD_ERR: r"rtdErr",
                IOTErrorFlags.PELLET_PROBE_ERR: r"pelletProbeErr",
            }
            for err_flag, err_pattern in js_patterns.items():
                if (item & err_flag) and not re.search(
                    rf"\bsetError\(\s*status\.Errors\.{err_pattern}\b", live
                ):
                    return False
            return (int(item) & ~sum(int(f) for f in js_patterns)) == 0
        if isinstance(item, IOTSmartCookModeFlags):
            if not item:
                return False
            js_names_smart = {
                IOTSmartCookModeFlags.PROBE_1_SMART: "probe1Smart",
                IOTSmartCookModeFlags.PROBE_2_SMART: "probe2Smart",
                IOTSmartCookModeFlags.PROBE_3_SMART: "probe3Smart",
                IOTSmartCookModeFlags.PROBE_4_SMART: "probe4Smart",
            }
            for smart_flag, js_name in js_names_smart.items():
                if (item & smart_flag) and not re.search(
                    rf"\bsetSmartCookModeFlag\(\s*IOTSmartCookModeFlags\.{js_name}\b",
                    live,
                ):
                    return False
            return (int(item) & ~sum(int(f) for f in js_names_smart)) == 0
        field_patterns = {
            "mode": r"\bstatus\.mode\s*=(?!=)",
            "temperatureUnit": r"\bstatus\.temperatureUnit\s*=(?!=)",
            "grillTemp": r"\bstatus\.grillTemp(?:\.temperature\s*=(?!=)|\s*=(?!=)\s*\{)",
            "smokerTemp": r"\bstatus\.smokerTemp\s*=(?!=)",
            "probes": r"\bsetWiredProbe\(",
            "statusFlags": r"\bsetState\(",
            "errorFlags": r"\bsetError\(",
            "notificationFlags": r"\bsetNotification\(",
            "smartCookModeFlags": r"\bsetSmartCookModeFlag\(",
            "recipe": r"\bstatus\.recipe\s*=(?!=)",
            "fanSpeed": r"\bstatus\.fanSpeed\s*=(?!=)",
            "smokeLevel": r"\bstatus\.smokeLevel\s*=(?!=)",
            "griddleSetTemp": r"\bstatus\.griddleSetTemp\s*=(?!=)",
            "pelletLevel": r"\bstatus\.pelletLevel\s*=(?!=)",
            "timers": r"\bsetTimer\(",
            "temperatureAlerts": r"\bsetTempAlert\(",
            "timestamp": r"\bstatus\.timestamp\s*=(?!=)",
        }
        if field_pattern := field_patterns.get(item):
            return bool(re.search(field_pattern, live))
        return False

    def emits_device_status(
        self,
        item: str | IOTStatusFlags | IOTErrorFlags | IOTSmartCookModeFlags,
    ) -> bool:
        """Returns True if this board's `IOTDeviceStatus` parser writes `item`.

        Pass a top-level `IOTDeviceStatus` field name (for example `"mode"` or
        `"fanSpeed"`) or a non-zero flag from `IOTStatusFlags`, `IOTErrorFlags`,
        or `IOTSmartCookModeFlags`. Reports fields and flags explicitly written
        by the parser, not default-initialized fields such as `"timestamp"`.
        Always returns False for boards that use legacy status/temperature
        parsers or have no `IOTDeviceStatus` parser.
        """
        if (
            self._status_js_func is not None
            or self._temperatures_js_func is not None
            or not self.has_device_status_parser
        ):
            return False
        if self.device_status_bytecode:
            try:
                emitted = inspect_bytecode_device_status(self.device_status_bytecode)
            except DSVMError:
                return False
            if isinstance(item, IOTStatusFlags):
                return bool(item) and (emitted.status_flags & int(item)) == int(item)
            if isinstance(item, IOTErrorFlags):
                return bool(item) and (emitted.error_flags & int(item)) == int(item)
            if isinstance(item, IOTSmartCookModeFlags):
                return bool(item) and (emitted.smart_cook_flags & int(item)) == int(
                    item
                )
            return item in emitted.fields
        return self._emits_device_status_from_js(item)

    def parse_status(self, message: str) -> StateDict | None:
        """Parses a status message.

        :param message: The raw status payload from the grill.
        :raise NotImplementedError: If this control board has no function to
            parse the status.
        """
        if not self._status_js_func:
            raise NotImplementedError
        if _is_truncated(message, self._status_js_func):
            return None
        return _drop_fields(
            self._evaljs(self._status_js_func, message),
            DROPPED_STATUS_FIELDS.get(self.name, frozenset()),
        )

    @property
    def has_device_status_parser(self) -> bool:
        """Returns True if this board defines `device_status_bytecode` or `device_status_function`."""
        return bool(self.device_status_bytecode or self._device_status_js_func)

    def parse_device_status(
        self,
        message: str,
        current_status: dict[str, Any] | IOTDeviceStatus | None = None,
    ) -> IOTDeviceStatus | None:
        """Parses a message using the board's next-gen DSVM bytecode or JS function.

        Matches the Pit Boss app's precedence: executes `device_status_bytecode`
        via the DSVM interpreter when present, otherwise runs
        `device_status_function(parser, status)`. Returns the updated status
        dict when the message is accepted, or `None` when rejected.

        :param message: Raw hex status/telemetry payload from the grill.
        :param current_status: Previous `IOTDeviceStatus` dict used to seed
            the initial status (not mutated in place), or `None` to start from
            a clean status.
        :raise NotImplementedError: If this board has neither
            `device_status_bytecode` nor `device_status_function`.
        """
        if self.device_status_bytecode:
            result = execute_device_status_bytecode(
                self.device_status_bytecode, message, current_status=current_status
            )
            return cast(IOTDeviceStatus, result) if result is not None else None
        if not self._device_status_js_func:
            raise NotImplementedError
        js = _DEVICE_STATUS_JS_TMPL % self._device_status_js_func
        result = _run_js(js, message=message, current_status=current_status)
        return cast(IOTDeviceStatus, result) if result is not None else None

    def parse_temperatures(self, message: str) -> StateDict | None:
        """Parses a temperatures message.

        :param message: The raw temperatures payload from the grill.
        :raise NotImplementedError: If this control board has no function to
            parse the temperatures.
        """
        if not self._temperatures_js_func:
            raise NotImplementedError
        if _is_truncated(message, self._temperatures_js_func):
            return None
        return _convert_missed_fields(
            _drop_fields(
                self._evaljs(self._temperatures_js_func, message),
                DROPPED_TEMPERATURE_FIELDS.get(self.name, frozenset()),
            ),
            UNCONVERTED_FAHRENHEIT_FIELDS.get(self.name, frozenset()),
        )


@dataclass(frozen=True)
class Grill:
    """Specifications for a particular grill model."""

    name: str
    """Human-readable name of the grill."""

    control_board: ControlBoard
    """Information about the grill control board."""

    has_lights: bool = False
    """Whether the grill has lights."""

    has_mpc: bool = False
    """True if the vendor's model data says that this grill has MPC.

    The vendor does not say what MPC is. No parsing function or command uses
    it, and the related `mpc_type` field is null on all models. It is set on
    34 of 147 grills, and it is not related to the number of probes. Thus, the
    code gives the value from the vendor with no change.
    """

    min_temp: int | None = None
    """Minimum grill temperature supported."""

    max_temp: int | None = None
    """Maximum grill temperature supported."""

    meat_probes: int = 0
    """The number of meat probes available on the grill."""

    temp_increments: list[int] | None = field(default_factory=list, hash=False)
    """Supported temperature steps, in Fahrenheit.

    This field and the other list and dict fields below are not in the hash,
    because lists and dicts cannot be hashed. Thus, `frozen=True` makes the
    class hashable, as it must. Before, `set(get_grills())` raised
    `TypeError`. Equality still compares all fields."""

    json: dict[str, Any] = field(default_factory=dict, hash=False)
    """The raw JSON returned by the PitBoss API."""

    celsius_temp_increments: list[int] | None = field(default_factory=list, hash=False)
    """Supported temperature steps in Celsius, if the grill has its own list.

    Most grills do not have this list. For them, the code calculates the list
    from `temp_increments`.

    This field is after `json`, not next to `temp_increments`. `Grill` is not
    `kw_only`. If a field was added before, all positional arguments after it
    would move, and existing callers would give incorrect values with no
    error."""

    has_recipe_functionality: bool = False
    """Whether the grill supports recipe mode."""

    has_fc_functionality: bool = False
    """Whether the grill supports switching between Fahrenheit and Celsius."""

    smoke_mode_temps: list[int] = field(default_factory=list, hash=False)
    """Supported smoke mode temperatures in Fahrenheit, if provided."""

    smoke_mode_temps_celsius: list[int] = field(default_factory=list, hash=False)
    """Supported smoke mode temperatures in Celsius, if provided."""

    fan_mode_min_speed: int | None = None
    """Minimum fan speed percentage supported in fan mode, if provided."""

    fan_mode_max_speed: int | None = None
    """Maximum fan speed percentage supported in fan mode, if provided."""

    fan_mode_speed_step: int | None = None
    """Fan speed step increment supported in fan mode, if provided."""

    @classmethod
    def from_dict(cls, grill_dict) -> "Grill":
        """Creates a Grill from a JSON dict.

        :param grill_dict: A top-level entry from `grills.json`, with `name`,
            `control_board`, `lights`, `has_mpc`, `meat_probes`,
            `temp_increment`, `celsius_temp_increment`, `min_temp`, `max_temp`,
            and optional `has_recipe_functionality`, `has_fc_functionality`,
            `smoke_mode_temps`, `smoke_mode_temps_celsius`,
            `fan_mode_min_speed`, `fan_mode_max_speed`, and
            `fan_mode_speed_step` keys.
        """
        min_temp = None
        try:
            min_temp = int(grill_dict["min_temp"])
        except ValueError:
            # Possibly a string, for example "Smoke".
            pass

        max_temp = None
        try:
            max_temp = int(grill_dict["max_temp"])
        except ValueError:
            # Possibly a string, for example "High".
            pass

        return cls(
            name=grill_dict["name"],
            has_lights=grill_dict["lights"] > 0,
            has_mpc=bool(grill_dict["has_mpc"]),
            min_temp=min_temp,
            max_temp=max_temp,
            meat_probes=grill_dict["meat_probes"],
            temp_increments=(
                list(override)
                if (override := TEMP_INCREMENT_OVERRIDES.get(grill_dict["name"]))
                else [int(t) for t in grill_dict["temp_increment"].split("/")]
            ),
            celsius_temp_increments=_parse_temp_steps(
                grill_dict.get("celsius_temp_increment")
            ),
            json=grill_dict,
            control_board=ControlBoard.from_dict(grill_dict["control_board"]),
            has_recipe_functionality=bool(grill_dict.get("has_recipe_functionality")),
            has_fc_functionality=bool(grill_dict.get("has_fc_functionality")),
            smoke_mode_temps=_parse_temp_steps(grill_dict.get("smoke_mode_temps")),
            smoke_mode_temps_celsius=_parse_temp_steps(
                grill_dict.get("smoke_mode_temps_celsius")
            ),
            fan_mode_min_speed=_optional_int(grill_dict.get("fan_mode_min_speed")),
            fan_mode_max_speed=_optional_int(grill_dict.get("fan_mode_max_speed")),
            fan_mode_speed_step=_optional_int(grill_dict.get("fan_mode_speed_step")),
        )


_ASCII_UINT_RE = re.compile(r"\d+", re.ASCII)


def _optional_int(value: Any) -> int | None:
    """Returns `value` as an `int`, or `None` if it is missing or not an int."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _parse_temp_steps(raw: Any) -> list[int]:
    """Parses a slash-separated non-negative integer string or integer list."""
    if isinstance(raw, list):
        return [
            v for v in raw if isinstance(v, int) and not isinstance(v, bool) and v >= 0
        ]
    if isinstance(raw, str):
        return [
            int(token)
            for part in raw.split("/")
            if _ASCII_UINT_RE.fullmatch(token := part.strip())
        ]
    return []


def get_grills(control_board: str | None = None) -> Iterable[Grill]:
    """Returns the grill specifications.

    The result does not include disabled grills (`enabled: false`), grills with
    no function to parse the status (`status_function` or
    `device_status_function`), or grills with a name in `UNSUPPORTED_MODELS`.
    There is no error for them.

    Some models are sold with two control board generations. These models
    have one entry for each board. Without `control_board`, the result has
    each model one time. Thus, a list of all supported models has no
    duplicates. With `control_board`, the result has the models that use that
    board.

    :param control_board: If given, returns only grills with this control board.
    """
    seen = set()
    for grill in _get_grills().values():
        if grill.get("enabled") is False:
            continue
        board = grill["control_board"]
        if (
            not board.get("status_function")
            and not _non_empty_str(board.get("device_status_function"))
            and not _non_empty_str(board.get("device_status_bytecode"))
        ):
            continue
        if grill["name"] in UNSUPPORTED_MODELS:
            continue
        if control_board is None:
            if grill["name"] in seen:
                continue
            seen.add(grill["name"])
        elif board["name"] != control_board:
            continue
        yield Grill.from_dict(grill)


def get_grill(grill_name: str, control_board: str | None = None) -> Grill:
    """Returns one grill specification.

    This function does not remove the names in `UNSUPPORTED_MODELS`, as
    `get_grills()` does. If you request one of those names, this function
    returns it. But `parse_status` or `parse_temperatures` of its control board
    can raise `NotImplementedError` when you use it.

    Some models are sold with two control board generations, and the two
    boards do not always parse data in the same way. To select the correct
    board, give `control_board`. This is the prefix that the grill sends over
    Bluetooth. Without it, the function returns the board that the vendor
    added most recently.

    :param grill_name: The name of the grill specification.
    :param control_board: If given, returns the version of this model that
        uses this control board.
    :raise pytboss.exceptions.InvalidGrill: If `grill_name` is not a known
        grill model, or if the model is not available with `control_board`.
    """
    if control_board is not None:
        for candidate in _get_grills().values():
            if (
                candidate["name"] == grill_name
                and candidate["control_board"]["name"] == control_board
            ):
                return Grill.from_dict(candidate)
        raise InvalidGrill(
            f"Unknown grill name for control board {control_board}: {grill_name}"
        )
    if (grill := _get_grills().get(grill_name, None)) is None:
        raise InvalidGrill(f"Unknown grill name: {grill_name}")
    return Grill.from_dict(grill)
