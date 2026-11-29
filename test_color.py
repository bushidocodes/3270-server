"""Tests for 3270 extended colour / highlighting attributes.

Colour is opt-in per screen item and emitted only when a screen is rendered
with ``color=True`` (a colour-capable terminal). A mono render — and any item
without a colour — emits the classic Start Field (0x1D), so existing panels are
byte-for-byte unchanged. A colour render emits Start Field Extended (0x29)
carrying the basic field attribute plus colour/highlight pairs.
"""
import server
from dataclasses import replace

from ds3270 import SessionContext
from screen import (
    Screen, Text, Field, Color, Highlight, _role_colour,
    SF, SFE, SA, RA, XA_BASIC, XA_FOREGROUND, XA_BACKGROUND, XA_HIGHLIGHT,
)
from dtl import load_panel, load_dtl


def load_panel_src(src):
    """Parse a bare DTL panel body string into a Screen (test helper)."""
    return load_dtl(f"<panel>{src}</panel>")


def _render(item, color=False, bgcolor=False):
    buf = bytearray()
    item.render(buf, color=color, bgcolor=bgcolor)
    return bytes(buf)


# The 16 host colours, in attribute-value order (F0–FF). WHITE (F7) is
# neutral/white; TRUE_WHITE is FF.
_HOST_COLORS = (
    Color.NEUTRAL_BLACK, Color.BLUE, Color.RED, Color.PINK, Color.GREEN,
    Color.TURQUOISE, Color.YELLOW, Color.WHITE, Color.BLACK, Color.DEEP_BLUE,
    Color.ORANGE, Color.PURPLE, Color.PALE_GREEN, Color.PALE_TURQUOISE,
    Color.GRAY, Color.TRUE_WHITE,
)


# ── the screen model ─────────────────────────────────────────────────────────

def test_mono_text_uses_plain_sf():
    # No colour anywhere: classic SF, whether or not colour is enabled.
    plain = Text(1, 0, "HI")
    assert SFE not in _render(plain, color=False)
    assert SF in _render(plain, color=False)
    assert _render(plain, color=True) == _render(plain, color=False)


def test_colored_text_is_mono_on_mono_terminal():
    """A coloured item still renders identically to an uncoloured one when the
    terminal is mono — this is what keeps the bundled panels byte-identical."""
    colored = Text(1, 0, "HI", color=Color.TURQUOISE)
    plain = Text(1, 0, "HI")
    assert _render(colored, color=False) == _render(plain, color=False)


def test_colored_text_emits_sfe_pair():
    out = _render(Text(1, 0, "HI", color=Color.TURQUOISE), color=True)
    i = out.index(SFE)
    # SFE, count=2 (basic + foreground), C0 <fa>, 42 <turquoise>
    assert out[i + 1] == 2
    assert out[i + 2] == XA_BASIC
    assert out[i + 4] == XA_FOREGROUND
    assert out[i + 5] == Color.TURQUOISE.value


def test_intensify_is_extended_highlight_f8():
    assert Highlight.INTENSIFY.value == 0xF8
    # Blink, reverse, and underscore keep the values already on the wire.
    assert Highlight.BLINK.value == 0xF1
    assert Highlight.REVERSE.value == 0xF2
    assert Highlight.UNDERSCORE.value == 0xF4


def test_message_line_blinks_or_intensifies_on_a_colour_terminal():
    # A message line is an ordinary Text. Blink and intensify are extended
    # highlights: present on a colour render, absent on mono, so a mono
    # message line matches one with no highlight at all.
    plain = Text(2, 25, "INVALID OPTION")
    blink = Text(2, 25, "INVALID OPTION", highlight=Highlight.BLINK)
    intense = Text(2, 25, "INVALID OPTION", highlight=Highlight.INTENSIFY)
    assert bytes([XA_HIGHLIGHT, Highlight.BLINK.value]) in _render(blink, color=True)
    assert bytes([XA_HIGHLIGHT, Highlight.INTENSIFY.value]) in _render(intense, color=True)
    assert SFE not in _render(blink, color=False)
    assert _render(intense, color=False) == _render(plain, color=False)


def test_highlight_and_color_together_three_pairs():
    out = _render(Text(1, 0, "X", color=Color.RED, highlight=Highlight.REVERSE),
                  color=True)
    i = out.index(SFE)
    assert out[i + 1] == 3          # basic + foreground + highlight
    body = out[i + 2:i + 8]
    assert (XA_FOREGROUND, Color.RED.value) in list(zip(body[0::2], body[1::2]))
    assert (XA_HIGHLIGHT, Highlight.REVERSE.value) in list(zip(body[0::2], body[1::2]))


