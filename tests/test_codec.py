from random import seed

from pytboss import codec


def test_encode_decode():
    seed(1234)
    # Client sends a PB.SetDevicePassword RPC with this encoding
    newpw = codec.encode(b"foobar")
    # The firmware then decodes it, and saves it in the grillPassword global.
    saved = codec.decode(newpw)
    # When the client sends the password, it encodes it with the grill uptime.
    param = codec.encode(b"foobar", key=codec.timed_key(11.0))
    # The firmware then decodes it with its uptime.
    check = codec.decode(param, key=codec.timed_key(12.0))
    # Then the firmware compares it with the saved password.
    assert saved == check


def test_decode_without_marker():
    # If the decoded data has no 0xFF marker, the code returns the raw
    # decoded bytes with no change. It does not raise an error.
    assert codec.decode(b"") == b""
