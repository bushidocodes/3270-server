"""WINDOW=YES pop-ups (#410).

A window panel loads as metadata. Framing centers a Graphic Escape box on the
presentation space, puts WINTITLE on the top edge, and leaves the keyboard
restored so the field inside can be read back. A panel that is not a window
renders the same bytes it did before. The POPUP session command paints that
frame as one partial Write over the menu; Enter reads the field and PF3
cancels.
"""
from ds3270 import SessionContext, encode_pack_addr, to_ebcdic
from dtl import load_dtl, load_panel
from effects import addressable_canvas, frame_window
from screen import GE, Line, SBA, SFE, WRITE, Field, GraphicText, Text
from server import parse_terminal_type
from test_session import ENTER, ERASE_WRITE, PF3, FakeTransport
import session
from session import (
    DEFAULT_COLS,
    ISPF_OPTION_ADDR,
    LOGON_PASSWORD_ADDR,
    LOGON_USERID_ADDR,
    MENU_ROWS,
)

IAC, EOR = 0xFF, 0xEF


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


def _body(screen):
    """The unescaped orders of the pop-up's partial Write."""
    raw = screen.render_partial(screen.items, cursor_at=screen.cursor_at)
    assert raw[0] == WRITE
    assert raw[1] & 0x02                     # keyboard restored
    return _unescape(raw)


def _edge(screen, corner):
    return next(item for item in screen.items
                if isinstance(item, GraphicText)
                and item.codes[:1] == bytes([corner.value]))


def _reply(screen):
    return next(item for item in screen.items
                if isinstance(item, Field) and item.name == "reply")


def test_window_flag_does_not_change_the_loaded_stream():
    """WINDOW/WINTITLE are metadata at load. The field stream matches the
    same panel with the flag off, and no GE box is added yet."""
    body = '<area><info>Hi</info></area></panel>'
    plain = load_dtl('<panel width="30" depth="6">' + body)
    flagged = load_dtl(
        '<panel width="30" depth="6" window="yes" wintitle="Pop-Up">' + body)
    assert flagged.window is True and flagged.window_title == "Pop-Up"
    assert flagged.render() == plain.render()
    assert not any(isinstance(item, GraphicText) for item in flagged.items)


def test_frame_window_centers_a_ge_box_and_the_title():
    """The framed pop-up is a restoring Write: GE corners and rules, the
    title on the top edge, the field inside, no field outlining."""
    screen = load_panel("popup")
    assert screen.command_for("PF3") == "EXIT"
    assert not any(isinstance(item, GraphicText) for item in screen.items)
    frame_window(screen, rows=MENU_ROWS, cols=DEFAULT_COLS)

    body = _body(screen)
    for corner in (Line.TOP_LEFT, Line.TOP_RIGHT,
                   Line.BOTTOM_LEFT, Line.BOTTOM_RIGHT, Line.VERTICAL):
        assert bytes([GE, corner.value]) in body
    # A long edge compacts to a GE'd RA, which still carries the rule byte.
    assert bytes([GE, Line.HORIZONTAL.value]) in body

    top = _edge(screen, Line.TOP_LEFT)
    bottom = _edge(screen, Line.BOTTOM_LEFT)
    title = next(item for item in screen.items
                 if isinstance(item, Text) and "Pop-Up" in item.text)
    assert title.row == top.row
    first = top.col + 1
    last = top.col + len(top.codes)
    assert top.col < title.col < last
    center = (first + last) / 2
    assert abs(center - (DEFAULT_COLS - 1) / 2) <= 1
    assert 0 < top.row < MENU_ROWS - 2          # centered, not pinned to row 0

    field = _reply(screen)
    assert top.row < field.row < bottom.row
    assert first < field.col < last
    assert field.cursor is True
    assert all(getattr(item, "outline", None) is None for item in screen.items)
    assert SFE not in body                       # mono: no outlining, no SFE

    assert to_ebcdic("Pop-Up") in body
    assert to_ebcdic("PF3 cancels") in body
    assert (screen.width, screen.depth) == (DEFAULT_COLS, MENU_ROWS)
    # The title's SBA is addressed on the menu's 80-column buffer.
    assert bytes([SBA]) + encode_pack_addr(title.row, title.col, DEFAULT_COLS) in body

    addr = field.data_addr(screen.width)
    _aid, named = screen.parse(ENTER, {addr: "HELLO"})
    assert named["reply"] == "HELLO"

    # Framing twice does not walk the box further down the screen.
    frame_window(screen, rows=MENU_ROWS, cols=DEFAULT_COLS)
    assert _edge(screen, Line.TOP_LEFT).row == top.row
    assert _reply(screen).data_addr(screen.width) == addr