def test_host_palette_covers_all_sixteen_colors():
    assert [c.value for c in _HOST_COLORS] == list(range(0xF0, 0x100))
    # The seven base foregrounds keep the values panels already emit.
    assert Color.BLUE.value == 0xF1 and Color.WHITE.value == 0xF7
    assert Color.TRUE_WHITE.value == 0xFF
    assert Color.NEUTRAL_BLACK.value == 0xF0


def test_each_host_color_emits_as_foreground_and_background():
    for c in _HOST_COLORS:
        fg = _render(Text(1, 0, "X", color=c), color=True, bgcolor=True)
        assert bytes([XA_FOREGROUND, c.value]) in fg
        assert XA_BACKGROUND not in fg
        bg = _render(Text(1, 0, "X", background=c), color=True, bgcolor=True)
        i = bg.index(SFE)
        assert bg[i + 1] == 2                 # basic + background
        assert bytes([XA_BACKGROUND, c.value]) in bg
        # SA carries the same background on a character run.
        rich = _render(Text.rich(1, 0, [("X", None)], background=c),
                       color=True, bgcolor=True)
        assert bytes([SA, XA_BACKGROUND, c.value]) in rich


def test_background_and_foreground_share_one_sfe():
    out = _render(Text(1, 0, "X", color=Color.YELLOW, background=Color.BLUE),
                  color=True, bgcolor=True)
    i = out.index(SFE)
    assert out[i + 1] == 3                    # basic + foreground + background
    body = out[i + 2:i + 8]
    pairs = list(zip(body[0::2], body[1::2]))
    assert (XA_FOREGROUND, Color.YELLOW.value) in pairs
    assert (XA_BACKGROUND, Color.BLUE.value) in pairs
    assert XA_HIGHLIGHT not in body


def test_background_falls_back_to_reverse_without_support():
    """No Query-Reply background support: the fill is reverse video, and the
    background colour is the foreground. XA 0x45 is not sent."""
    out = _render(Text(1, 0, "X", color=Color.YELLOW, background=Color.BLUE),
                  color=True, bgcolor=False)
    assert XA_BACKGROUND not in out
    assert bytes([XA_FOREGROUND, Color.BLUE.value]) in out
    assert bytes([XA_FOREGROUND, Color.YELLOW.value]) not in out
    assert bytes([XA_HIGHLIGHT, Highlight.REVERSE.value]) in out


def test_background_fallback_on_sa_runs():
    rich = Text.rich(1, 0, [("AB", Color.YELLOW)], background=Color.ORANGE)
    out = _render(rich, color=True)
    assert XA_BACKGROUND not in out
    assert bytes([SA, XA_FOREGROUND, Color.ORANGE.value]) in out
    assert bytes([SA, XA_HIGHLIGHT, Highlight.REVERSE.value]) in out
    assert Color.YELLOW.value not in out


def test_phrase_background_is_an_sa_pair():
    rich = Text.rich(1, 0, [("no ", None), ("yes", None, None, Color.PURPLE)])
    out = _render(rich, color=True, bgcolor=True)
    assert bytes([SA, XA_BACKGROUND, Color.PURPLE.value]) in out
    # The background does not bleed past the phrase: it is reset.
    assert out.rindex(bytes([SA, XA_BACKGROUND, 0x00])) > out.rindex(
        bytes([SA, XA_BACKGROUND, Color.PURPLE.value]))


def test_space_fill_with_background_uses_ra_and_xa_45():
    out = _render(Text(1, 0, " " * 10, background=Color.RED),
                  color=True, bgcolor=True)
    assert RA in out
    assert bytes([XA_BACKGROUND, Color.RED.value]) in out


def test_background_is_ignored_on_a_mono_terminal():
    colored = Text(1, 0, "HI", color=Color.RED, background=Color.BLUE)
    plain = Text(1, 0, "HI")
    assert _render(colored, color=False) == _render(plain, color=False)
    assert _render(colored, color=False, bgcolor=True) == _render(plain, color=False)


def test_hidden_field_background_is_not_emitted():
    hidden = Field(1, 0, 8, name="p", hidden=True, background=Color.RED)
    assert SFE not in _render(hidden, color=True, bgcolor=True)


