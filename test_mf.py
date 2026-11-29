"""Modify Field (MF, 0x2C): change a field's attributes without rewriting its text.

A plain Write of SBA + MF updates the field attribute and extended pairs at
the field-attribute cell. The field's data bytes are not in the record, so a
later read still shows the original text. Empty and invalid pair lists are
rejected; Color/Highlight DEFAULT are omitted, as they are for SFE (#406).
"""
import pytest

import session
from ds3270 import SessionContext, encode_pack_addr, field_attribute, sba_modify_field
from screen import (
    MF, SBA, SF, SFE, WRITE, XA_BACKGROUND, XA_BASIC, XA_FOREGROUND,
    XA_HIGHLIGHT, XA_OUTLINING,
    Color, Highlight, ModifyField, Outline, Screen, Text,
)
from server import IAC, EOR, read_record


# Row 1, column 5 on a 24x80 screen is buffer address 85.
# 12-bit coded form: high chunk 1 | 0xC0 = 0xC1, low chunk 21 | 0x40 = 0x55.
_ROW, _COL = 1, 5
_ADDR = bytes([0xC1, 0x55])
_STATUS = "STATUS"


class _Once:
    def __init__(self, data):
        self._data = data

    def recv(self, n):
        data, self._data = self._data, b""
        return data


def _payload(record):
    """The 3270 body after one Telnet unescape, terminator dropped."""
    return read_record(_Once(record))


def test_modify_field_highlight_reverse_is_a_known_sequence():
    # WRITE, WCC (reset + keyboard restore, MDT left alone), SBA, MF count=1,
    # highlight → reverse. No field data.
    order = sba_modify_field(_ROW, _COL, [(XA_HIGHLIGHT, Highlight.REVERSE.value)])
    assert order == bytes([SBA]) + _ADDR + bytes([MF, 0x01, XA_HIGHLIGHT, 0xF2])
    record = Screen().render_modify([(_ROW, _COL)], highlight=Highlight.REVERSE)
    assert record == bytes([WRITE, 0x42]) + order + bytes([IAC, EOR])


def test_modify_field_foreground_red_at_a_field_address():
    record = Screen().render_modify([(_ROW, _COL)], {"color": Color.RED})
    assert record == (
        bytes([WRITE, 0x42, SBA]) + _ADDR
        + bytes([MF, 0x01, XA_FOREGROUND, Color.RED.value, IAC, EOR])
    )
    # A keyword overrides the attrs dict; both pairs are emitted, field
    # attribute first, then foreground, then highlight — the SFE order.
    fa = field_attribute(protected=True)
    both = Screen().render_modify(
        [(_ROW, _COL)], {"color": Color.RED}, fa=fa, highlight=Highlight.REVERSE)
    assert bytes([
        MF, 0x03, XA_BASIC, fa, XA_FOREGROUND, Color.RED.value,
        XA_HIGHLIGHT, Highlight.REVERSE.value,
    ]) in both


def test_modify_field_does_not_rewrite_the_fields_text():
    scr = Screen().add(Text(_ROW, _COL, _STATUS, color=Color.GREEN))
    full = scr.render(color=True)
    text = _STATUS.encode("cp037")
    assert text in full
    # The same item, asked to turn red, contributes its address only.
    modified = scr.render_modify([scr.items[0]], color=Color.RED)
    assert text not in modified
    assert SF not in modified and SFE not in modified
    assert modified[0] == WRITE
    assert not (modified[1] & 0x01)          # MDTs are not reset
    assert bytes([XA_FOREGROUND, Color.RED.value]) in modified
    assert bytes([XA_FOREGROUND, Color.GREEN.value]) not in modified


def test_partial_write_of_modify_field_matches_render_modify():
    item = ModifyField(_ROW, _COL, highlight=Highlight.REVERSE)
    partial = Screen().render_partial([item])
    direct = Screen().render_modify([(_ROW, _COL)], highlight=Highlight.REVERSE)
    assert partial == direct
    assert _STATUS.encode("cp037") not in partial


