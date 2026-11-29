"""Effects primitives: box, bar, marquee, and sprite (#407).

Each primitive is rendered on a fixed 24x80 buffer and the orders are read
back from the unescaped Write. The box is GE (and RA on a long edge), the bar
is RA with a background or its reverse-video fallback, the marquee's colour is
SA, and a sprite move is an erase SBA followed by a draw SBA.
"""
import pytest

import session
from ds3270 import SessionContext, encode_pack_addr, to_ebcdic
from dtl import load_panel
from effects import bar, box, demo_frames, marquee, sprite
from screen import (
    GE, MF, RA, SA, SBA, WRITE, Color, Highlight, Line, Screen,
    XA_BACKGROUND, XA_FOREGROUND, XA_HIGHLIGHT,
)
from test_session import ENTER, ERASE_WRITE, PF3, FakeTransport
from session import ISPF_OPTION_ADDR, LOGON_PASSWORD_ADDR, LOGON_USERID_ADDR

COLS, ROWS = 80, 24
IAC, EOR = 0xFF, 0xEF


def _body(items, *, color=False, bgcolor=False):
    """The unescaped orders of a partial Write of ``items`` on a 24x80 screen."""
    raw = Screen(width=COLS, depth=ROWS).render_partial(
        items, color=color, bgcolor=bgcolor)
    return _unescape(raw)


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


def _sba(row, col):
    return bytes([SBA]) + encode_pack_addr(row, col, COLS)


# ── box: SBA + GE, and a GE'd RA on a long edge ──────────────────────────────

def test_box_emits_ge_corners_and_a_repeat_on_the_long_edge():
    body = _body(box(3, 2, 20, 4))
    assert body[0] == WRITE
    # Top edge: attribute at (3, 2), glyphs from column 3. One corner, then
    # 18 horizontals compacted to RA stopping at column 22, then the other corner.
    assert _sba(3, 2) in body
    assert bytes([GE, Line.TOP_LEFT.value]) in body
    assert bytes([GE, Line.TOP_RIGHT.value]) in body
    ra = body.index(RA)
    assert body[ra + 1:ra + 3] == encode_pack_addr(3, 22, COLS)
    assert body[ra + 3] == GE and body[ra + 4] == Line.HORIZONTAL.value
    # Sides on the rows between the edges, left attribute at col 2 and right
    # at col 21 (the cell before the right-hand glyph).
    assert _sba(4, 2) in body and _sba(5, 2) in body
    assert _sba(4, 21) in body and _sba(5, 21) in body
    assert body.count(bytes([GE, Line.VERTICAL.value])) == 4
    assert bytes([GE, Line.BOTTOM_LEFT.value]) in body
    assert bytes([GE, Line.BOTTOM_RIGHT.value]) in body
    assert _sba(6, 2) in body


def test_box_of_two_rows_has_no_verticals_and_a_narrow_box_has_no_ra():
    short = _body(box(1, 1, 20, 2))
    assert bytes([GE, Line.VERTICAL.value]) not in short
    assert bytes([GE, Line.TOP_LEFT.value]) in short
    assert bytes([GE, Line.BOTTOM_RIGHT.value]) in short
    narrow = _body(box(1, 1, 2, 3))
    assert RA not in narrow
    assert bytes([GE, Line.TOP_LEFT.value, GE, Line.TOP_RIGHT.value]) in narrow
    assert bytes([GE, Line.VERTICAL.value]) in narrow


def test_box_rejects_a_degenerate_size():
    for w, h in ((1, 4), (4, 1), (0, 0)):
        try:
            box(0, 0, w, h)
        except ValueError:
            continue
        raise AssertionError(f"box {w}x{h} should be rejected")


# ── bar: SBA + RA, background or reverse ─────────────────────────────────────

def test_full_bar_is_an_ra_fill_with_background():
    body = _body(bar(1, 0, 10, 10, fill="#", background=Color.GREEN),
                 color=True, bgcolor=True)
    assert _sba(1, 0) in body
    assert body.count(bytes([SBA])) == 1          # no track field when full
    ra = body.index(RA)
    assert body[ra + 1:ra + 3] == encode_pack_addr(1, 11, COLS)
    assert body[ra + 3] == to_ebcdic("#")[0]
    assert bytes([XA_BACKGROUND, Color.GREEN.value]) in body
    assert XA_HIGHLIGHT not in body


