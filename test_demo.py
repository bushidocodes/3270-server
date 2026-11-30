"""Demoscene gallery frame generation (#424).

The intros are pure functions of the terminal, the colour flags, and a seed.
The same seed is the same bytes. A colour terminal with background support
gets XA 0x45; a mono terminal gets the motion in characters and no extended
colour. Model 4/5 open on Erase/Write Alternate. The session test drives
DEMO the way EFFECTS is driven: no sockets, and the frame timer is a fake.
"""
import session
from demo import INTROS, TARGET_FPS, intro_frames, resolve_intro
from ds3270 import SessionContext, encode_pack_addr, to_ebcdic
from dtl import load_panel
from screen import (
    ERASE_WRITE,
    ERASE_WRITE_ALTERNATE,
    GE,
    MF,
    SA,
    SBA,
    XA_BACKGROUND,
    Color,
)
from server import parse_terminal_type
from test_effects import _unescape
from test_session import ENTER, PF3, FakeTransport
from session import ISPF_OPTION_ADDR, LOGON_PASSWORD_ADDR, LOGON_USERID_ADDR

IAC, EOR = 0xFF, 0xEF


def _login():
    return (ENTER, {LOGON_USERID_ADDR: "IBMUSER",
                    LOGON_PASSWORD_ADDR: "SYS1"}, 0)


def _body(frames):
    return b"".join(_unescape(frame) for frame in frames)


def _bare_iac(frame):
    """True when every 0xFF is an IAC escape or the EOR terminator."""
    i = 0
    while i < len(frame):
        if frame[i] == IAC:
            assert i + 1 < len(frame) and frame[i + 1] in (IAC, EOR)
            i += 2
            continue
        i += 1


def test_target_rate_and_gallery_choices_match_the_panel():
    assert TARGET_FPS == 10
    screen = load_panel("demo")
    assert list(screen.selections) == [key for key, _name, _title in INTROS]
    for key, name, _title in INTROS:
        assert screen.selections[key].upper() == name
        assert resolve_intro(key) == key
        assert resolve_intro(name.lower()) == key
    assert resolve_intro("") is None
    assert resolve_intro("NOPE") is None
    assert screen.command_field.length >= len("STARFIELD")
    assert "DEMO" not in load_panel("ispf").selections


def test_frames_are_deterministic_and_a_new_seed_moves_the_stars():
    model = parse_terminal_type("IBM-3279-4-E")
    for key, _name, _title in INTROS:
        first = intro_frames(key, model, color=True, bgcolor=True, seed=3)
        second = intro_frames(key, model, color=True, bgcolor=True, seed=3)
        assert first == second
        assert first and all(len(frame) < 20000 for frame in first)
        for frame in first:
            _bare_iac(frame)
    stars = intro_frames("3", None, seed=1)
    assert stars != intro_frames("3", None, seed=2)
    assert intro_frames("5", None, seed=1) != intro_frames("5", None, seed=2)


def test_mono_model_2_degrades_and_model_4_uses_the_alternate_canvas():
    mono = parse_terminal_type("IBM-3278-2")
    copper = intro_frames("1", mono, color=False, bgcolor=False, seed=1)
    body = _body(copper)
    assert copper[0][0] == ERASE_WRITE
    assert all(frame[0] != ERASE_WRITE_ALTERNATE for frame in copper)
    assert to_ebcdic("COPPER") in body
    assert to_ebcdic("<*>") in body
    assert SA not in body and MF not in body
    assert bytes([XA_BACKGROUND]) not in body
    # Row 40 does not exist on the 24x80 default space. Match the SBA, not a
    # chance occurrence of those two bytes inside EBCDIC text.
    assert bytes([SBA]) + encode_pack_addr(40, 0, 80) not in body

    color = intro_frames("1", mono, color=True, bgcolor=True, seed=1)
    color_body = _body(color)
    assert bytes([XA_BACKGROUND, Color.RED.value]) in color_body
    assert bytes([XA_BACKGROUND, Color.BLUE.value]) in color_body
    assert color[0][0] == ERASE_WRITE

    model4 = parse_terminal_type("IBM-3279-4-E")
    wide = intro_frames("1", model4, color=True, bgcolor=True, seed=1)
    wide_body = _body(wide)
    assert wide[0][0] == ERASE_WRITE_ALTERNATE
    assert bytes([SBA]) + encode_pack_addr(40, 0, 80) in wide_body

    model5 = parse_terminal_type("IBM-3279-5-E")
    scroller = intro_frames("4", model5, color=True, bgcolor=True, seed=1)
    assert scroller[0][0] == ERASE_WRITE_ALTERNATE
    assert GE in _body(scroller)
    assert bytes([GE, 0x95]) in _body(scroller) or bytes([GE, 0x93]) in _body(scroller)