def test_default_color_and_highlight_are_omitted():
    record = Screen().render_modify(
        [(_ROW, _COL)], color=Color.DEFAULT, highlight=Highlight.REVERSE,
        outline=Outline.NONE)
    payload = _payload(record)
    # Skip the WCC: its reset bit makes the byte 0x42, which is also XA_FOREGROUND.
    body = payload[2:]
    assert bytes([XA_HIGHLIGHT, Highlight.REVERSE.value]) in body
    assert XA_FOREGROUND not in body
    assert XA_OUTLINING not in body
    # DEFAULT alone leaves no pairs.
    with pytest.raises(ValueError, match="at least one"):
        Screen().render_modify([(_ROW, _COL)], color=Color.DEFAULT)
    with pytest.raises(ValueError, match="at least one"):
        Screen().render_modify([(_ROW, _COL)], highlight=Highlight.DEFAULT)


def test_empty_and_invalid_pair_lists_are_rejected():
    with pytest.raises(ValueError, match="at least one"):
        sba_modify_field(0, 0, [])
    with pytest.raises(ValueError, match="invalid"):
        sba_modify_field(0, 0, [(0x99, 0x01)])          # unknown attribute type
    with pytest.raises(ValueError, match="invalid"):
        sba_modify_field(0, 0, [(XA_HIGHLIGHT, 256)])   # value is not a byte
    with pytest.raises(ValueError, match="invalid"):
        sba_modify_field(0, 0, [(XA_HIGHLIGHT,)])       # not a pair
    with pytest.raises(ValueError, match="sequence"):
        sba_modify_field(0, 0, None)
    with pytest.raises(ValueError, match="at least one"):
        Screen().render_modify([])
    with pytest.raises(ValueError, match="at least one"):
        Screen().render_modify([(0, 0)])               # address, no attributes
    with pytest.raises(ValueError, match="invalid"):
        Screen().render_modify([(0, 0)], {"nope": Color.RED})


def test_each_host_color_is_a_foreground_and_background_pair():
    colors = (
        Color.NEUTRAL_BLACK, Color.BLUE, Color.RED, Color.PINK, Color.GREEN,
        Color.TURQUOISE, Color.YELLOW, Color.WHITE, Color.BLACK, Color.DEEP_BLUE,
        Color.ORANGE, Color.PURPLE, Color.PALE_GREEN, Color.PALE_TURQUOISE,
        Color.GRAY, Color.TRUE_WHITE,
    )
    assert [c.value for c in colors] == list(range(0xF0, 0x100))
    for c in colors:
        fg = _payload(Screen().render_modify([(0, 0)], color=c))
        assert bytes([XA_FOREGROUND, c.value]) in fg
        assert XA_BACKGROUND not in fg
        bg = _payload(Screen().render_modify(
            [(0, 0)], background=c, bgcolor=True))
        assert bytes([XA_BACKGROUND, c.value]) in bg


def test_true_white_modify_field_is_iac_escaped():
    record = Screen().render_modify([(0, 0)], color=Color.TRUE_WHITE)
    assert Color.TRUE_WHITE.value == IAC
    assert record.count(b"\xff\xff") == 1
    assert record.endswith(bytes([IAC, EOR]))
    payload = _payload(record)
    assert bytes([XA_FOREGROUND, IAC]) in payload
    assert payload.count(IAC) == 1
    bg = Screen().render_modify([(0, 0)], background=Color.TRUE_WHITE, bgcolor=True)
    assert bytes([XA_BACKGROUND, IAC]) in _payload(bg)


def test_background_falls_back_to_reverse_without_support():
    record = Screen().render_modify(
        [(0, 0)], color=Color.YELLOW, background=Color.BLUE,
        highlight=Highlight.UNDERSCORE, bgcolor=False)
    payload = _payload(record)
    assert XA_BACKGROUND not in payload
    assert bytes([XA_FOREGROUND, Color.BLUE.value]) in payload
    assert bytes([XA_HIGHLIGHT, Highlight.REVERSE.value]) in payload
    assert Color.YELLOW.value not in payload
    assert Highlight.UNDERSCORE.value not in payload
    painted = _payload(Screen().render_modify(
        [(0, 0)], color=Color.YELLOW, background=Color.BLUE,
        highlight=Highlight.UNDERSCORE, bgcolor=True))
    assert bytes([XA_FOREGROUND, Color.YELLOW.value]) in painted
    assert bytes([XA_BACKGROUND, Color.BLUE.value]) in painted
    assert bytes([XA_HIGHLIGHT, Highlight.UNDERSCORE.value]) in painted


