"""Alternate and oversize canvas (#409).

A panel that says WIDTH/DEPTH FIT, or an explicit WIDTH/DEPTH placed on a
terminal canvas, renders on that terminal's addressable space: 24x80 by
default, 43x80 on model 4, 27x132 on model 5, and a Query usable area when
it fits in the 12-bit cap. A usable area past the cap is rejected, the
type-string geometry is kept, and the render neither raises nor emits a raw
0xFF address. Bundled ISPF panels stay 24x80 unless a canvas is supplied.
"""
import logging

from dataclasses import replace

from ds3270 import MAX_ADDRESSABLE_CELLS, SessionContext, encode_pack_addr, to_ebcdic
from dtl import load_dtl, load_panel
from effects import addressable_canvas, demo_frames, page_flip
from screen import ERASE_WRITE, ERASE_WRITE_ALTERNATE, WRITE, Field, Screen, Text
from server import parse_terminal_type
from test_query import _exchange_tn3270e_query, _reply_record
from test_session import ENTER, PF3, FakeTransport
import session
from session import ISPF_OPTION_ADDR, LOGON_PASSWORD_ADDR, LOGON_USERID_ADDR

IAC, EOR = 0xFF, 0xEF

_FIT_FIELD = (
    '<panel width="FIT" depth="FIT"><area>'
    '<dtafld datavar="member" entwidth="8">Name</dtafld>'
    "</area></panel>"
)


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


def _fit(model, source=_FIT_FIELD):
    rows, cols = addressable_canvas(model)
    return load_dtl(source, fit_rows=rows, fit_cols=cols)


def _member(screen):
    return next(item for item in screen.items
                if isinstance(item, Field) and item.name == "member")


# ── the canvas a terminal can address ────────────────────────────────────────

def test_addressable_canvas_is_the_type_string_size():
    assert addressable_canvas(None) == (24, 80)
    assert addressable_canvas(parse_terminal_type("IBM-3278-2")) == (24, 80)
    assert addressable_canvas(parse_terminal_type("IBM-DYNAMIC")) == (24, 80)
    assert addressable_canvas(parse_terminal_type("IBM-3278-4")) == (43, 80)
    assert addressable_canvas(parse_terminal_type("IBM-3279-4-E")) == (43, 80)
    assert addressable_canvas(parse_terminal_type("IBM-3278-5")) == (27, 132)


def test_addressable_canvas_keeps_a_modest_oversize_under_the_cap():
    # 50x80 = 4000 cells, inside MAX_ADDRESSABLE_CELLS (4032). Query folds this
    # in; the canvas must use it rather than the 24x80 type string.
    model = replace(parse_terminal_type("IBM-3278-2-E"), alt_rows=50, alt_cols=80)
    assert 50 * 80 <= MAX_ADDRESSABLE_CELLS
    assert addressable_canvas(model) == (50, 80)


def test_addressable_canvas_rejects_an_oversize_report_and_logs(caplog):
    poison = replace(parse_terminal_type("IBM-3278-4"), alt_rows=60, alt_cols=132)
    assert 60 * 132 > MAX_ADDRESSABLE_CELLS
    with caplog.at_level(logging.WARNING):
        assert addressable_canvas(poison) == (43, 80)
    assert "exceeds 12-bit" in caplog.text
    assert "keeping 80x43" in caplog.text


# ── FIT and explicit WIDTH/DEPTH ─────────────────────────────────────────────

def test_fit_without_a_canvas_stays_on_the_default_space():
    screen = load_dtl('<panel width="FIT" depth="FIT"></panel>')
    assert screen.fit_width and screen.fit_depth
    assert (screen.width, screen.depth, screen.alternate) == (80, 24, False)
    assert screen.render()[0] == ERASE_WRITE
    # %varname is not FIT; it still keeps the default and does not opt in.
    other = load_dtl('<panel width="%wvar"></panel>')
    assert not other.fit_width and other.width == 80


def test_bundled_panels_stay_24x80_without_a_canvas():
    for name in ("logon", "ispf", "effects"):
        panel = load_panel(name)
        assert (panel.width, panel.depth, panel.alternate) == (80, 24, False), name
        assert panel.render()[0] == ERASE_WRITE


def test_explicit_size_without_a_canvas_stays_erase_write():
    # WIDTH/DEPTH alone describe the panel. They select the alternate space
    # only once a terminal canvas is supplied.
    screen = load_dtl('<panel width="132" depth="27"></panel>')
    assert not screen.fit_width and not screen.fit_depth
    assert (screen.width, screen.depth, screen.alternate) == (132, 27, False)
    assert screen.render()[0] == ERASE_WRITE


