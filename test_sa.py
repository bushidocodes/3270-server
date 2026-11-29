"""Tests for character-level Set Attribute (SA, 0x28).

A field's colour/highlight normally comes from its field start (SF/SFE) and
applies to the whole field. An SA order sets a character attribute mid-field, so
one field can carry mixed colour — an emphasised keyword inside a line of text —
without being split into separate fields. SA is emitted only on a colour render;
a mono render just concatenates the text, so it stays byte-for-byte unchanged.
"""
from ds3270 import to_ebcdic
from screen import (
    Screen, Text, Color, Highlight, Line, charset_run,
    SA, SFE, SF, GE, XA_FOREGROUND, XA_HIGHLIGHT,
)
from structured_fields import CS_APL, CS_BASE, XA_CHARSET


def _render(item, color=False):
    buf = bytearray()
    item.render(buf, color=color)
    return bytes(buf)


# ── the rich-text model ──────────────────────────────────────────────────────

def test_rich_builds_text_from_runs():
    t = Text.rich(1, 0, [("Press ", None), ("ENTER", Color.RED), (" now", None)])
    assert t.text == "Press ENTER now"
    assert t.runs == [("Press ", None, None), ("ENTER", Color.RED, None),
                      (" now", None, None)]


def test_rich_mono_is_byte_identical_to_plain():
    runs = [("Enter ", None), ("X", Color.WHITE), (" or ", None),
            ("PF3", Color.WHITE), (" to exit", None)]
    rich = Text.rich(1, 1, runs, role="inst")
    plain = Text(1, 1, "Enter X or PF3 to exit", role="inst")
    # No SA on a mono terminal — the whole point of keeping panels unchanged.
    assert SA not in _render(rich, color=False)
    assert _render(rich, color=False) == _render(plain, color=False)


# ── the colour render ────────────────────────────────────────────────────────

def test_rich_colour_emits_sa_per_run():
    rich = Text.rich(1, 0, [("A", Color.GREEN), ("B", Color.RED)])
    out = _render(rich, color=True)
    assert SA in out
    # Each run sets its own foreground with an SA order.
    assert bytes([SA, XA_FOREGROUND, Color.GREEN.value]) in out
    assert bytes([SA, XA_FOREGROUND, Color.RED.value]) in out


def test_plain_run_falls_back_to_the_field_base_colour():
    # A run with color=None re-asserts the field's base (role) colour, so text
    # returns to normal after an emphasised phrase — here the base is GREEN
    # (role "text"), the emphasis RED.
    rich = Text.rich(1, 0, [("x", None), ("Y", Color.RED), ("z", None)], role="text")
    out = _render(rich, color=True)
    green = Color.GREEN.value
    # The two plain runs both emit SA foreground = base green; the middle is red.
    assert out.count(bytes([SA, XA_FOREGROUND, green])) == 2
    assert bytes([SA, XA_FOREGROUND, Color.RED.value]) in out


def test_rich_highlight_run():
    rich = Text.rich(1, 0, [("hi", Color.TURQUOISE, Highlight.REVERSE)])
    out = _render(rich, color=True)
    assert bytes([SA, XA_HIGHLIGHT, Highlight.REVERSE.value]) in out
    assert bytes([SA, XA_FOREGROUND, Color.TURQUOISE.value]) in out


def test_rich_field_still_starts_with_sfe_base():
    # The field still opens with SF/SFE for its base attribute; SA refines it.
    rich = Text.rich(2, 5, [("a", Color.RED)], role="text")
    out = _render(rich, color=True)
    assert SFE in out            # base attribute for the field (role colour)
    assert out.index(SFE) < out.index(SA)   # field start precedes the runs


def test_rich_screen_render_threads_color():
    scr = Screen().add(Text.rich(1, 0, [("a", Color.RED), ("b", None)]))
    assert SA not in scr.render(color=False)
    assert SA in scr.render(color=True)


# ── the trailing reset (#345) ────────────────────────────────────────────────
# SA sets the current character attribute for every character stored after it
# in the whole write — SBA/SF/SFE do not clear it — so a rich field whose last
# run left a non-default attribute must reset it to 0x00 ("use the field
# attribute") or its colour bleeds into every item rendered after it.