def test_screen_render_reads_background_support_from_the_model():
    item = Text(1, 0, "X", background=Color.GREEN)
    capable = replace(server.parse_terminal_type("IBM-3279-2-E"),
                      background_color=True)
    painted = Screen().add(item).render(
        session=SessionContext(color=True, model=capable))
    assert bytes([XA_BACKGROUND, Color.GREEN.value]) in painted
    plain = replace(server.parse_terminal_type("IBM-3279-2-E"),
                    background_color=False)
    fallback = Screen().add(item).render(
        session=SessionContext(color=True, model=plain))
    assert XA_BACKGROUND not in fallback
    assert bytes([XA_HIGHLIGHT, Highlight.REVERSE.value]) in fallback
    partial = Screen().render_partial(
        [item], session=SessionContext(color=True, model=capable))
    assert bytes([XA_BACKGROUND, Color.GREEN.value]) in partial


def test_default_color_does_not_force_sfe():
    # Color.DEFAULT means "no explicit colour" — should not emit SFE.
    assert SFE not in _render(Text(1, 0, "HI", color=Color.DEFAULT), color=True)


def test_field_color_and_hidden_never_colored():
    fld = Field(1, 0, 8, name="u", color=Color.WHITE)
    assert SFE in _render(fld, color=True)
    # A hidden (password) field keeps its non-display attribute, never coloured.
    hidden = Field(1, 0, 8, name="p", hidden=True, color=Color.WHITE)
    assert SFE not in _render(hidden, color=True)


def test_screen_render_threads_color_flag():
    scr = Screen().text(1, 0, "A").add(Text(2, 0, "B", color=Color.GREEN))
    assert SFE not in scr.render(color=False)
    assert SFE in scr.render(color=True)


# ── DTL COLOR attribute (a real DTL attribute on field elements) ─────────────

def test_dtl_dtafld_color_is_on_the_field_not_the_prompt():
    # DTL's COLOR on a <dtafld> colours the entry field; the caption/prompt is a
    # CUA element with its own (default) colour.
    s = load_panel_src(
        '<dtafld datavar="u" entwidth="8"'
        ' color="turq">Name ===></dtafld>')
    prompt = next(i for i in s.items if isinstance(i, Text))
    field = next(i for i in s.items if isinstance(i, Field))
    assert prompt.color is None
    assert field.color is Color.TURQUOISE
    assert SFE in s.render(color=True)
    assert SFE not in s.render(color=False)


def test_dtl_color_keywords():
    names = [("white", Color.WHITE), ("red", Color.RED), ("blue", Color.BLUE),
             ("green", Color.GREEN), ("pink", Color.PINK),
             ("yellow", Color.YELLOW), ("turq", Color.TURQUOISE),
             ("neutral", Color.NEUTRAL_BLACK), ("black", Color.BLACK),
             ("deepblue", Color.DEEP_BLUE), ("orange", Color.ORANGE),
             ("purple", Color.PURPLE), ("palegreen", Color.PALE_GREEN),
             ("paleturq", Color.PALE_TURQUOISE), ("gray", Color.GRAY),
             ("grey", Color.GRAY), ("truewhite", Color.TRUE_WHITE)]
    for kw, want in names:
        s = load_panel_src(
            f'<dtafld datavar="u" color="{kw}">X</dtafld>')
        field = next(i for i in s.items if isinstance(i, Field))
        assert field.color is want, kw


def test_dtl_bgcolor_on_the_same_tags_as_color():
    s = load_panel_src(
        '<dtafld datavar="u" color="yellow" bgcolor="blue">Name</dtafld>')
    field = next(i for i in s.items if isinstance(i, Field))
    assert field.color is Color.YELLOW
    assert field.background is Color.BLUE
    # Mono drops both extended colours, so a bgcolor does not change the bytes.
    plain = load_panel_src('<dtafld datavar="u" color="yellow">Name</dtafld>')
    assert s.render(color=False) == plain.render(color=False)
    painted = s.render(color=True, bgcolor=True)
    assert bytes([XA_BACKGROUND, Color.BLUE.value]) in painted
    assert bytes([XA_FOREGROUND, Color.YELLOW.value]) in painted

    choices = load_panel_src(
        '<selfld bgcolor="orange"><choice selchar="1">Alpha</choice></selfld>')
    texts = [i for i in choices.items if isinstance(i, Text)]
    assert texts and all(t.background is Color.ORANGE for t in texts)

    table = load_dtl(
        '<panel><lstfld>'
        '<lstcol datavar="v" usage="out" colwidth="6" bgcolor="purple">Val</lstcol>'
        '</lstfld></panel>', rows=[{"v": "HI"}])
    cell = next(i for i in table.items if isinstance(i, Text) and i.text.strip() == "HI")
    assert cell.background is Color.PURPLE

    note = load_panel_src('<note bgcolor="palegreen">Careful</note>')
    head = next(i for i in note.items if isinstance(i, Text) and i.text.startswith("Note:"))
    assert head.background is Color.PALE_GREEN