def test_model_2_fit_panel_is_erase_write_at_24x80():
    screen = _fit(parse_terminal_type("IBM-3278-2"))
    assert (screen.depth, screen.width, screen.alternate) == (24, 80, False)
    assert screen.render()[0] == ERASE_WRITE


def test_model_4_fit_panel_is_43x80_with_sba_and_field_readback():
    screen = _fit(parse_terminal_type("IBM-3278-4"))
    assert (screen.depth, screen.width, screen.alternate) == (43, 80, True)
    screen.add(Text(40, 1, "ROW40"))
    field = _member(screen)
    raw = screen.render()
    body = _unescape(raw)
    assert raw[0] == ERASE_WRITE_ALTERNATE
    assert encode_pack_addr(40, 1, 80) in body
    assert encode_pack_addr(field.row, field.col, 80) in body
    addr = field.row * 80 + field.col + 1
    assert screen.field_addr("member") == addr
    assert screen.parse(0x7D, {addr: "PAYROLL"})[1] == {"member": "PAYROLL"}
    assert to_ebcdic("ROW40") in body
    assert 0xFF not in body


def test_model_5_fit_panel_addresses_27x132():
    screen = _fit(parse_terminal_type("IBM-3278-5"))
    assert (screen.depth, screen.width, screen.alternate) == (27, 132, True)
    screen.add(Text(5, 100, "WIDE"))
    # Row 0's address does not depend on the width, so the read-back check
    # uses a field below row 0 (#347). The DTL field is still keyed by 132.
    screen.add(Field(5, 10, 8, name="acct"))
    flowed = _member(screen)
    raw = screen.render()
    body = _unescape(raw)
    assert raw[0] == ERASE_WRITE_ALTERNATE
    assert encode_pack_addr(5, 100, 132) in body
    assert encode_pack_addr(5, 100, 80) not in body
    assert encode_pack_addr(5, 10, 132) in body
    assert encode_pack_addr(5, 10, 80) not in body
    assert screen.field_addr("member") == flowed.data_addr(132)
    addr = 5 * 132 + 11
    assert screen.field_addr("acct") == addr
    assert screen.parse(0x7D, {addr: "PAYROLL"})[1]["acct"] == "PAYROLL"
    # The stale 80-column key must not resolve to the field (#347).
    assert "acct" not in screen.parse(0x7D, {5 * 80 + 11: "PAYROLL"})[1]
    assert to_ebcdic("WIDE") in body
    assert 0xFF not in body


def test_explicit_width_depth_uses_the_alternate_canvas_when_it_fits():
    model = parse_terminal_type("IBM-3278-5")
    rows, cols = addressable_canvas(model)
    screen = load_dtl('<panel width="132" depth="27"></panel>',
                      fit_rows=rows, fit_cols=cols)
    assert (screen.width, screen.depth, screen.alternate) == (132, 27, True)
    screen.add(Field(5, 10, 8, name="member"))
    assert screen.field_addr("member") == 5 * 132 + 11
    body = _unescape(screen.render())
    assert encode_pack_addr(5, 10, 132) in body
    assert encode_pack_addr(5, 10, 80) not in body


def test_explicit_size_past_the_canvas_is_clamped_and_renders():
    screen = load_dtl('<panel width="160" depth="62"></panel>',
                      fit_rows=24, fit_cols=80)
    assert (screen.width, screen.depth, screen.alternate) == (80, 24, False)
    screen.add(Text(1, 1, "SAFE"))
    body = _unescape(screen.render())
    assert body[0] == ERASE_WRITE
    assert to_ebcdic("SAFE") in body
    assert 0xFF not in body


def test_fit_canvas_past_the_cap_is_refused():
    # 60x132 = 7920 cells. The canvas is not applied; the panel stays 24x80
    # and the render does not raise.
    screen = load_dtl('<panel width="FIT" depth="FIT"></panel>',
                      fit_rows=60, fit_cols=132)
    assert screen.fit_width and screen.fit_depth
    assert (screen.width, screen.depth, screen.alternate) == (80, 24, False)
    screen.add(Text(1, 1, "SAFE"))
    body = _unescape(screen.render())
    assert body[0] == ERASE_WRITE
    assert to_ebcdic("SAFE") in body
    assert 0xFF not in body


