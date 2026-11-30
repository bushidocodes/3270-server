"""Demoscene gallery frame generation (#424, #430, #431).

The intros are pure functions of the terminal, the colour flags, and a seed.
The same seed is the same bytes. A colour terminal with background support
gets XA 0x45; a mono terminal gets the motion in characters and no extended
colour. Model 4/5 open on Erase/Write Alternate. The session tests open the
gallery as option 13 then 5. The frame timer is a fake. A transport with
``poll_input`` loops an intro until PF3; ``DEMO_PLAY_ONCE`` and a transport
without it play one cycle.
"""
import session
from demo import (
    INTROS,
    TARGET_FPS,
    _bubble_row,
    _fish_col,
    _flag_cell,
    _flag_geom,
    _flag_shift,
    _flyer_pos,
    _shooting_star,
    _stripe_index,
    _warp_point,
    _window_lit,
    intro_frames,
    resolve_intro,
)
from ds3270 import SessionContext, encode_pack_addr, to_ebcdic
from dtl import load_panel
from screen import (
    ERASE_WRITE,
    ERASE_WRITE_ALTERNATE,
    GE,
    MF,
    SA,
    SBA,
    SFE,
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


_SAVERS = (
    ("8", "TOASTERS"),
    ("9", "FISH"),
    ("10", "NIGHT"),
    ("11", "WARP"),
    ("12", "FLAG"),
    ("13", "MESSAGES"),
)


def test_after_dark_entries_are_on_the_gallery():
    """Options 8-13 are the screensaver set, and the menu still fits model 2."""
    screen = load_panel("demo", fit_rows=24, fit_cols=80)
    assert [key for key, _name, _title in INTROS] == list(screen.selections)
    for key, name in _SAVERS:
        assert screen.selections[key].upper() == name
        assert resolve_intro(name.lower()) == key
        assert resolve_intro(key) == key
    text = " ".join(getattr(item, "text", "") or "" for item in screen.items)
    assert "After Dark" in text
    assert "Toasters" in text and "Flag" in text
    assert max(item.row for item in screen.items) < screen.depth


def test_after_dark_frames_degrade_and_stay_in_budget():
    """Mono model 2 has no extended colour. Model 4/5 use the alternate canvas.

    A colour frame stays under 16 KB, including the 27x132 flag.
    """
    mono_model = parse_terminal_type("IBM-3278-2")
    model4 = parse_terminal_type("IBM-3279-4-E")
    model5 = parse_terminal_type("IBM-3279-5-E")
    for key, label in _SAVERS:
        frames = intro_frames(key, mono_model, color=False, seed=1)
        assert frames == intro_frames(key, mono_model, color=False, seed=1)
        assert frames != intro_frames(key, mono_model, color=False, seed=2)
        assert any(frame != frames[0] for frame in frames[1:])
        assert frames[0][0] == ERASE_WRITE
        assert all(frame[0] != ERASE_WRITE_ALTERNATE for frame in frames)
        body = _body(frames)
        assert SA not in body and MF not in body and SFE not in body
        assert to_ebcdic(label) in body
        assert bytes([SBA]) + encode_pack_addr(40, 0, 80) not in body
        for frame in frames:
            _bare_iac(frame)
        wide = intro_frames(key, model4, color=True, bgcolor=True, seed=1)
        assert wide[0][0] == ERASE_WRITE_ALTERNATE
        big = intro_frames(key, model5, color=True, bgcolor=True, seed=1)
        assert big[0][0] == ERASE_WRITE_ALTERNATE
        assert all(len(frame) < 16 * 1024 for frame in wide)
        assert all(len(frame) < 16 * 1024 for frame in big)


def test_toasters_drift_down_left_and_the_toast_is_an_apl_block():
    assert _flyer_pos(40, 10, 1, 0, 80, 24, 6, 4) == (34, 6)
    assert _flyer_pos(40, 10, 1, 1, 80, 24, 6, 4) == (33, 7)
    slow = _flyer_pos(40, 10, 1, 5, 80, 24, 6, 4)
    fast = _flyer_pos(40, 10, 3, 5, 80, 24, 6, 4)
    assert fast[0] < slow[0] and fast[1] > slow[1]
    color = intro_frames("8", None, color=True, bgcolor=True, seed=1)
    first = _unescape(color[0])
    assert bytes([GE, 0x95]) in first
    assert SFE in first
    assert to_ebcdic("TOASTERS") in first
    mono = _unescape(intro_frames("8", None, color=False, seed=1)[0])
    assert bytes([GE, 0x95]) in mono
    assert SFE not in mono and SA not in mono


def test_fish_swim_both_ways_and_bubbles_rise():
    assert _fish_col(10, 1, 2, 1, 80, 3) - _fish_col(10, 1, 2, 0, 80, 3) == 2
    assert _fish_col(20, -1, 1, 1, 80, 4) - _fish_col(20, -1, 1, 0, 80, 4) == -1
    assert _bubble_row(1, 1, 24, 1) == _bubble_row(1, 0, 24, 1) - 1
    assert min(_bubble_row(1, t, 24, 1) for t in range(30)) == 1
    body = _body(intro_frames("9", None, color=True, bgcolor=True, seed=1))
    assert bytes([XA_BACKGROUND, Color.BLUE.value]) in body
    assert to_ebcdic("FISH") in body
    assert to_ebcdic("><>") in body


def test_night_windows_twinkle_and_a_star_shoots():
    assert {_window_lit(2, 4, t, 1) for t in range(15)} == {True, False}
    first = _shooting_star(0, 0, 80, 24)
    second = _shooting_star(1, 0, 80, 24)
    assert first and second
    assert second[0][1] > first[0][1] and second[0][0] > first[0][0]
    assert _shooting_star(8, 0, 80, 24) == []
    body = _body(intro_frames("10", None, color=True, bgcolor=True, seed=1))
    assert bytes([XA_BACKGROUND, Color.YELLOW.value]) in body
    assert bytes([XA_BACKGROUND, Color.DEEP_BLUE.value]) in body
    assert to_ebcdic("NIGHT") in body


def test_warp_stars_stream_out_from_the_centre():
    far = _warp_point(0.4, -0.25, 0.9, 80, 24)
    near = _warp_point(0.4, -0.25, 0.25, 80, 24)
    assert abs(near[0] - 40) > abs(far[0] - 40)
    assert abs(near[1] - 12) > abs(far[1] - 12)
    frames = intro_frames("11", None, color=True, bgcolor=True, seed=1)
    assert to_ebcdic("WARP") in _body(frames)
    assert to_ebcdic("*") in _unescape(frames[0])


def test_flag_has_thirteen_stripes_a_starry_canton_and_a_ripple():
    for rows, cols in ((24, 80), (43, 80), (27, 132)):
        top, _left, height, _width, canton_h, _canton_w, stripe_h = _flag_geom(rows, cols)
        assert top == 1
        ids = [_stripe_index(fy, height) for fy in range(height)]
        assert set(ids) == set(range(13))
        assert ids == sorted(ids)
        assert canton_h == (height * 7) // 13
        assert stripe_h == max(1, height // 13)
        bands = []
        for stripe in ids:
            if not bands or bands[-1] != stripe:
                bands.append(stripe)
        assert bands == list(range(13))

    rows, cols, count, seed = 24, 80, 32, 1
    top, _left, height, _width, _canton_h, canton_w, _stripe_h = _flag_geom(rows, cols)
    found = False
    for t in range(count):
        for col in range(canton_w + 1, cols, 4):
            if _flag_shift(col, t, rows, cols, seed=seed, count=count) != 0:
                continue
            kinds = []
            for row in range(top, top + height):
                kind, _crest, _ch = _flag_cell(
                    col, row, t, rows, cols, seed=seed, count=count)
                if not kinds or kinds[-1] != kind:
                    kinds.append(kind)
            assert kinds == ["red", "white"] * 6 + ["red"], kinds
            found = True
            break
        if found:
            break
    assert found

    stars = []
    for row in range(rows):
        for col in range(cols):
            kind, _crest, ch = _flag_cell(
                col, row, 0, rows, cols, seed=seed, count=count)
            if kind == "star":
                assert ch == "*"
                assert col < canton_w
                stars.append((col, row))
    assert len(stars) >= 10

    changed = False
    for t in range(1, count):
        for row in range(top, top + height):
            for col in range(canton_w + 1, cols, 4):
                a = _flag_cell(col, row, 0, rows, cols, seed=seed, count=count)[0]
                b = _flag_cell(col, row, t, rows, cols, seed=seed, count=count)[0]
                if a != b and {a, b} <= {"red", "white"}:
                    changed = True
                    break
            if changed:
                break
        if changed:
            break
    assert changed

    body = _body(intro_frames("12", None, color=True, bgcolor=True, seed=1))
    for hue in (Color.RED, Color.WHITE, Color.DEEP_BLUE, Color.ORANGE, Color.BLUE):
        assert bytes([XA_BACKGROUND, hue.value]) in body, hue
    assert to_ebcdic("FLAG") in body and to_ebcdic("*") in body
    mono = _body(intro_frames("12", None, color=False, seed=1))
    assert SA not in mono
    assert to_ebcdic("#") in mono and to_ebcdic("=") in mono and to_ebcdic("*") in mono


def test_messages_marquee_scrolls():
    frames = intro_frames("13", None, color=True, bgcolor=False, seed=1)
    body = _body(frames)
    assert to_ebcdic("MESSAGES") in body
    assert to_ebcdic("THE SCREEN IS RESTING") in body
    assert to_ebcdic("PF3 WAKES THE GALLERY") in body
    assert SA in _unescape(frames[0])
    assert frames[0] != frames[1]
    mono = intro_frames("13", None, color=False, seed=1)
    assert SA not in _body(mono)
    assert to_ebcdic("THIRTEEN STRIPES") in _body(mono)


def test_saver_plays_and_clear_or_disconnect_leaves_cleanly(monkeypatch):
    """A keyword plays one cycle. Clear and PA1 return; a disconnect does not."""
    _no_frame_delay(monkeypatch)
    _addr, replies = _gallery_path("FLAG")
    transport = FakeTransport(replies + [
        (PF3, {}, 0), (PF3, {}, 0), (ENTER, {ISPF_OPTION_ADDR: "X"}, 0),
    ])
    session.run(transport, ctx=SessionContext())
    galleries = [i for i, rec in enumerate(transport.sent)
                 if to_ebcdic("DEMO Gallery") in rec]
    assert len(galleries) >= 2
    assert to_ebcdic("After Dark") in transport.sent[galleries[0]]
    assert to_ebcdic("FLAG") in transport.sent[galleries[0] + 1]
    assert to_ebcdic("z/OS User Applications") in transport.sent[galleries[1] + 1]

    for aid in (0x6D, 0x6C):  # Clear, PA1
        _addr, replies = _gallery_path("8")
        transport = _PollingTransport(
            replies + [(PF3, {}, 0), (PF3, {}, 0),
                       (ENTER, {ISPF_OPTION_ADDR: "X"}, 0)],
            ["quiet", "quiet", (aid, {}, 0)])
        session.run(transport, ctx=SessionContext())
        galleries = [i for i, rec in enumerate(transport.sent)
                     if to_ebcdic("DEMO Gallery") in rec]
        intro = transport.sent[galleries[0] + 1:galleries[1]]
        assert len(intro) == 3
        assert to_ebcdic("TOASTERS") in intro[0]
        assert to_ebcdic("z/OS User Applications") in transport.sent[galleries[1] + 1]

    _addr, replies = _gallery_path("12")
    transport = _PollingTransport(replies, ["quiet", None])
    session.run(transport, ctx=SessionContext())
    galleries = [i for i, rec in enumerate(transport.sent)
                 if to_ebcdic("DEMO Gallery") in rec]
    assert len(galleries) == 1
    assert to_ebcdic("FLAG") in transport.sent[galleries[0] + 1]