def test_background_support_comes_from_the_session_model():
    import server
    from dataclasses import replace
    capable = replace(server.parse_terminal_type("IBM-3279-2-E"),
                      background_color=True)
    painted = Screen().render_modify(
        [(1, 1)], background=Color.ORANGE,
        session=SessionContext(color=True, model=capable))
    assert bytes([XA_BACKGROUND, Color.ORANGE.value]) in painted
    plain = replace(server.parse_terminal_type("IBM-3279-2-E"),
                    background_color=False)
    fallback = Screen().render_modify(
        [(1, 1)], background=Color.ORANGE,
        session=SessionContext(color=True, model=plain))
    assert XA_BACKGROUND not in fallback
    assert bytes([XA_HIGHLIGHT, Highlight.REVERSE.value]) in fallback


def test_wcc_locks_the_keyboard_without_resetting_mdt():
    locked = Screen().render_modify(
        [(0, 0)], highlight=Highlight.BLINK, keyboard_restore=False)
    assert locked[0] == WRITE
    assert locked[1] == 0x40                    # reset bit only
    beep = Screen().render_modify(
        [(0, 0)], highlight=Highlight.BLINK, sound_alarm=True,
        keyboard_restore=False)
    assert beep[1] == 0x44                      # alarm, keyboard still locked
    assert not (beep[1] & 0x01)


def test_several_targets_and_per_item_attributes():
    record = Screen().render_modify(
        [ModifyField(1, 1, color=Color.RED), ModifyField(2, 1, color=Color.BLUE)])
    payload = _payload(record)
    assert payload.count(SBA) == 2
    assert payload.count(MF) == 2
    assert bytes([XA_FOREGROUND, Color.RED.value]) in payload
    assert bytes([XA_FOREGROUND, Color.BLUE.value]) in payload
    # A shared attribute applies to every target and replaces the item's own.
    shared = _payload(Screen().render_modify(
        [Text(1, 1, "KEEP", color=Color.RED), Text(2, 1, "KEEP", color=Color.BLUE)],
        highlight=Highlight.REVERSE))
    assert "KEEP".encode("cp037") not in shared
    assert XA_FOREGROUND not in shared[2:]          # WCC is 0x42; the orders are not
    assert shared.count(bytes([XA_HIGHLIGHT, Highlight.REVERSE.value])) == 2
    # A linear address and a wider screen use that screen's columns.
    wide = Screen(width=132, depth=27)
    addr = encode_pack_addr(1, 1, 132)
    assert bytes([SBA]) + addr in wide.render_modify(
        [1 * 132 + 1], highlight=Highlight.UNDERSCORE)
    assert wide.render_modify([(1, 1)], highlight=Highlight.UNDERSCORE)[0] == WRITE


class _Clock:
    def __init__(self):
        self.sent = []

    def send(self, data, send_data=True):
        self.sent.append((bytes(data), send_data))

    def drain_responses(self):
        pass


def test_play_frames_sends_modify_field_without_the_text():
    text = _STATUS.encode("cp037")
    scr = Screen().add(Text(1, 1, _STATUS))
    frames = [
        scr.render_modify([(1, 1)], color=Color.YELLOW, keyboard_restore=True),
        scr.render_partial([ModifyField(1, 1, color=Color.TRUE_WHITE)]),
        scr.render_modify([(1, 1)], highlight=Highlight.REVERSE),
    ]
    transport = _Clock()
    session.play_frames(transport, frames, fps=0)
    records = [rec for rec, _ in transport.sent]
    assert [flag for _, flag in transport.sent] == [False, False, True]
    assert [rec[1] & 0x02 for rec in records] == [0, 0, 0x02]
    assert all(rec[0] == WRITE and not (rec[1] & 0x01) for rec in records)
    assert all(text not in rec and MF in rec for rec in records)
    # True white survived the keyboard-restore patch as one escaped data byte.
    assert records[1].count(b"\xff\xff") == 1
    assert bytes([XA_FOREGROUND, IAC]) in _payload(records[1])
