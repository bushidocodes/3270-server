"""Screen transitions and the default/alternate page flip (#408).

A wipe, scroll, or dissolve is more than one plain Write (row fills compact
to RA) and ends on the destination screen. ``play_frames`` restores the
keyboard only on that last record. ``page_flip`` is an instant cut: Erase/Write
Alternate, addressed in the alternate size, on models 3/4/5, and a normal
Erase/Write on model 2. Bundled panels stay on the 24x80 default space.
"""
import pytest

from ds3270 import encode_pack_addr, to_ebcdic
from dtl import load_panel
from effects import dissolve, page_flip, scroll, wipe
from screen import (
    RA, SBA, WRITE, Color, ERASE_WRITE, ERASE_WRITE_ALTERNATE, Screen, Text,
    XA_FOREGROUND,
)
from server import parse_terminal_type
from session import play_frames

COLS, ROWS = 80, 24
IAC, EOR = 0xFF, 0xEF
# Screen.render's default WCC: reset, keyboard restore, reset MDT.
_WCC_SCREEN = 0x43
# A locked partial Write: reset bit only.
_WCC_LOCKED = 0x40


def _unescape(frame):
    out, i = bytearray(), 0
    while i < len(frame):
        b = frame[i]
        if b == IAC:
            c = frame[i + 1]
            if c == IAC:
                out.append(IAC)
                i += 2
                continue
            if c == EOR:
                return bytes(out)
            i += 2
            continue
        out.append(b)
        i += 1
    return bytes(out)


class _Recorder:
    """Records sends. ``read_input`` counts calls so a transition that waits
    for an AID fails the test."""

    def __init__(self):
        self.sent = []
        self.reads = 0

    def send(self, data, send_data=True):
        self.sent.append((bytes(data), send_data))

    def drain_responses(self):
        pass

    def read_input(self):
        self.reads += 1
        return None


def _played(frames):
    transport = _Recorder()
    play_frames(transport, frames, fps=0)
    assert transport.reads == 0
    return transport.sent


def _dest():
    return Screen().add(Text(3, 1, "LANDED"))


# ── wipe / scroll: several Writes, then the destination, keyboard restored ──

def test_wipe_sends_more_than_one_write_and_ends_on_the_destination():
    frames = wipe(Screen(), _dest(), steps=4, fill="#")
    assert len(frames) == 5
    assert all(frame[0] == WRITE and frame[1] == _WCC_LOCKED for frame in frames[:-1])
    assert frames[-1][0] == ERASE_WRITE and frames[-1][1] == _WCC_SCREEN
    # The curtain is an RA fill. The destination text is only on the last record.
    first = _unescape(frames[0])
    assert RA in first
    # Row 5's fill stops at the start of row 6.
    assert bytes([RA]) + encode_pack_addr(6, 0, COLS) in first
    assert to_ebcdic("#")[0] == first[first.index(RA) + 3]
    assert to_ebcdic("LANDED") not in b"".join(frames[:-1])
    assert to_ebcdic("LANDED") in frames[-1]
    # The bottom band fills through the last cell, so its RA stops at address 0.
    bottom = _unescape(frames[-2])
    assert bytes([RA]) + encode_pack_addr(0, 0, COLS) in bottom

    sent = _played(frames)
    records = [rec for rec, _flag in sent]
    assert [rec[0] for rec in records] == [WRITE, WRITE, WRITE, WRITE, ERASE_WRITE]
    assert [rec[1] & 0x02 for rec in records] == [0, 0, 0, 0, 0x02]
    assert [flag for _rec, flag in sent] == [False, False, False, False, True]
    assert to_ebcdic("LANDED") in records[-1]


def test_wipe_up_fills_the_bottom_band_first():
    frames = wipe(Screen(), _dest(), steps=4, direction="up")
    first = _unescape(frames[0])
    # The bottom band starts at row 18. Address 0 is that band's last-cell RA
    # stop, not an SBA on row 0.
    assert bytes([SBA]) + encode_pack_addr(18, 0, COLS) in first
    assert bytes([SBA]) + encode_pack_addr(0, 0, COLS) not in first
    assert frames[-1][0] == ERASE_WRITE
    assert to_ebcdic("LANDED") in frames[-1]


def test_scroll_reveals_rows_then_the_destination_and_restores_the_keyboard():
    dest = (Screen()
            .add(Text(1, 1, "TOP"))
            .add(Text(10, 1, "-" * 10))
            .add(Text(20, 1, "BOT")))
    frames = scroll(Screen(), dest, steps=4, direction="up")
    assert len(frames) == 5
    assert all(frame[0] == WRITE and frame[1] == _WCC_LOCKED for frame in frames[:-1])
    assert frames[-1][0] == ERASE_WRITE and frames[-1][1] == _WCC_SCREEN
    # Bottom band first: BOT, not TOP. The dash run (row 10) is an RA fill.
    first = _unescape(frames[0])
    assert to_ebcdic("BOT") in first and to_ebcdic("TOP") not in first
    assert RA in _unescape(frames[2])
    last = _unescape(frames[-1])
    assert to_ebcdic("TOP") in last and to_ebcdic("BOT") in last

    sent = _played(frames)
    records = [rec for rec, _flag in sent]
    assert len(records) > 2
    assert all(rec[0] == WRITE for rec in records[:-1])
    assert records[-1][0] == ERASE_WRITE
    assert records[-1][1] & 0x02 and not any(rec[1] & 0x02 for rec in records[:-1])
    assert to_ebcdic("TOP") in records[-1] and to_ebcdic("BOT") in records[-1]