def test_modest_oversize_fit_panel_reaches_row_48():
    model = replace(parse_terminal_type("IBM-3278-2-E"), alt_rows=50, alt_cols=80)
    screen = _fit(model, '<panel width="FIT" depth="FIT"></panel>')
    assert (screen.depth, screen.width, screen.alternate) == (50, 80, True)
    screen.add(Text(48, 0, "NEAR"))
    body = _unescape(screen.render())
    assert body[0] == ERASE_WRITE_ALTERNATE
    assert encode_pack_addr(48, 0, 80) in body
    assert 48 * 80 < MAX_ADDRESSABLE_CELLS
    assert 0xFF not in body


def test_pandef_and_help_fit_inherit_the_canvas():
    panel = load_dtl(
        '<pandef id="p" width="FIT" depth="FIT"><panel pandef="p"></panel>',
        fit_rows=43, fit_cols=80)
    assert panel.fit_width and panel.fit_depth
    assert (panel.depth, panel.width, panel.alternate) == (43, 80, True)
    help_panel = load_dtl(
        '<help width="FIT" depth="FIT">Hint</help>',
        fit_rows=27, fit_cols=132)
    assert (help_panel.depth, help_panel.width, help_panel.alternate) == (27, 132, True)


def test_screen_rows_override_wins_over_the_fit_canvas():
    # The member list and the help pager pass screen_rows/screen_cols. Those
    # stay the presentation size even if a canvas is also supplied.
    screen = load_dtl(
        '<panel width="FIT" depth="FIT"></panel>',
        screen_rows=32, screen_cols=80, fit_rows=43, fit_cols=132)
    assert (screen.depth, screen.width) == (32, 80)
    assert not screen.alternate


# ── Query usable area, then the panel ────────────────────────────────────────

def test_dynamic_query_27x132_sizes_a_fit_panel():
    model = replace(parse_terminal_type("IBM-DYNAMIC"), tn3270e=True)
    assert (model.alt_rows, model.alt_cols) == (24, 80)
    out, _wire = _exchange_tn3270e_query(model, _reply_record(cols=132, rows=27))
    assert (out.alt_rows, out.alt_cols) == (27, 132)
    screen = _fit(out)
    assert (screen.depth, screen.width, screen.alternate) == (27, 132, True)
    screen.add(Text(5, 100, "WIDE"))
    body = _unescape(screen.render())
    assert body[0] == ERASE_WRITE_ALTERNATE
    assert encode_pack_addr(5, 100, 132) in body
    assert to_ebcdic("WIDE") in body


def test_dynamic_query_43x80_sizes_a_fit_panel():
    model = replace(parse_terminal_type("IBM-DYNAMIC"), tn3270e=True)
    out, _wire = _exchange_tn3270e_query(model, _reply_record(cols=80, rows=43))
    assert (out.alt_rows, out.alt_cols) == (43, 80)
    screen = _fit(out, '<panel width="FIT" depth="FIT"></panel>')
    assert (screen.depth, screen.width, screen.alternate) == (43, 80, True)
    screen.add(Text(40, 1, "ROW40"))
    body = _unescape(screen.render())
    assert encode_pack_addr(40, 1, 80) in body
    assert to_ebcdic("ROW40") in body


def test_oversize_query_keeps_the_type_string_and_still_renders():
    """132x60 is past the cap. Query keeps the model-4 type string (43x80);
    the FIT panel renders there, with no raw 0xFF address."""
    model = replace(parse_terminal_type("IBM-3278-4-E"), tn3270e=True)
    out, _wire = _exchange_tn3270e_query(model, _reply_record(cols=132, rows=60))
    assert (out.alt_rows, out.alt_cols) == (43, 80)
    assert out.alt_rows * out.alt_cols <= MAX_ADDRESSABLE_CELLS
    screen = _fit(out, '<panel width="FIT" depth="FIT"></panel>')
    assert (screen.depth, screen.width, screen.alternate) == (43, 80, True)
    screen.add(Text(40, 1, "DEEP"))
    body = _unescape(screen.render())
    assert body[0] == ERASE_WRITE_ALTERNATE
    assert to_ebcdic("DEEP") in body
    assert encode_pack_addr(40, 1, 80) in body
    assert 0xFF not in body


# ── page flip and the effects demo on that canvas ────────────────────────────

def test_page_flip_of_an_oversize_model_4_keeps_43x80(caplog):
    poison = replace(parse_terminal_type("IBM-3278-4"), alt_rows=60, alt_cols=132)
    screen = Screen().add(Text(1, 1, "TOP")).add(Text(40, 1, "DEEP"))
    with caplog.at_level(logging.WARNING):
        raw = page_flip(screen, poison)
    assert "exceeds 12-bit" in caplog.text
    assert raw[0] == ERASE_WRITE_ALTERNATE
    assert (screen.depth, screen.width, screen.alternate) == (43, 80, True)
    body = _unescape(raw)
    assert to_ebcdic("TOP") in body and to_ebcdic("DEEP") in body
    assert encode_pack_addr(40, 1, 80) in body
    assert 0xFF not in body