def test_rich_resets_fg_after_last_coloured_run():
    rich = Text.rich(3, 2, [("Note:", Color.GREEN), (" body", None)], role="text")
    out = _render(rich, color=True)
    # The field's runs end green (base role colour), so the field must close
    # with an SA foreground reset — and it must come after the last run's SA.
    reset = bytes([SA, XA_FOREGROUND, 0x00])
    assert reset in out
    assert out.rindex(reset) > out.rindex(bytes([SA, XA_FOREGROUND, Color.GREEN.value]))


def test_rich_resets_highlight_after_last_highlighted_run():
    rich = Text.rich(1, 0, [("hi", Color.TURQUOISE, Highlight.REVERSE)])
    out = _render(rich, color=True)
    assert out.endswith(bytes([SA, XA_FOREGROUND, 0x00, SA, XA_HIGHLIGHT, 0x00]))


def test_rich_skips_redundant_reset_when_last_run_is_default():
    # The last run already emitted SA fg/hl 0x00 (no colour, no base), so a
    # trailing reset would be redundant — none is emitted.
    rich = Text.rich(1, 0, [("X", Color.RED), (" plain", None)])
    out = _render(rich, color=True)
    assert out.count(bytes([SA, XA_FOREGROUND, 0x00])) == 1
    assert out.count(bytes([SA, XA_HIGHLIGHT, 0x00])) == 2


def test_charset_run_selects_apl_and_resets():
    # A line-drawing segment is SA 0x43 F1, the raw APL codes, then SA 0x43 00.
    # No GE byte per cell. The reset is inside the field, before the text that
    # follows, so the APL set does not bleed (#345).
    rule = bytes([Line.HORIZONTAL.value, Line.TOP_LEFT.value])
    rich = Text.rich(1, 0, [charset_run(rule), ("Z", Color.RED)])
    out = _render(rich, color=True)
    select = bytes([SA, XA_CHARSET, CS_APL])
    reset = bytes([SA, XA_CHARSET, CS_BASE])
    assert select == bytes([0x28, 0x43, 0xF1])
    assert reset == bytes([0x28, 0x43, 0x00])
    assert select in out and reset in out
    segment = out[out.index(select) + len(select):out.index(reset)]
    assert segment == rule
    assert GE not in segment
    assert out.index(reset) < out.index(to_ebcdic("Z"))
    assert select not in out[out.index(reset) + len(reset):]
    # Mono has no character-set SA.
    assert bytes([SA, XA_CHARSET]) not in _render(rich, color=False)


def test_charset_run_does_not_bleed_into_the_next_field():
    rule = Text.rich(1, 1, [charset_run(bytes([Line.HORIZONTAL.value] * 3))])
    nxt = Text(2, 1, "NEXT", color=Color.GREEN)
    out = Screen().add(rule).add(nxt).render(color=True)
    select = bytes([SA, XA_CHARSET, CS_APL])
    reset = bytes([SA, XA_CHARSET, CS_BASE])
    assert out.rindex(select) < out.rindex(reset)
    assert select not in out[out.rindex(reset) + len(reset):]
    assert out.rindex(reset) < out.rindex(to_ebcdic("NEXT"))


def test_following_field_keeps_its_own_colour():
    # A coloured note heading followed by the panel title: the title's SFE
    # carries white and no green SA survives past the note's field (#345).
    scr = (Screen()
           .add(Text.rich(3, 2, [("Note:", Color.GREEN), (" body", None)], role="text"))
           .add(Text(1, 30, "PANEL TITLE", role="title")))
    out = scr.render(color=True)
    title_sfe = out.index(bytes([SFE, 0x02, 0xC0]), out.index(b"\x28"))
    # Between the rich field's last SA and the title's field start the
    # foreground was reset, so the title's characters take the field attribute.
    assert bytes([SA, XA_FOREGROUND, 0x00]) in out[:title_sfe]
    last_sa_fg = out.rindex(bytes([SA, XA_FOREGROUND]))
    assert out[last_sa_fg + 2] == 0x00
    # And the title field itself still asserts its own (white) colour.
    assert bytes([XA_FOREGROUND, Color.WHITE.value]) in out[title_sfe:]
