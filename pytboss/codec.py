"""Functions to encode and decode data."""

from math import floor
from random import randint

KEY = [0x8F, 0x80, 0x19, 0xCF, 0x77, 0x6C, 0xFE, 0xB7]
"""The key that the firmware uses for the grill password."""

WIFI_KEY = [0x8F, 0x80, 0x27, 0xCF, 0x41, 0x6C, 0x45, 0xB7]
"""The key that the firmware uses for the WiFi password, in `PB.SetWifiCredentials`.

This is a different key from `KEY`, on purpose. Bytes 2, 4, 6 and 7 are
different. The firmware uses each key only in its own handler. The two keys do
not change with time. Only `timed_key()` adds the uptime.
"""

PADDING_LEN = 16


def timed_key(uptime: float) -> list[int]:
    """A copy of getCodecKey() from the PitBoss firmware, in Python."""
    ret = []
    n = floor(max(uptime - 5, 0) / 10)  # The key changes each 10 seconds.
    key = KEY.copy()
    while len(key) > 1:
        v = key.pop(n % len(key))
        ret.append((v ^ n) & 0xFF)
        n = (n * v + v) & 0xFF
    ret.append(key[0])
    return ret


def encode(data: bytes, *, key: list[int] = KEY) -> bytes:
    """A copy of the encode part of codec() from the PitBoss firmware, in Python."""
    data = bytes([randint(0, 254) for _ in range(PADDING_LEN)]) + b"\xff" + data
    ret = bytearray()
    key = key.copy()
    for i in range(len(data)):
        k = key[i % len(key)]
        m = (data[i] ^ k) & 0xFF
        ret.append(m)
        k2 = (i + 1) % len(key)
        key[k2] = ((key[k2] ^ m) + i) & 0xFF
    return bytes(ret)


def decode(data: bytes, *, key: list[int] = KEY) -> bytes:
    """A copy of the decode part of codec() from the PitBoss firmware, in Python."""
    ret = bytearray()
    key = key.copy()
    for i in range(len(data)):
        k = key[i % len(key)]
        m = (data[i] ^ k) & 0xFF
        ret.append(m)
        k2 = (i + 1) % len(key)
        key[k2] = ((key[k2] ^ data[i]) + i) & 0xFF

    try:
        ret = ret[ret.index(0xFF) + 1 :]
    except ValueError:
        pass

    return bytes(ret)