def test_plasma_repaints_with_modify_field_and_mono_does_not():
    color = intro_frames("2", None, color=True, bgcolor=True, seed=1)
    assert color[0][0] == ERASE_WRITE
    assert MF not in _unescape(color[0])
    assert all(MF in _unescape(frame) for frame in color[1:])
    # The pulse carries attributes only: the label is not rewritten.
    assert to_ebcdic("PLASMA") not in _unescape(color[1])
    assert bytes([XA_BACKGROUND]) in _unescape(color[1])

    mono = intro_frames("2", None, color=False, seed=1)
    assert MF not in _body(mono)
    assert to_ebcdic("PLASMA") in _unescape(mono[0])


def test_boot_wipes_into_the_greetings_window_and_the_finale_chains():
    boot = intro_frames("6", None, color=True, bgcolor=True, seed=1)
    body = _body(boot)
    assert to_ebcdic("IEA371I") in body
    assert to_ebcdic("GREETINGS FROM THE 3270") in body
    assert to_ebcdic("3270-SERVER") in body
    # The console is a Write; the wipe ends on an Erase/Write of the window.
    assert boot[0][0] == ERASE_WRITE
    assert sum(frame[0] == ERASE_WRITE for frame in boot) >= 2
    assert MF in body

    model2 = parse_terminal_type("IBM-3278-2")
    finale = intro_frames("7", model2, color=False, seed=1)
    assert all(frame[0] != ERASE_WRITE_ALTERNATE for frame in finale)
    assert sum(frame[0] == ERASE_WRITE for frame in finale) >= 4
    joined = _body(finale)
    assert to_ebcdic("FINALE") in joined or GE in joined
    assert to_ebcdic("GREETINGS FROM THE 3270") in joined
    assert to_ebcdic("PF3 EXITS") in joined
    assert len(finale) > len(intro_frames("1", model2, color=False, seed=1))

    model4 = parse_terminal_type("IBM-3279-4-E")
    big = intro_frames("7", model4, color=True, bgcolor=True, seed=4)
    assert any(frame[0] == ERASE_WRITE_ALTERNATE for frame in big)
    assert big == intro_frames("7", model4, color=True, bgcolor=True, seed=4)


def _no_frame_delay(monkeypatch):
    """Play the gallery with no timer. ``play_frames`` treats fps 0 as back to back."""
    monkeypatch.setattr(session, "TARGET_FPS", 0)


def test_demo_command_plays_and_pf3_returns_to_the_menu(monkeypatch):
    """DEMO is not a menu choice. An unknown option redisplays the gallery;
    option 1 plays, PF3 returns to the gallery, and PF3 leaves for the menu.
    Nothing is read between frames, and only the last frame unlocks."""
    _no_frame_delay(monkeypatch)
    gallery = load_panel("demo", fit_rows=24, fit_cols=80)
    addr = gallery.command_field.data_addr(gallery.width)
    transport = FakeTransport([
        _login(),
        (ENTER, {ISPF_OPTION_ADDR: "DEMO"}, 0),
        (ENTER, {addr: "NOPE"}, 0),
        (ENTER, {addr: "1"}, 0),
        (PF3, {}, 0),
        (PF3, {}, 0),
        (ENTER, {ISPF_OPTION_ADDR: "X"}, 0),
    ])
    session.run(transport, ctx=SessionContext())

    galleries = [i for i, rec in enumerate(transport.sent)
                 if to_ebcdic("DEMO Gallery") in rec]
    assert len(galleries) == 3
    assert to_ebcdic("INVALID OPTION") in transport.sent[galleries[1]]
    intro, last = galleries[1] + 1, galleries[2] - 1
    assert transport.sent[intro][0] == ERASE_WRITE
    assert all(not (transport.sent[i][1] & 0x02) for i in range(intro, last))
    assert transport.sent[last][1] & 0x02
    assert to_ebcdic("COPPER") in transport.sent[intro]
    assert to_ebcdic("IBMUSER") in transport.sent[galleries[2] + 1]
    assert transport.sent[-1][0] == ERASE_WRITE


def test_demo_on_model_4_plays_on_the_alternate_canvas(monkeypatch):
    _no_frame_delay(monkeypatch)
    model = parse_terminal_type("IBM-3279-4-E")
    gallery = load_panel("demo", fit_rows=model.alt_rows, fit_cols=model.alt_cols)
    assert gallery.alternate
    addr = gallery.command_field.data_addr(gallery.width)
    transport = FakeTransport([
        _login(),
        (ENTER, {ISPF_OPTION_ADDR: "DEMO"}, 0),
        (ENTER, {addr: "COPPER"}, 0),
        (PF3, {}, 0),
        (ENTER, {ISPF_OPTION_ADDR: "X"}, 0),
    ])
    session.run(transport, ctx=SessionContext(color=True, model=model))
    intro = next(rec for rec in transport.sent
                 if rec[0] == ERASE_WRITE_ALTERNATE and to_ebcdic("COPPER") in rec)
    assert bytes([SBA]) + encode_pack_addr(40, 0, 80) in _unescape(intro)