def test_dtl_bgcolor_percent_variable():
    s = load_dtl('<panel><dtafld datavar="u"'
                 ' bgcolor="%FILL">X</dtafld></panel>', FILL="truewhite")
    field = next(i for i in s.items if isinstance(i, Field))
    assert field.background is Color.TRUE_WHITE


def test_dtl_hp_bgcolor_is_a_run():
    s = load_panel_src('<info>see <hp bgcolor="deepblue">THIS</hp> now</info>')
    it = next(i for i in s.items if isinstance(i, Text) and i.runs)
    assert ("THIS", None, None, Color.DEEP_BLUE) in it.runs
    data = s.render(color=True, bgcolor=True)
    assert bytes([SA, XA_BACKGROUND, Color.DEEP_BLUE.value]) in data
    # Without background support the phrase falls back to reverse video.
    fallback = s.render(color=True)
    assert XA_BACKGROUND not in fallback
    assert bytes([XA_HIGHLIGHT, Highlight.REVERSE.value]) in fallback


def test_dtl_color_percent_variable():
    # COLOR=%VAR takes its value from a dialog variable (like &VAR substitution).
    s = load_dtl('<panel><dtafld datavar="u"'
                 ' color="%HILITEC">X</dtafld></panel>', HILITEC="red")
    field = next(i for i in s.items if isinstance(i, Field))
    assert field.color is Color.RED


def test_dtl_info_takes_cua_colour_not_explicit_color():
    # <info> is not COLOR-bearing: a stray color= is ignored. But on a colour
    # terminal it still renders in its CUA role colour (normal text → green),
    # never the explicit red.
    s = load_panel_src('<info color="red">HELLO</info>')
    data = s.render(color=True)
    assert bytes([XA_FOREGROUND, Color.GREEN.value]) in data     # CUA green applied
    assert bytes([XA_FOREGROUND, Color.RED.value]) not in data   # explicit red ignored
    assert SFE not in s.render(color=False)                      # mono unchanged


def test_whole_line_hp_is_cua_emphasis():
    # A whole-line <hp> (its entire content emphasised, e.g. a &SELMSG message or
    # a "Rules:" heading) is CUA emphasis: high intensity on mono AND white on a
    # colour terminal — the standard replacement for the old non-standard
    # intensity="high"/"highlighted".
    s = load_panel_src('<info><hp>OPTION NOT IMPLEMENTED</hp></info>')
    from screen import DisplayIntensity, Text
    it = next(i for i in s.items if isinstance(i, Text))
    assert it.intensity is DisplayIntensity.HIGH and it.role == "emphasis"
    assert bytes([XA_FOREGROUND, Color.WHITE.value]) in s.render(color=True)


def test_dtl_hilite_attribute():
    s = load_panel_src(
        '<dtafld datavar="u"'
        ' color="green" hilite="reverse">X</dtafld>')
    field = next(i for i in s.items if isinstance(i, Field))
    assert field.highlight is Highlight.REVERSE


def test_dtl_hilite_intense_and_intens_alias():
    # HILITE=INTENSE is extended highlight 0xF8. INTENS is the documented alias.
    # Neither changes the mono stream: no extended highlight is in play there.
    for name in ("intense", "INTENS", "Intense"):
        marked = load_panel_src(
            f'<dtafld datavar="u" hilite="{name}">X</dtafld>')
        field = next(i for i in marked.items if isinstance(i, Field))
        assert field.highlight is Highlight.INTENSIFY
        plain = load_panel_src('<dtafld datavar="u">X</dtafld>')
        assert marked.render(color=False) == plain.render(color=False)
        assert bytes([XA_HIGHLIGHT, 0xF8]) in marked.render(color=True)
        assert bytes([XA_HIGHLIGHT, 0xF8]) not in plain.render(color=True)

    phrase = load_panel_src('<info>go <hp hilite="intens">NOW</hp> on</info>')
    colour = phrase.render(color=True)
    assert bytes([SA, XA_HIGHLIGHT, Highlight.INTENSIFY.value]) in colour
    assert bytes([SA, XA_HIGHLIGHT, Highlight.INTENSIFY.value]) not in phrase.render(
        color=False)