def test_page_flip_of_an_oversize_model_5_keeps_27x132(caplog):
    poison = replace(parse_terminal_type("IBM-3278-5"), alt_rows=60, alt_cols=132)
    screen = Screen().add(Text(5, 100, "WIDE")).add(Text(40, 1, "DEEP"))
    with caplog.at_level(logging.WARNING):
        raw = page_flip(screen, poison)
    assert raw[0] == ERASE_WRITE_ALTERNATE
    assert (screen.depth, screen.width, screen.alternate) == (27, 132, True)
    body = _unescape(raw)
    assert encode_pack_addr(5, 100, 132) in body
    assert encode_pack_addr(5, 100, 80) not in body
    assert to_ebcdic("WIDE") in body
    # Row 40 fits on the rejected 60-row report and not on the 27-row type
    # string, so it is not in the stream — and the render did not raise.
    assert to_ebcdic("DEEP") not in body
    assert 0xFF not in body
    assert "keeping 132x27" in caplog.text


def test_page_flip_of_an_oversize_dynamic_stays_24x80():
    poison = replace(parse_terminal_type("IBM-DYNAMIC"), alt_rows=60, alt_cols=132)
    screen = Screen().add(Text(1, 1, "TOP")).add(Text(40, 1, "DEEP"))
    raw = page_flip(screen, poison)
    assert raw[0] == ERASE_WRITE
    assert (screen.depth, screen.width, screen.alternate) == (24, 80, False)
    body = _unescape(raw)
    assert to_ebcdic("TOP") in body
    assert to_ebcdic("DEEP") not in body
    assert 0xFF not in body


def test_effects_demo_on_a_27x132_canvas_addresses_by_width():
    screen = load_panel("effects", fit_rows=27, fit_cols=132)
    assert (screen.width, screen.depth, screen.alternate) == (132, 27, True)
    frames = demo_frames(screen)
    body = _unescape(frames[0])
    # The box's attribute is at row 4, column 2. On 132 columns that is not
    # the 80-column address.
    assert encode_pack_addr(4, 2, 132) in body
    assert encode_pack_addr(4, 2, 80) not in body
    assert frames[0][0] == WRITE


def test_effects_command_on_model_4_plays_on_the_alternate_canvas(monkeypatch):
    monkeypatch.setattr(session.time, "sleep", lambda _delay: None)
    model = parse_terminal_type("IBM-3278-4")
    transport = FakeTransport([
        (ENTER, {LOGON_USERID_ADDR: "IBMUSER",
                 LOGON_PASSWORD_ADDR: "SYS1"}, 0),
        (ENTER, {ISPF_OPTION_ADDR: "EFFECTS"}, 0),
        (PF3, {}, 0),
        (ENTER, {ISPF_OPTION_ADDR: "X"}, 0),
    ])
    session.run(transport, model=model, ctx=SessionContext(model=model))
    demo = transport.sent[2:-2]
    assert demo[0][0] == ERASE_WRITE_ALTERNATE
    assert to_ebcdic("Effects") in demo[0]
    assert all(rec[0] == 0xF1 for rec in demo[1:])  # WRITE
    assert demo[-1][1] & 0x02
    assert to_ebcdic("DONE") in demo[-1]
    assert to_ebcdic("IBMUSER") in transport.sent[-2]


def test_effects_command_on_model_2_stays_erase_write(monkeypatch):
    monkeypatch.setattr(session.time, "sleep", lambda _delay: None)
    model = parse_terminal_type("IBM-3278-2")
    transport = FakeTransport([
        (ENTER, {LOGON_USERID_ADDR: "IBMUSER",
                 LOGON_PASSWORD_ADDR: "SYS1"}, 0),
        (ENTER, {ISPF_OPTION_ADDR: "EFFECTS"}, 0),
        (PF3, {}, 0),
        (ENTER, {ISPF_OPTION_ADDR: "X"}, 0),
    ])
    session.run(transport, model=model, ctx=SessionContext(model=model))
    demo = transport.sent[2:-2]
    assert demo[0][0] == ERASE_WRITE
    assert to_ebcdic("Effects") in demo[0]
    assert to_ebcdic("DONE") in demo[-1]
