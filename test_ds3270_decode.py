"""Inbound 3270 decoding lives in the codec module (#375).

``decode_buffer_addr`` and ``parse_3270_reply`` are the inverse of the encode
helpers. They have to be importable from :mod:`ds3270` alone, so a round trip
does not pull in the protocol layer (sockets, TLS, Telnet negotiation).
"""
from ds3270 import (
    SA,
    SBA,
    decode_buffer_addr,
    encode_pack_addr,
    parse_3270_reply,
    to_ebcdic,
)


def test_decode_helpers_live_in_ds3270():
    """The inbound codec is defined in the dependency-free module, not re-exported
    from the protocol layer."""
    assert decode_buffer_addr.__module__ == "ds3270"
    assert parse_3270_reply.__module__ == "ds3270"


def test_decode_buffer_addr_inverts_encode_pack_addr():
    """A 12-bit coded address from encode_pack_addr decodes back to the same cell."""
    for row in range(24):
        for col in range(80):
            hi, lo = encode_pack_addr(row, col)
            assert decode_buffer_addr(hi, lo) == row * 80 + col


def test_decode_buffer_addr_14bit_binary():
    """Positions past the 12-bit coded range arrive as 14-bit binary addresses
    (top two bits of the high byte clear) and decode to that linear address."""
    addr = 5000
    hi, lo = (addr >> 8) & 0x3F, addr & 0xFF
    assert (hi & 0xC0) == 0
    assert decode_buffer_addr(hi, lo) == addr


def test_parse_3270_reply_round_trip():
    """An AID reply built with the encode helpers parses without importing server."""
    addr = 5 * 80 + 17
    row, col = divmod(addr, 80)
    payload = (
        bytes([0x7D])                          # Enter
        + encode_pack_addr(0, 9)               # cursor
        + bytes([SBA]) + encode_pack_addr(row, col)
        + to_ebcdic("IBMUSER")
    )
    aid, fields, cursor, attrs = parse_3270_reply(payload)
    assert aid == 0x7D
    assert cursor == 9
    assert fields == {addr: "IBMUSER"}
    assert attrs == {}


def test_parse_3270_reply_consumes_shared_sa_order():
    """Set Attribute triples use the shared SA constant and are attributes, not text."""
    assert SA == 0x28
    addr = 3 * 80 + 5
    row, col = divmod(addr, 80)
    payload = (
        bytes([0x7D]) + encode_pack_addr(0, 0)
        + bytes([SBA]) + encode_pack_addr(row, col)
        + bytes([SA, 0x42, 0xF2])
        + to_ebcdic("HI")
    )
    _aid, fields, _cursor, attrs = parse_3270_reply(payload)
    assert fields == {addr: "HI"}
    assert attrs == {addr: [(0x42, 0xF2)]}


def test_server_reexports_decode_codec():
    """Existing callers keep the old private names, and the public names too."""
    import server

    assert server.decode_buffer_addr is decode_buffer_addr
    assert server.parse_3270_reply is parse_3270_reply
    assert server._decode_buffer_addr is decode_buffer_addr
    assert server._parse_3270_reply is parse_3270_reply