def test_bar_background_falls_back_to_reverse_without_support():
    body = _body(bar(1, 0, 10, 10, background=Color.GREEN),
                 color=True, bgcolor=False)
    assert RA in body
    assert XA_BACKGROUND not in body
    assert bytes([XA_FOREGROUND, Color.GREEN.value]) in body
    assert bytes([XA_HIGHLIGHT, Highlight.REVERSE.value]) in body


def _ra_char(body, nth=0):
    """The repeated character of the nth RA order."""
    start = 0
    for _ in range(nth + 1):
        ra = body.index(RA, start)
        start = ra + 1
    return body[ra + 3]


def test_partial_bar_is_two_sbas_and_clamps_the_fill():
    body = _body(bar(2, 5, 12, 6, fill="#", track="."))
    assert _sba(2, 5) in body
    # Track attribute sits one cell past the lit run (col 5+6+1).
    assert _sba(2, 12) in body
    assert _ra_char(body, 0) == to_ebcdic("#")[0]
    assert _ra_char(body, 1) == to_ebcdic(".")[0]
    # A fill past the end is the whole meter and nothing else.
    full = _body(bar(2, 5, 12, 100, fill="#"))
    assert full.count(bytes([SBA])) == 1
    assert _ra_char(full) == to_ebcdic("#")[0]
    # Nothing lit: only the track, at the meter's own column.
    empty = _body(bar(2, 5, 8, 0, track="."))
    assert empty.count(bytes([SBA])) == 1
    assert _sba(2, 5) in empty
    assert _ra_char(empty) == to_ebcdic(".")[0]


def test_bar_rejects_a_bad_width_or_a_multi_character_fill():
    try:
        bar(0, 0, 0, 0)
    except ValueError:
        pass
    else:
        raise AssertionError("width 0 accepted")
    try:
        bar(0, 0, 4, 2, fill="##")
    except ValueError:
        pass
    else:
        raise AssertionError("multi-character fill accepted")


# ── marquee: shift a line, SA when coloured ──────────────────────────────────

def test_marquee_shifts_one_cell_per_frame_and_wraps():
    frames = marquee(0, 1, 4, "ABCDEFGH", steps=5, gap=0)
    texts = [item.text for item in frames]
    assert texts == ["ABCD", "BCDE", "CDEF", "DEFG", "EFGH"]
    # A step past the source lands back at the start.
    wrapped = marquee(0, 1, 4, "ABCD", steps=5, gap=0)
    assert wrapped[4].text == wrapped[0].text == "ABCD"
    assert wrapped[1].text == "BCDA"
    body = _body([frames[1]])
    assert _sba(0, 1) in body
    assert to_ebcdic("BCDE") in body
    assert SA not in body                        # no colour: no SA


def test_marquee_color_is_an_sa_run_and_background_falls_back():
    item = marquee(4, 3, 6, "HELLO", steps=1, gap=0,
                   color=Color.YELLOW, background=Color.BLUE)[0]
    painted = _body([item], color=True, bgcolor=True)
    assert bytes([SA, XA_FOREGROUND, Color.YELLOW.value]) in painted
    assert bytes([SA, XA_BACKGROUND, Color.BLUE.value]) in painted
    assert to_ebcdic("HELLO") in painted
    fallback = _body([item], color=True, bgcolor=False)
    assert XA_BACKGROUND not in fallback
    assert bytes([SA, XA_HIGHLIGHT, Highlight.REVERSE.value]) in fallback
    assert bytes([SA, XA_FOREGROUND, Color.BLUE.value]) in fallback
    # Mono ignores the runs: the same characters, no SA.
    mono = _body([item], color=False)
    assert SA not in mono and to_ebcdic(item.text) in mono


def test_marquee_rejects_an_empty_schedule():
    with pytest.raises(ValueError):
        marquee(0, 0, 0, "X")
    with pytest.raises(ValueError):
        marquee(0, 0, 4, "X", steps=0)


# ── sprite: erase the old cells, SBA-draw the new ones ──────────────────────

