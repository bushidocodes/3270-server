"""Outbound 3270 records must Telnet-escape IAC (#402).

A 0xFF in a screen, partial write, or erase is a Telnet command unless it is
doubled. These tests fail while Screen leaves the body raw, and pass once each
record is escaped exactly once. WSF and TN3270E headers already escape; they
must stay single-escaped, and the inbound framer must collapse the pair back
to one data byte.
"""
from types import SimpleNamespace

from ds3270 import field_attribute, to_ebcdic
from screen import (
    Color,
    ERASE_WRITE,
    EUA,
    SBA,
    SF,
    Screen,
    Text,
    XA_BACKGROUND,
    XA_FOREGROUND,
)
from server import (
    E_RSF_ALWAYS_RESPONSE,
    IAC,
    EOR,
    TN3270EStream,
    SocketTransport,
    _iac_escape,
    read_partition_query_list,
    read_record,
)

# U+009F is 0xFF on every EBCDIC page this server encodes (cp037 and the rest).
_FF_CHAR = "\x9f"


class _Once:
    """recv() yields one chunk, then EOF."""

    def __init__(self, data):
        self._data = data

    def recv(self, n):
        data, self._data = self._data, b""
        return data


class _Capture:
    def __init__(self):
        self.sent = []

    def sendall(self, data):
        self.sent.append(bytes(data))


def _ff_field():
    """An input field whose first data byte encodes to 0xFF."""
    return Screen().field(1, 1, 1, default=_FF_CHAR, mdt=True)


def test_field_byte_encoding_to_ff_is_escaped_on_render_and_partial():
    assert to_ebcdic(_FF_CHAR) == bytes([IAC])
    fa = field_attribute(protected=False, mdt=True)
    for record in (_ff_field().render(),
                   Screen().render_partial([_ff_field().items[0]])):
        # Doubled once in the body; the terminator stays a single IAC EOR.
        assert record.count(b"\xff\xff") == 1
        assert b"\xff\xff\xff" not in record
        assert record.endswith(bytes([IAC, EOR]))
        payload = read_record(_Once(record))
        assert payload is not None
        assert payload.count(IAC) == 1
        # The data byte survived as 0xFF, immediately after the field attribute.
        assert bytes([SF, fa, IAC, SBA]) in payload


def test_extended_attribute_ff_is_escaped():
    # True white is the extended-colour value 0xFF (#405). The renderer must
    # escape it even though today's palette stops at 0xF7.
    white = SimpleNamespace(value=0xFF)
    record = Screen().add(Text(1, 1, "X", color=white)).render(color=True)
    assert record.count(b"\xff\xff") == 1
    assert record.endswith(bytes([IAC, EOR]))
    payload = read_record(_Once(record))
    assert bytes([XA_FOREGROUND, IAC]) in payload
    assert payload.count(IAC) == 1


class _AddressFF:
    """Emit the 12-bit address 4032 (high byte 0xFF) that #348 refuses to encode.

    The cap stays; this still has to be escaped if an order ever writes it.
    """

    row = 0

    def render(self, buf, color=False, cols=80, rows=24, code_page=None):
        buf.extend(bytes([SBA, IAC, 0x40]))


def test_true_white_is_escaped_as_foreground_and_background():
    # Color.TRUE_WHITE is 0xFF (#405). Both the foreground and the background
    # attribute must leave the socket as IAC IAC, and come back as one 0xFF.
    assert Color.TRUE_WHITE.value == IAC
    fg = Screen().add(Text(1, 1, "X", color=Color.TRUE_WHITE)).render(color=True)
    bg = Screen().add(Text(1, 1, "X", background=Color.TRUE_WHITE)).render(
        color=True, bgcolor=True)
    for record, xa in ((fg, XA_FOREGROUND), (bg, XA_BACKGROUND)):
        assert record.count(b"\xff\xff") == 1
        assert record.endswith(bytes([IAC, EOR]))
        payload = read_record(_Once(record))
        assert bytes([xa, IAC]) in payload
        assert payload.count(IAC) == 1


def test_buffer_address_ff_is_escaped():
    record = Screen().add(_AddressFF()).render()
    assert bytes([SBA, IAC, IAC, 0x40]) in record
    assert record.count(b"\xff\xff") == 1
    payload = read_record(_Once(record))
    assert bytes([SBA, IAC, 0x40]) in payload
    assert payload.count(IAC) == 1


def test_erase_input_escapes_an_address_ff(monkeypatch):
    import screen as screen_mod

    real = screen_mod.encode_pack_addr

    def wrapped(row, col, cols=80):
        # render_erase_input positions at (0, 0) and erases back to (0, 0).
        if (row, col) == (0, 0):
            return bytes([IAC, 0x40])
        return real(row, col, cols)

    monkeypatch.setattr(screen_mod, "encode_pack_addr", wrapped)
    record = Screen().render_erase_input()
    payload = read_record(_Once(record))
    # SBA to (0, 0), then EUA back to the same address — two 0xFF high bytes.
    assert payload == bytes([0xF1, 0x43, SBA, IAC, 0x40, EUA, IAC, 0x40])
    assert record.count(b"\xff\xff") == 2
    assert b"\xff\xff\xff" not in record
    assert record.endswith(bytes([IAC, EOR]))


def test_send_path_escapes_once_and_inbound_unescapes():
    record = _ff_field().render()
    # A plain transport must not escape a record the renderer already escaped.
    plain = _Capture()
    SocketTransport(plain).send(record)
    assert plain.sent == [record]

    # TN3270E escapes the header it prepends and leaves the record alone.
    # Seq 0x00FF puts a 0xFF in the header next to the body's data 0xFF.
    sock = _Capture()
    st = TN3270EStream(sock, responses=True)
    st._seq = 0x00FE
    st.sendall(record)
    wire = sock.sent[-1]
    logical = read_record(_Once(wire))
    assert logical[:5] == bytes([0x00, 0x00, E_RSF_ALWAYS_RESPONSE, 0x00, IAC])
    assert logical[5:] == read_record(_Once(record))
    assert logical[5:].count(IAC) == 1
    assert logical[5] == ERASE_WRITE

    inbound = TN3270EStream(_Once(wire), responses=True)
    event = inbound.next_event()
    assert event[0] == "record"
    assert event[2] == logical[5:]


def test_records_without_ff_keep_a_single_iac_eor():
    samples = [
        Screen().add(Text(1, 1, "HELLO")).render(),
        Screen().render_partial([Text(1, 1, "HELLO")]),
        Screen().render_erase_input(),
    ]
    for record in samples:
        assert record.count(IAC) == 1
        assert record.endswith(bytes([IAC, EOR]))


def test_wsf_escape_is_not_doubled():
    query = _iac_escape(read_partition_query_list()) + bytes([IAC, EOR])
    # The partition byte is the only 0xFF, doubled once — not four times.
    assert query.count(b"\xff\xff") == 1
    assert b"\xff\xff\xff" not in query
    assert read_record(_Once(query)) == read_partition_query_list()