def test_scroll_down_reveals_the_top_band_first():
    dest = Screen().add(Text(1, 1, "TOP")).add(Text(20, 1, "BOT"))
    frames = scroll(Screen(), dest, steps=4, direction="down")
    first = _unescape(frames[0])
    assert to_ebcdic("TOP") in first and to_ebcdic("BOT") not in first
    assert to_ebcdic("BOT") in frames[-1]


def test_dissolve_fills_alternate_rows_then_the_destination():
    frames = dissolve(Screen(), _dest(), passes=2, fill=".")
    assert len(frames) == 3
    assert all(frame[0] == WRITE and frame[1] == _WCC_LOCKED for frame in frames[:-1])
    even, odd = _unescape(frames[0]), _unescape(frames[1])
    assert bytes([SBA]) + encode_pack_addr(0, 0, COLS) in even
    assert bytes([SBA]) + encode_pack_addr(1, 0, COLS) not in even
    assert bytes([SBA]) + encode_pack_addr(1, 0, COLS) in odd
    assert bytes([SBA]) + encode_pack_addr(0, 0, COLS) not in odd
    assert RA in even and RA in odd
    assert frames[-1][0] == ERASE_WRITE and to_ebcdic("LANDED") in frames[-1]
    sent = _played(frames)
    assert len(sent) == 3 and sent[-1][0][1] & 0x02 and not (sent[0][0][1] & 0x02)


def test_wipe_onto_an_alternate_destination_ends_with_ewa():
    dest = Screen(width=80, depth=32, alternate=True).add(Text(30, 1, "LOWER"))
    frames = wipe(Screen(), dest, steps=2)
    assert all(frame[0] == WRITE for frame in frames[:-1])
    assert frames[-1][0] == ERASE_WRITE_ALTERNATE
    assert frames[-1][1] == _WCC_SCREEN
    assert to_ebcdic("LOWER") in frames[-1]
    assert encode_pack_addr(30, 1, COLS) in _unescape(frames[-1])


def test_wipe_passes_color_through_to_the_destination_only():
    dest = Screen().add(Text(1, 1, "X", color=Color.RED))
    frames = wipe(Screen(), dest, steps=2, color=True)
    assert bytes([XA_FOREGROUND, Color.RED.value]) in _unescape(frames[-1])
    assert XA_FOREGROUND not in _unescape(frames[0])


def test_transitions_reject_a_bad_step_fill_or_direction():
    screen, dest = Screen(), _dest()
    for call in (
        lambda: wipe(screen, dest, steps=0),
        lambda: wipe(screen, dest, fill="##"),
        lambda: wipe(screen, dest, direction="sideways"),
        lambda: scroll(screen, dest, steps=0),
        lambda: scroll(screen, dest, direction="sideways"),
        lambda: dissolve(screen, dest, passes=0),
        lambda: dissolve(screen, dest, fill=""),
    ):
        with pytest.raises(ValueError):
            call()


# ── page flip: EWA on models 3/4/5, EW on model 2 ────────────────────────────

@pytest.mark.parametrize("term,rows", [
    ("IBM-3278-3", 32),
    ("IBM-3278-4", 43),
    ("IBM-3279-4-E", 43),
])
def test_page_flip_uses_ewa_and_addresses_the_alternate_rows(term, rows):
    screen = Screen().add(Text(1, 1, "TOP")).add(Text(30, 1, "LOWER"))
    raw = page_flip(screen, parse_terminal_type(term))
    assert raw[0] == ERASE_WRITE_ALTERNATE
    assert raw[1] == _WCC_SCREEN
    assert screen.alternate and screen.depth == rows and screen.width == 80
    body = _unescape(raw)
    assert to_ebcdic("TOP") in body and to_ebcdic("LOWER") in body
    # Row 30 is past the 24x80 default space; the SBA uses the alternate depth.
    assert bytes([0x11]) + encode_pack_addr(30, 1, 80) in body


def test_page_flip_model_5_addresses_the_132_column_space():
    screen = Screen().add(Text(1, 0, "HELLO")).add(Text(5, 100, "WIDE"))
    raw = page_flip(screen, parse_terminal_type("IBM-3278-5"))
    assert raw[0] == ERASE_WRITE_ALTERNATE
    assert raw[1] == _WCC_SCREEN
    assert (screen.width, screen.depth, screen.alternate) == (132, 27, True)
    body = _unescape(raw)
    assert bytes([0x11]) + encode_pack_addr(1, 0, 132) in body
    assert bytes([0x11]) + encode_pack_addr(1, 0, 80) not in body
    assert bytes([0x11]) + encode_pack_addr(5, 100, 132) in body
    assert to_ebcdic("WIDE") in body and to_ebcdic("HELLO") in body


@pytest.mark.parametrize("model", [None, "IBM-3278-2", "IBM-DYNAMIC"])
def test_page_flip_model_2_degrades_to_erase_write(model):
    if isinstance(model, str):
        model = parse_terminal_type(model)
    screen = Screen().add(Text(1, 1, "TOP")).add(Text(30, 1, "LOWER"))
    raw = page_flip(screen, model)
    assert raw[0] == ERASE_WRITE
    assert raw[1] == _WCC_SCREEN
    assert not screen.alternate and (screen.depth, screen.width) == (24, 80)
    body = _unescape(raw)
    assert to_ebcdic("TOP") in body
    assert to_ebcdic("LOWER") not in body
    assert encode_pack_addr(30, 1, 80) not in body


def test_bundled_panels_stay_on_the_default_space():
    for name in ("logon", "ispf", "effects"):
        panel = load_panel(name)
        assert not panel.alternate
        assert (panel.depth, panel.width) == (24, 80)
        assert panel.render()[0] == ERASE_WRITE