def test_sprite_move_erases_then_draws_at_the_new_address():
    body = _body(sprite(6, 20, "ABCDEFGH", old=(6, 1)))
    erase_at = body.index(_sba(6, 1))
    draw_at = body.index(_sba(6, 20))
    assert erase_at < draw_at
    # The old footprint is 8 spaces, long enough to compact to RA, and that
    # RA sits between the two SBAs. The figure's text sits after the draw.
    ra = body.index(RA)
    assert erase_at < ra < draw_at
    assert body[ra + 1:ra + 3] == encode_pack_addr(6, 10, COLS)  # 1+1+8
    assert to_ebcdic("ABCDEFGH") in body[draw_at:]
    assert to_ebcdic("ABCDEFGH") not in body[:draw_at]


def test_sprite_draw_color_is_sa_and_a_first_draw_does_not_erase():
    body = _body(sprite(2, 4, "<*>", color=Color.YELLOW), color=True)
    assert body.count(bytes([SBA])) == 1
    assert _sba(2, 4) in body
    assert bytes([SA, XA_FOREGROUND, Color.YELLOW.value]) in body
    assert to_ebcdic("<*>") in body
    assert RA not in body                         # three cells, under the RA floor


def test_sprite_rejects_empty_text_and_a_bad_old_position():
    try:
        sprite(0, 0, "")
    except ValueError:
        pass
    else:
        raise AssertionError("empty sprite accepted")
    try:
        sprite(0, 0, "X", old=(1,))
    except ValueError:
        pass
    else:
        raise AssertionError("bad old position accepted")


# ── the demo sequence, and opening it from the menu ─────────────────────────

def test_demo_frames_use_sba_ra_ge_sa_and_modify_field_on_a_24x80_screen():
    screen = Screen(width=COLS, depth=ROWS)
    mono = demo_frames(screen, color=False)
    color = demo_frames(screen, color=True, bgcolor=True)
    assert all(frame[0] == WRITE and not (frame[1] & 0x02) for frame in mono)
    assert len(color) == len(mono) + 2            # the two-frame colour pulse
    mono_body = b"".join(_unescape(f) for f in mono)
    color_body = b"".join(_unescape(f) for f in color)
    for body in (mono_body, color_body):
        assert SBA in body and RA in body and GE in body
        assert to_ebcdic("DONE") in body
        assert to_ebcdic("<*>") in body
    assert SA not in mono_body and MF not in mono_body
    assert bytes([SA, XA_FOREGROUND, Color.TURQUOISE.value]) in color_body
    assert bytes([XA_BACKGROUND, Color.GREEN.value]) in color_body
    assert MF in color_body
    # The pulse retints the bar and then restores it, without the figure's text.
    pulse = [_unescape(f) for f in color if MF in _unescape(f)]
    assert len(pulse) == 2
    assert to_ebcdic("#")[0] not in pulse[0]
    assert bytes([Color.YELLOW.value]) in pulse[0]
    assert bytes([Color.GREEN.value]) in pulse[1]


def test_effects_command_plays_and_pf3_returns_with_the_keyboard_unlocked(monkeypatch):
    """EFFECTS is not a menu choice. The session plays the demo and PF3 leaves
    it. The keyboard stays locked until the last frame, and that PF3 is the
    AID after the sequence — nothing is read between frames."""
    monkeypatch.setattr(session.time, "sleep", lambda _delay: None)
    menu = load_panel("ispf")
    assert "EFFECTS" not in menu.selections
    assert "EFFECTS" not in menu.selection_targets
    assert menu.command_field.length >= len("EFFECTS")

    transport = FakeTransport([
        (ENTER, {LOGON_USERID_ADDR: "IBMUSER",
                 LOGON_PASSWORD_ADDR: "SYS1"}, 0),
        (ENTER, {ISPF_OPTION_ADDR: "EFFECTS"}, 0),
        (PF3, {}, 0),
        (ENTER, {ISPF_OPTION_ADDR: "X"}, 0),
    ])
    session.run(transport, ctx=SessionContext())

    demo = transport.sent[2:-2]
    assert demo[0][0] == ERASE_WRITE              # the panel, keyboard locked
    assert all(rec[0] == WRITE for rec in demo[1:])
    assert all(not (rec[1] & 0x02) for rec in demo[:-1])
    assert demo[-1][1] & 0x02                     # last frame unlocks
    assert GE in b"".join(demo) and RA in b"".join(demo)
    assert to_ebcdic("DONE") in demo[-1]
    assert to_ebcdic("IBMUSER") in transport.sent[-2]   # PF3: back on the menu
    assert transport.sent[-1][0] == ERASE_WRITE         # X: the logon panel