def test_warning_line_blinks_attention_does_not():
    # <warning> is the alarm line DTL can paint. <attention> stays plain so
    # attention() (#412) can blink a session error without a second highlight.
    warning = load_dtl(
        '<panel width="50"><area><info><warning>Mind the gap.'
        '</info></area></panel>')
    line = next(t for t in warning.items if isinstance(t, Text)
                and t.text.startswith("Warning:"))
    assert line.highlight is Highlight.BLINK
    assert bytes([XA_HIGHLIGHT, Highlight.BLINK.value]) in warning.render(color=True)
    assert SFE not in warning.render(color=False)

    attention = load_dtl(
        '<panel width="50"><area><info><attention>Mind the gap.'
        '</info></area></panel>')
    ahead = next(t for t in attention.items if isinstance(t, Text)
                 and t.text.startswith("Attention:"))
    assert ahead.highlight is None


def test_dtl_selfld_colors_choices():
    s = load_panel_src(
        '<selfld color="turq">'
        '<choice selchar="1" name="A">Alpha</choice></selfld>')
    texts = [i for i in s.items if isinstance(i, Text)]
    assert texts and all(t.color is Color.TURQUOISE for t in texts)


def test_dtl_lstcol_colors_cells():
    s = load_dtl(
        '<panel><lstfld>'
        '<lstcol datavar="v" usage="out" colwidth="6" color="yellow">Val</lstcol>'
        '</lstfld></panel>', rows=[{"v": "HI"}])
    cell = next(i for i in s.items if isinstance(i, Text) and i.text.strip() == "HI")
    assert cell.color is Color.YELLOW


# ── logon panel end-to-end ───────────────────────────────────────────────────

def test_logon_panel_mono_vs_color():
    assert SFE not in load_panel("logon").render(color=False)
    assert SFE in load_panel("logon").render(color=True)


class _FakeSocket:
    def __init__(self):
        self.sent = bytearray()

    def sendall(self, data):
        self.sent += data


def test_send_tso_logon_colors_for_color_terminal():
    color_model = server.parse_terminal_type("IBM-3279-2")   # colour
    mono_model = server.parse_terminal_type("IBM-3278-2")    # mono

    sock = _FakeSocket()
    server.send_tso_logon(sock, model=color_model)
    assert SFE in sock.sent

    sock = _FakeSocket()
    server.send_tso_logon(sock, model=mono_model)
    assert SFE not in sock.sent


def test_logon_error_is_red_on_color_terminal():
    color_model = server.parse_terminal_type("IBM-3279-2")
    sock = _FakeSocket()
    server.send_tso_logon(sock, error_msg="IKJ56425I PASSWORD NOT CORRECT",
                          model=color_model)
    # The red error field renders as SFE ... 42 F2 (foreground red).
    assert bytes([XA_FOREGROUND, Color.RED.value]) in sock.sent


# ── CUA element-role colouring (matches real z/OS ISPF) ──────────────────────

def test_cua_menu_colours_match_zos():
    """The ISPF menu is coloured by CUA element role, matching a real z/OS
    Primary Option Menu: white selection numbers, turquoise entry field, green
    prompt/choice-text/text, blue separator rules."""
    s = load_panel("ispf", ZUSER="IBMUSER ", ZTIME="13:45")
    by_role = {}
    for it in s.items:
        r = getattr(it, "role", None)
        if r and r not in by_role:
            by_role[r] = _role_colour(it.color, it.role)
    assert by_role["prompt"] is Color.GREEN
    assert by_role["field"] is Color.TURQUOISE
    assert by_role["num"] is Color.WHITE          # the selection number/letter
    assert by_role["desc"] is Color.GREEN         # keyword+description choice text
    assert by_role["text"] is Color.GREEN
    assert by_role["rule"] is Color.BLUE


def test_ispf_menu_mono_is_byte_identical_colour_adds_sfe():
    s = load_panel("ispf", ZUSER="IBMUSER ", ZTIME="13:45")
    assert SFE not in s.render(color=False)   # mono: unchanged, no extended attrs
    assert SFE in s.render(color=True)         # colour terminal: CUA colours emit SFE


def test_explicit_color_overrides_cua_role():
    # A logon entry field carries an explicit COLOR=WHITE, overriding the field
    # role's turquoise default.
    s = load_panel("logon")
    field = next(i for i in s.items if isinstance(i, Field) and i.name == "userid")
    assert field.role == "field"
    assert _role_colour(field.color, field.role) is Color.WHITE   # explicit wins