def test_frame_window_without_a_title_still_draws_the_box():
    """OUTLINE is not set and WINTITLE is absent. The visible frame is the
    GE box around the text."""
    screen = load_dtl(
        '<panel window="yes" width="20" depth="6"><area><info>Hi</info></area>'
        '</panel>')
    frame_window(screen, rows=MENU_ROWS, cols=DEFAULT_COLS)
    body = _body(screen)
    assert bytes([GE, Line.TOP_LEFT.value]) in body
    assert bytes([GE, Line.BOTTOM_RIGHT.value]) in body
    assert bytes([GE, Line.VERTICAL.value]) in body
    assert to_ebcdic("Hi") in body
    assert all(getattr(item, "outline", None) is None for item in screen.items)
    assert SFE not in body


def test_frame_window_leaves_non_window_panels_byte_identical():
    """Bundled panels are not windows. Framing them changes nothing."""
    samples = {
        "logon": load_panel("logon"),
        "ispf": load_panel("ispf", ZUSER="IBMUSER ", ZTIME="12:00"),
        "settings": load_panel("settings"),
        "effects": load_panel("effects"),
    }
    for screen in samples.values():
        before = screen.render()
        items = list(screen.items)
        frame_window(screen, rows=MENU_ROWS, cols=DEFAULT_COLS)
        assert screen.window is False
        assert screen.render() == before
        assert screen.items == items


def test_frame_window_on_the_model_4_canvas_uses_that_space():
    """A pop-up over a FIT/model-4 screen is centered on that canvas, and
    its buffer addresses use the canvas width (80), not the panel's own."""
    rows, cols = addressable_canvas(parse_terminal_type("IBM-3278-4"))
    assert (rows, cols) == (43, 80)
    screen = load_panel("popup")
    frame_window(screen, rows=rows, cols=cols)
    assert (screen.depth, screen.width) == (43, 80)
    top = _edge(screen, Line.TOP_LEFT)
    assert 8 < top.row < 35
    body = _body(screen)
    assert bytes([SBA]) + encode_pack_addr(top.row, top.col, cols) in body
    assert bytes([GE, Line.TOP_LEFT.value]) in body


def test_popup_command_reads_the_field_and_pf3_cancels(monkeypatch):
    """POPUP is not a menu choice. Enter returns the reply at the framed
    field's address; PF3 dismisses with no reply. Both are partial Writes,
    and the menu repaint that follows is what removes the pop-up."""
    menu = load_panel("ispf")
    assert "POPUP" not in menu.selections
    assert "POPUP" not in menu.selection_targets
    assert menu.command_field.length >= len("POPUP")

    framed = frame_window(load_panel("popup"), rows=MENU_ROWS, cols=DEFAULT_COLS)
    addr = framed.field_addr("reply")

    transport = FakeTransport([
        (ENTER, {LOGON_USERID_ADDR: "IBMUSER",
                 LOGON_PASSWORD_ADDR: "SYS1"}, 0),
        (ENTER, {ISPF_OPTION_ADDR: "POPUP"}, 0),
        (ENTER, {addr: "HELLO"}, 0),
        (ENTER, {ISPF_OPTION_ADDR: "POPUP"}, 0),
        (PF3, {}, 0),
        (ENTER, {ISPF_OPTION_ADDR: "X"}, 0),
    ])
    session.run(transport, ctx=SessionContext())

    popup, echoed, again, returned = transport.sent[2:6]
    assert popup[0] == WRITE and again[0] == WRITE
    assert popup[1] & 0x02 and again[1] & 0x02
    for record in (popup, again):
        assert GE in record
        assert to_ebcdic("Pop-Up") in record
        assert to_ebcdic("ISPF Primary Option Menu") not in record
    assert echoed[0] == ERASE_WRITE
    assert to_ebcdic("REPLY HELLO") in echoed
    assert returned[0] == ERASE_WRITE
    assert to_ebcdic("REPLY HELLO") not in returned
    assert to_ebcdic("IBMUSER") in returned
    assert transport.sent[-1][0] == ERASE_WRITE          # X: back to logon
