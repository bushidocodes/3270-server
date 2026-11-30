"""Demoscene gallery frame generation (#424, #430).

The intros are pure functions of the terminal, the colour flags, and a seed.
The same seed is the same bytes. A colour terminal with background support
gets XA 0x45; a mono terminal gets the motion in characters and no extended
colour. Model 4/5 open on Erase/Write Alternate. The session tests open the
gallery as option 13 then 5. The frame timer is a fake. A transport with
``poll_input`` loops an intro until PF3; ``DEMO_PLAY_ONCE`` and a transport
without it play one cycle.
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
    # An address byte can be 0x45 on its own. The attribute is the SA pair.
    assert bytes([SA, XA_BACKGROUND]) not in body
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
    wide_raw = _unescape(wide[0])
    assert wide[0][0] == ERASE_WRITE_ALTERNATE
    # One wrapping field paints the 43x80 canvas. EBCDIC space is 0x40, and
    # a 24-row paint cannot hold this many of them, so row 40 is on the glass.
    assert wide_raw.count(0x40) > 2500

    model5 = parse_terminal_type("IBM-3279-5-E")
    scroller = intro_frames("4", model5, color=True, bgcolor=True, seed=1)
    assert scroller[0][0] == ERASE_WRITE_ALTERNATE
    assert GE in _body(scroller)
    assert bytes([GE, 0x95]) in _body(scroller) or bytes([GE, 0x93]) in _body(scroller)


def test_plasma_fills_every_cell_with_one_sa_field():
    """Colour plasma is one field of Set Attribute backgrounds, not a column grid.

    A field start every few columns is a dark gap. One SF at (0, 0) and an SA
    background on each run fills the screen, and the next frame is a new paint
    (the label rides along) rather than Modify Field.
    """
    color = intro_frames("2", None, color=True, bgcolor=True, seed=1)
    first = _unescape(color[0])
    assert color[0][0] == ERASE_WRITE
    assert MF not in first and MF not in _unescape(color[1])
    assert first.count(bytes([0x1D])) == 1  # a single Start Field
    assert SA in first and bytes([XA_BACKGROUND]) in first
    assert SA in _unescape(color[1]) and bytes([XA_BACKGROUND]) in _unescape(color[1])
    assert to_ebcdic("PLASMA") in first
    assert color[0] != color[1]
    assert all(len(frame) < 20000 for frame in color)

    mono = intro_frames("2", None, color=False, seed=1)
    assert MF not in _body(mono) and SA not in _body(mono)
    assert to_ebcdic("PLASMA") in _unescape(mono[0])

    model5 = parse_terminal_type("IBM-3279-5-E")
    wide = intro_frames("2", model5, color=True, bgcolor=True, seed=1)
    assert all(len(frame) < 20000 for frame in wide)
    assert _unescape(wide[0]).count(bytes([0x1D])) == 1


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


def _zuser_addr():
    screen = load_panel("zuser", SELMSG="")
    return screen.command_field.data_addr(screen.width)


def test_gallery_is_zuser_option_5_and_pf3_returns_there(monkeypatch):
    """Option 13 opens z/OS User Applications; option 5 opens the gallery.

    An unknown option redisplays the gallery. Option 1 plays one cycle (this
    transport cannot poll), PF3 returns to the gallery, and PF3 from there
    returns to z/OS User Applications. Nothing is read between frames, and
    only the last frame unlocks.
    """
    _no_frame_delay(monkeypatch)
    gallery = load_panel("demo", fit_rows=24, fit_cols=80)
    addr = gallery.command_field.data_addr(gallery.width)
    zaddr = _zuser_addr()
    transport = FakeTransport([
        _login(),
        (ENTER, {ISPF_OPTION_ADDR: "13"}, 0),
        (ENTER, {zaddr: "5"}, 0),
        (ENTER, {addr: "NOPE"}, 0),
        (ENTER, {addr: "1"}, 0),
        (PF3, {}, 0),
        (PF3, {}, 0),
        (PF3, {}, 0),
        (ENTER, {ISPF_OPTION_ADDR: "X"}, 0),
    ])
    session.run(transport, ctx=SessionContext())

    galleries = [i for i, rec in enumerate(transport.sent)
                 if to_ebcdic("DEMO Gallery") in rec]
    assert len(galleries) == 3
    assert to_ebcdic("z/OS User Applications") in transport.sent[galleries[0] - 1]
    assert to_ebcdic("INVALID OPTION") in transport.sent[galleries[1]]
    intro, last = galleries[1] + 1, galleries[2] - 1
    assert transport.sent[intro][0] == ERASE_WRITE
    assert all(not (transport.sent[i][1] & 0x02) for i in range(intro, last))
    assert transport.sent[last][1] & 0x02
    assert to_ebcdic("COPPER") in transport.sent[intro]
    assert to_ebcdic("z/OS User Applications") in transport.sent[galleries[2] + 1]
    assert to_ebcdic("IBMUSER") in transport.sent[galleries[2] + 2]
    assert transport.sent[-1][0] == ERASE_WRITE


def test_demo_on_model_4_plays_on_the_alternate_canvas(monkeypatch):
    _no_frame_delay(monkeypatch)
    model = parse_terminal_type("IBM-3279-4-E")
    gallery = load_panel("demo", fit_rows=model.alt_rows, fit_cols=model.alt_cols)
    assert gallery.alternate
    addr = gallery.command_field.data_addr(gallery.width)
    transport = FakeTransport([
        _login(),
        (ENTER, {ISPF_OPTION_ADDR: "13"}, 0),
        (ENTER, {_zuser_addr(): "5"}, 0),
        (ENTER, {addr: "COPPER"}, 0),
        (PF3, {}, 0),
        (PF3, {}, 0),
        (PF3, {}, 0),
        (ENTER, {ISPF_OPTION_ADDR: "X"}, 0),
    ])
    session.run(transport, ctx=SessionContext(color=True, model=model))
    intro = next(rec for rec in transport.sent
                 if rec[0] == ERASE_WRITE_ALTERNATE and to_ebcdic("COPPER") in rec)
    assert _unescape(intro).count(0x40) > 2500


class _PollingTransport(FakeTransport):
    """A scripted transport that also answers ``poll_input``.

    ``polls`` are ``"quiet"``, ``None`` (disconnect), or an ``(aid, fields,
    cursor)`` tuple. ``read_input`` still walks ``replies``.
    """

    def __init__(self, replies, polls):
        super().__init__(replies)
        self._polls = list(polls)
        self.polls = 0

    def poll_input(self):
        self.polls += 1
        item = self._polls.pop(0)
        if item == "quiet":
            return ("quiet",)
        if item is None:
            return ("eof",)
        aid, fields, cursor = item
        return ("input", aid, fields, cursor)


def _gallery_path(option="1"):
    gallery = load_panel("demo", fit_rows=24, fit_cols=80)
    addr = gallery.command_field.data_addr(gallery.width)
    return addr, [
        _login(),
        (ENTER, {ISPF_OPTION_ADDR: "13"}, 0),
        (ENTER, {_zuser_addr(): "5"}, 0),
        (ENTER, {addr: option}, 0),
    ]


def test_intro_loops_past_one_cycle_until_pf3(monkeypatch):
    """With poll_input, copper restarts (a second Erase/Write) before PF3."""
    _no_frame_delay(monkeypatch)
    addr, replies = _gallery_path("1")
    n = len(intro_frames("1", None, color=False, seed=1))
    # One full cycle, then three frames of the next, and PF3 on the poll
    # after that. The keyboard is restored on every frame.
    transport = _PollingTransport(
        replies + [(PF3, {}, 0), (PF3, {}, 0), (ENTER, {ISPF_OPTION_ADDR: "X"}, 0)],
        ["quiet"] * (n + 3) + [(PF3, {}, 0)])
    session.run(transport, ctx=SessionContext())

    galleries = [i for i, rec in enumerate(transport.sent)
                 if to_ebcdic("DEMO Gallery") in rec]
    assert len(galleries) >= 2
    intro = transport.sent[galleries[0] + 1:galleries[1]]
    assert len(intro) == n + 4
    assert intro[0][0] == ERASE_WRITE and intro[n][0] == ERASE_WRITE
    assert all(rec[1] & 0x02 for rec in intro)
    assert to_ebcdic("COPPER") in intro[0] and to_ebcdic("COPPER") in intro[n]
    assert to_ebcdic("z/OS User Applications") in transport.sent[galleries[1] + 1]
    assert addr  # the gallery field was the one we typed into


def test_play_once_does_not_poll_and_locks_until_the_last_frame(monkeypatch):
    _no_frame_delay(monkeypatch)
    monkeypatch.setenv("DEMO_PLAY_ONCE", "1")
    _addr, replies = _gallery_path("1")
    n = len(intro_frames("1", None, color=False, seed=1))

    class _Boom(_PollingTransport):
        def poll_input(self):
            raise AssertionError("play-once must not poll")

    transport = _Boom(replies + [
        (PF3, {}, 0), (PF3, {}, 0), (ENTER, {ISPF_OPTION_ADDR: "X"}, 0),
    ], [])
    session.run(transport, ctx=SessionContext())
    galleries = [i for i, rec in enumerate(transport.sent)
                 if to_ebcdic("DEMO Gallery") in rec]
    intro = transport.sent[galleries[0] + 1:galleries[1]]
    assert len(intro) == n
    assert all(not (rec[1] & 0x02) for rec in intro[:-1])
    assert intro[-1][1] & 0x02


def test_clear_or_pa_or_disconnect_ends_the_intro(monkeypatch):
    """Clear and PA1 return to the gallery. A disconnect does not redraw it."""
    _no_frame_delay(monkeypatch)
    for aid in (0x6D, 0x6C):  # Clear, PA1
        _addr, replies = _gallery_path("1")
        transport = _PollingTransport(
            replies + [(PF3, {}, 0), (PF3, {}, 0),
                       (ENTER, {ISPF_OPTION_ADDR: "X"}, 0)],
            ["quiet", "quiet", (aid, {}, 0)])
        session.run(transport, ctx=SessionContext())
        galleries = [i for i, rec in enumerate(transport.sent)
                     if to_ebcdic("DEMO Gallery") in rec]
        intro = transport.sent[galleries[0] + 1:galleries[1]]
        # Two quiet polls, then the AID is noticed on the frame after that.
        assert len(intro) == 3
        assert to_ebcdic("z/OS User Applications") in transport.sent[galleries[1] + 1]

    _addr, replies = _gallery_path("1")
    transport = _PollingTransport(replies, ["quiet", None])
    session.run(transport, ctx=SessionContext())
    galleries = [i for i, rec in enumerate(transport.sent)
                 if to_ebcdic("DEMO Gallery") in rec]
    assert len(galleries) == 1
    assert to_ebcdic("COPPER") in transport.sent[galleries[0] + 1]
