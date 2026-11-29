"""Data-driven 3270 screen model.

This module turns a screen from an *imperative pile of byte-emitting calls*
(see the original ``send_tso_logon`` / ``send_ispf_menu`` in :mod:`server`)
into *data*: a :class:`Screen` is an ordered list of :class:`Text` and
:class:`Field` items that knows how to render itself to a 3270 data stream and
how to map a client response back to named fields.

It is deliberately built on the existing, tested low-level primitives in
:mod:`ds3270` (``encode_pack_addr``, ``field_attribute``,
``write_control_character``) so behaviour — and the exact bytes on the wire —
match the hand-written screens exactly. The declarative DTL front-end
(:mod:`dtl`) targets this model rather than emitting bytes directly.
"""

import re
from dataclasses import dataclass, field as _dc_field
from enum import Enum
from typing import List, Optional, Dict, Tuple

from ds3270 import (
    MAX_ADDRESSABLE_CELLS,
    DisplayIntensity,
    FieldType,
    IAC,
    EOR,
    SBA,
    SF,
    SA,
    MF,
    IC,
    SessionContext,
    encode_pack_addr,
    field_attribute,
    iac_escape,
    sba_modify_field,
    write_control_character,
    to_ebcdic,
)
from structured_fields import CS_APL, CS_BASE, select_char_set


def _display(text: str, code_page: str = None) -> bytes:
    """Encode display text to EBCDIC, replacing any character the session's code
    page can't encode with its substitute (``?``) rather than raising. Rendering a
    panel must degrade a stray non-cp037 character, not crash the whole session —
    a real host does the same (the browse path already does; see #150). All
    cp037-safe text (every bundled panel) encodes identically to strict mode, so
    this changes no bytes. ``code_page`` is the explicit session code page
    (:class:`ds3270.SessionContext`, #352); ``None`` falls back to the ambient
    thread-local shim."""
    return to_ebcdic(text, code_page, errors="replace")


ERASE_WRITE = 0xF5
# ERASE/WRITE ALTERNATE selects the terminal's *alternate* (model-specific)
# presentation space instead of the 24x80 default — 32x80 (model 3), 43x80
# (model 4), or 27x132 (model 5). A Screen renders with this when ``alternate``
# is set (see Screen.render); buffer addresses then use the screen's real width.
ERASE_WRITE_ALTERNATE = 0x7E
# Plain Write: unlike ERASE/WRITE it does *not* clear the presentation space, so
# only the addressed positions are changed and everything else — including what
# the user has typed — stays put. Used by Screen.render_partial to patch a
# message line without repainting the panel (see the ISPF menu redisplay).
WRITE = 0xF1

# Start Field Extended: like SF (0x1D), but the attribute is expressed as a
# count followed by that many (type, value) pairs, so a field can carry colour
# and highlighting in addition to the basic 3270 field attribute. Only sent to
# terminals that negotiated the extended data stream; a mono terminal always
# gets plain SF, so its data stream is byte-for-byte unchanged.
SFE = 0x29
# Set Attribute (ds3270.SA): sets one character attribute (a type/value pair) that
# applies to the characters that follow it, *within* the current field — so a
# single field can carry mixed colour/highlight (e.g. an emphasised keyword in a
# line of text) without being split into separate fields. Only emitted on a colour
# render; a mono render just concatenates the text, so it stays byte-for-byte
# unchanged.
XA_BASIC = 0xC0        # pair type: the all-character / basic field attribute
XA_HIGHLIGHT = 0x41    # pair type: extended highlighting
XA_FOREGROUND = 0x42   # pair type: foreground colour
XA_BACKGROUND = 0x45   # pair type: background colour (x3270 4.5+; ignored before)
XA_OUTLINING = 0xC2    # pair type: field outlining (the four box lines)
# Repeat to Address: fill the buffer from the current position up to a stop
# address with one repeated character — 4 bytes for any run length, versus one
# byte per character. Used for rule lines / fills (see Text.render). The rendered
# result is identical; only the wire stream is shorter.
RA = 0x3C
# Erase Unprotected to Address: null every *unprotected* position from the
# current position to a stop address, leaving protected text intact — the native
# "clear the input fields" order (see Screen.render_erase_input).
EUA = 0x12
# Graphic Escape: the next single byte is taken from the terminal's alternate
# graphic character set (the 3270 line-drawing / APL glyphs) instead of the base
# EBCDIC code page. Used to draw box/rule glyphs (see GraphicText and the Line
# set). Also valid as the repeat character of an RA order (see _emit_ra ``ge``).
GE = 0x08
# A run of the same character at least this long is worth compacting into an RA
# order (RA is 4 bytes, so it wins for runs of 5+).
_RA_MIN_RUN = 5


class Color(Enum):
    """3270 extended colours (attribute types 0x42 foreground and 0x45 background).

    ``F1``–``F7`` are the seven base colours (``WHITE`` is neutral/white, the
    usual default foreground). ``F0`` and ``F8``–``FF`` complete the 16-color
    host palette: neutral/black, black, deep blue, orange, purple, pale green,
    pale turquoise, gray, and true white (``0xFF``).
    """
    DEFAULT = 0x00
    NEUTRAL_BLACK = 0xF0
    BLUE = 0xF1
    RED = 0xF2
    PINK = 0xF3
    GREEN = 0xF4
    TURQUOISE = 0xF5
    YELLOW = 0xF6
    WHITE = 0xF7
    BLACK = 0xF8
    DEEP_BLUE = 0xF9
    ORANGE = 0xFA
    PURPLE = 0xFB
    PALE_GREEN = 0xFC
    PALE_TURQUOISE = 0xFD
    GRAY = 0xFE
    TRUE_WHITE = 0xFF


class Highlight(Enum):
    """3270 extended highlighting (attribute type 0x41).

    ``INTENSIFY`` (``0xF8``) is the extended highlight DTL spells
    ``HILITE=INTENSE``. It is not the basic field intensity (HIGH / LOW / NON).
    """
    DEFAULT = 0x00
    BLINK = 0xF1
    REVERSE = 0xF2
    UNDERSCORE = 0xF4
    INTENSIFY = 0xF8


class Outline(Enum):
    """3270 field outlining (attribute type 0xC2): a bitmask of the four box
    lines. DTL OUTLINE=L|R|O|U|BOX maps L→left, R→right, O→over (top),
    U→under (bottom), BOX→all four."""
    NONE = 0x00
    UNDER = 0x01
    RIGHT = 0x02
    OVER = 0x04
    LEFT = 0x08
    BOX = 0x0F


class Line(Enum):
    """3270 line-drawing glyphs from the Graphic Escape (GE) character set.

    Each value is a code point in the terminal's alternate graphic set; emitted as
    ``GE`` (0x08) + code (see :class:`GraphicText`), the terminal draws the box
    glyph. The code points — and the Unicode box-drawing characters an emulator
    renders/reads them back as — are from x3270's ``apl2uc[]`` table
    (``Common/unicode.c``); e.g. code 0xA2 reads back as U+2500 '─'.
    """
    HORIZONTAL   = 0xA2   # ─ U+2500  light horizontal
    VERTICAL     = 0x85   # │ U+2502  light vertical
    TOP_LEFT     = 0xC5   # ┌ U+250C  down and right
    TOP_RIGHT    = 0xD5   # ┐ U+2510  down and left
    BOTTOM_LEFT  = 0xC4   # └ U+2514  up and right
    BOTTOM_RIGHT = 0xD4   # ┘ U+2518  up and left
    TEE_RIGHT    = 0xC6   # ├ U+251C  vertical and right
    TEE_LEFT     = 0xD6   # ┤ U+2524  vertical and left
    TEE_DOWN     = 0xD7   # ┬ U+252C  down and horizontal
    TEE_UP       = 0xC7   # ┴ U+2534  up and horizontal
    CROSS        = 0xD3   # ┼ U+253C  vertical and horizontal


# CUA element role → default z/OS ISPF colour. An item carries a role (from the
# DTL element it came from); on a colour terminal an item with no explicit colour
# renders in its role's colour, matching real ISPF (white title, green
# prompts/text, turquoise option keywords + column headings, white option numbers,
# blue separator rules). Applied only when rendering in colour, so mono is
# byte-for-byte unchanged.
_CUA_COLORS = {
    "title":   Color.WHITE,      # panel title (centred heading)
    "rule":    Color.BLUE,       # separator / fill lines
    "inst":    Color.WHITE,      # top/panel instructions
    "emphasis": Color.WHITE,     # an emphasised line/phrase (<hp>) — high intensity
    "text":    Color.GREEN,      # normal text, field/status labels
    "prompt":  Color.GREEN,      # field prompt ("Option ===>")
    "field":   Color.TURQUOISE,  # unprotected entry field
    "num":     Color.WHITE,      # point-and-shoot choice number
    "name":    Color.TURQUOISE,  # choice keyword / name
    "desc":    Color.GREEN,      # choice description
    "heading": Color.TURQUOISE,  # list column heading
    "cell":    Color.TURQUOISE,  # list data cell
    "unavail": Color.BLUE,       # an unavailable (non-selectable) menu choice
}


def _role_colour(color: Optional[Color], role: Optional[str]) -> Optional[Color]:
    """The effective colour for an item: its explicit colour, else its CUA role's
    default colour, else None."""
    return color if color is not None else _CUA_COLORS.get(role)


def _resolve_background(color, highlight, background, bgcolor: bool):
    """Return ``(color, highlight, background)`` to actually emit.

    A terminal that advertised background colour gets ``XA_BACKGROUND`` (0x45).
    Any other colour terminal gets the fill the old way: reverse video, with
    the background colour as the foreground, which paints the cell on an
    emulator that ignores 0x45 (x3270 before 4.5, or a Query Reply without the
    background-color self-defining parameter). ``Color.DEFAULT`` and ``None``
    mean "no background". The caller passes ``background=None`` on a mono
    render, so this never changes a mono stream.
    """
    if background is None or background == Color.DEFAULT:
        return color, highlight, None
    if bgcolor:
        return color, highlight, background
    return background, Highlight.REVERSE, None


def _emit_field_start(buf: bytearray, fa: int,
                      color: Optional[Color], highlight: Optional[Highlight],
                      outline: "Optional[Outline]" = None, *,
                      background: Optional[Color] = None, bgcolor: bool = False) -> None:
    """Emit a field start into ``buf``.

    With no extended attributes this is the classic ``SF`` + attribute byte —
    byte-for-byte what the mono panels have always produced. With a colour,
    background, highlight and/or outlining it is an ``SFE`` carrying the basic
    field attribute (type 0xC0) plus one pair per extended attribute.
    """
    color, highlight, background = _resolve_background(
        color, highlight, background, bgcolor)
    pairs = []
    if color is not None and color != Color.DEFAULT:
        pairs.append((XA_FOREGROUND, color.value))
    if background is not None:
        pairs.append((XA_BACKGROUND, background.value))
    if highlight is not None and highlight != Highlight.DEFAULT:
        pairs.append((XA_HIGHLIGHT, highlight.value))
    if outline is not None and outline != Outline.NONE:
        pairs.append((XA_OUTLINING, outline.value))
    if not pairs:
        buf.append(SF)
        buf.append(fa)
        return
    buf.append(SFE)
    buf.append(1 + len(pairs))   # pair count includes the basic-attribute pair
    buf.append(XA_BASIC)
    buf.append(fa)
    for xa_type, xa_value in pairs:
        buf.append(xa_type)
        buf.append(xa_value)


def _mf_pairs(fa, color, highlight, background, outline, bgcolor: bool):
    """Type/value pairs for a Modify Field order.

    Same omission rules as :func:`_emit_field_start`: ``Color.DEFAULT``,
    ``Highlight.DEFAULT``, and ``Outline.NONE`` are left out, and a background
    is XA 0x45 only when ``bgcolor`` is set (otherwise the reverse-video
    fallback). ``fa``, when given, is the basic field attribute (type 0xC0).
    An empty result is rejected — MF with no pairs is not a valid order.
    """
    color, highlight, background = _resolve_background(
        color, highlight, background, bgcolor)
    pairs = []
    if fa is not None:
        pairs.append((XA_BASIC, fa))
    if color is not None and color != Color.DEFAULT:
        pairs.append((XA_FOREGROUND, color.value))
    if background is not None:
        pairs.append((XA_BACKGROUND, background.value))
    if highlight is not None and highlight != Highlight.DEFAULT:
        pairs.append((XA_HIGHLIGHT, highlight.value))
    if outline is not None and outline != Outline.NONE:
        pairs.append((XA_OUTLINING, outline.value))
    if not pairs:
        raise ValueError("Modify Field requires at least one attribute pair")
    return pairs


def emit_modify_field(buf: bytearray, row: int, col: int, cols: int = 80, *,
                      fa=None, color=None, highlight=None, background=None,
                      outline=None, bgcolor: bool = False) -> None:
    """Append ``SBA`` + ``MF`` for the field-attribute cell at ``(row, col)``.

    The order carries the field attribute and the extended pairs that are
    actually set. No data bytes are written, so a partial Write or a frame
    built from this leaves the field's text in place. A 0xFF colour (true
    white) is escaped when the finished record is framed.
    """
    buf.extend(sba_modify_field(
        row, col,
        _mf_pairs(fa, color, highlight, background, outline, bgcolor),
        cols,
    ))


def charset_run(codes, *, color=None, highlight=None, background=None,
                lcid=CS_APL):
    """One :meth:`Text.rich` run drawn from character set ``lcid``.

    ``codes`` is a :class:`Line` code point or a ``bytes`` of them (the APL /
    line-drawing set, CP310). On a colour render the run is
    ``28 43 <lcid>`` + those bytes + ``28 43 00``, so the set does not bleed
    into the next run or the next field. A mono render emits no SA. The
    default ``lcid`` is :data:`structured_fields.CS_APL` (``0xF1``).
    """
    if isinstance(codes, int):
        raw = bytes([codes & 0xFF])
    else:
        raw = bytes(codes)
    return (raw.decode("latin-1"), color, highlight, background, lcid & 0xFF)


def _emit_attr_runs(buf: bytearray, runs, base_color: Optional[Color],
                    base_highlight: Optional[Highlight],
                    code_page: str = None, *,
                    base_background: Optional[Color] = None,
                    bgcolor: bool = False) -> None:
    """Emit a field's text as a sequence of attribute runs, each preceded by
    ``SA`` orders setting the foreground colour and highlight for the characters
    that follow. A run whose colour/highlight is ``None`` falls back to the
    field's base attribute, so a plain run re-asserts the base — that is how the
    text returns to normal after an emphasised phrase. A 4th element, when
    present, is that run's background; otherwise the field's background is used.
    A 5th element is a character-set LCID (:func:`charset_run`): the run's
    bytes are taken from that set, then the base set is restored.

    An SA order sets the *current character attribute* for every character
    stored after it in the whole write — SBA/SF/SFE do not clear it — so after
    the last run each attribute that was left non-default is reset to 0x00
    ("use the field attribute"), as ISPF does. Otherwise the last run's colour
    would bleed into every item rendered after this one (#345). A character
    set is reset to the base set (``0x00``) before the next run for the same
    reason. Background is emitted only when one is set, so a run list with no
    background stays byte-for-byte the foreground/highlight stream.
    """
    last_fg = last_hl = last_bg = 0x00
    saw_bg = False
    for run in runs:
        text, run_color = run[0], run[1]
        run_highlight = run[2] if len(run) > 2 else None
        run_background = run[3] if len(run) > 3 else None
        color = run_color if run_color is not None else base_color
        highlight = run_highlight if run_highlight is not None else base_highlight
        background = run_background if run_background is not None else base_background
        color, highlight, background = _resolve_background(
            color, highlight, background, bgcolor)
        last_fg = color.value if color not in (None, Color.DEFAULT) else 0x00
        last_hl = highlight.value if highlight not in (None, Highlight.DEFAULT) else 0x00
        last_bg = background.value if background is not None else 0x00
        buf.append(SA)
        buf.append(XA_FOREGROUND)
        buf.append(last_fg)
        buf.append(SA)
        buf.append(XA_HIGHLIGHT)
        buf.append(last_hl)
        # Re-assert (or clear) the background so a coloured phrase does not
        # leave the previous run's fill in place. Skipped entirely when no run
        # has a background, which keeps the SA stream unchanged (#345).
        if background is not None or saw_bg:
            saw_bg = True
            buf.append(SA)
            buf.append(XA_BACKGROUND)
            buf.append(last_bg)
        # A line-drawing run selects the APL set for its raw code points, then
        # restores the base set before the next character (#411, #345).
        charset = run[4] if len(run) > 4 and run[4] is not None else None
        if charset:
            buf.extend(select_char_set(charset))
            buf.extend(text.encode("latin-1"))
            buf.extend(select_char_set(CS_BASE))
        else:
            buf.extend(_display(text, code_page))
    if last_fg != 0x00:
        buf.append(SA)
        buf.append(XA_FOREGROUND)
        buf.append(0x00)
    if last_hl != 0x00:
        buf.append(SA)
        buf.append(XA_HIGHLIGHT)
        buf.append(0x00)
    if last_bg != 0x00:
        buf.append(SA)
        buf.append(XA_BACKGROUND)
        buf.append(0x00)


# A valid symbol name (DTL <checki type="name">): a letter or one of @ # $,
# then up to 7 more of those or digits — the ISPF/TSO name rule.
_NAME_FIRST = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz@#$")
_NAME_REST = _NAME_FIRST | set("0123456789")

# One MVS data-set-name qualifier: 1-8 chars, first alphabetic or national
# (@ # $), the rest alphanumeric or national or hyphen — the standard rule.
_DSN_QUALIFIER = r"[A-Za-z@#$][A-Za-z0-9@#$-]{0,7}"
# A fully-qualified data set name: dot-joined qualifiers (total length capped at
# 44 by the caller). An optional trailing (MEMBER) is allowed for the F variants.
_DSNAME_RE = re.compile(rf"{_DSN_QUALIFIER}(?:\.{_DSN_QUALIFIER})*", re.ASCII)
_DSN_MEMBER_RE = re.compile(rf"{_DSN_QUALIFIER}", re.ASCII)


def _dsname_ok(value: str, member: bool = False, member_required: bool = False) -> bool:
    """Whether ``value`` is a valid MVS data set name (DTL ``<checki type=dsname>``
    and its F/M variants). A dot-joined run of 1-8-char qualifiers, ≤44 chars.
    ``member`` allows an optional ``(MEMBER)`` suffix; ``member_required`` demands
    one. Calendar/catalog existence is not checked — only the name's syntax."""
    v = value.strip()
    if not v:
        return False
    mem = None
    if v.endswith(")") and "(" in v:
        v, _, rest = v.partition("(")
        mem = rest[:-1]
        if not member:
            return False
    elif member_required:
        return False
    if len(v) > 44 or not _DSNAME_RE.fullmatch(v):
        return False
    if mem is not None and (len(mem) > 8 or not _DSN_MEMBER_RE.fullmatch(mem)):
        return False
    return True


def _ipaddr4_ok(value: str) -> bool:
    """Whether ``value`` is a dotted-quad IPv4 address (DTL ``<checki
    type=ipaddr4>``): four 0-255 octets separated by dots."""
    parts = value.strip().split(".")
    if len(parts) != 4:
        return False
    for p in parts:
        if not (p.isdigit() and 0 <= int(p) <= 255):
            return False
    return True


def _pict_match(value: str, mask: str) -> bool:
    """Whether ``value`` matches a DTL ``<checki type=pict>`` picture ``mask``:
    the value's length must equal the mask's, and each character must satisfy its
    mask code — ``A`` alphabetic, ``9``/``#`` numeric, ``C``/``N`` alphanumeric,
    ``X`` any character; any other mask character is a literal that must match
    exactly (the common ISPF picture codes)."""
    if len(value) != len(mask):
        return False
    for ch, m in zip(value, mask):
        mu = m.upper()
        if mu == "A":
            ok = ch.isascii() and ch.isalpha()
        elif mu in ("9", "#"):
            ok = ch.isdigit()
        elif mu in ("C", "N"):
            ok = ch.isascii() and ch.isalnum()
        elif mu == "X":
            ok = True
        else:
            ok = ch == m
        if not ok:
            return False
    return True


def _check_failure(check: dict, value: str):
    """Return message substitutions if ``value`` fails ``check``, else ``None``.

    Mirrors a DTL ``<checki>``: ``range`` requires a number within [min, max];
    ``values`` requires membership in a fixed set (or, when ``negate``, absence
    from it); ``alpha`` requires all letters; ``name`` requires a valid symbol
    name. ``<varclass>`` TYPE forms add ``maxlen`` (character length cap),
    ``maxdigits`` (integer digit cap), ``decimal`` (fixed-point precision) and
    ``pattern`` (a date/time format the value must match). The returned dict
    feeds the check's ``checkmsg`` (e.g. ``{"VALUE": .., "MIN": .., "MAX": ..}``).
    """
    if check["type"] == "range":
        try:
            n = int(value)
        except ValueError:
            n = None
        if n is None or not (check["min"] <= n <= check["max"]):
            return {"VALUE": value, "MIN": check["min"], "MAX": check["max"]}
        return None
    if check["type"] == "values":
        present = value.upper() in check["values"]
        failed = present if check.get("negate") else not present
        return {"VALUE": value} if failed else None
    if check["type"] == "xlati":                       # <xlatl>/<xlati> translate
        v = value.upper() if check.get("upper") else value
        return None if v in check["values"] else {"VALUE": value}
    if check["type"] == "alpha":
        return None if (value.isascii() and value.isalpha()) else {"VALUE": value}
    if check["type"] == "name":
        ok = (1 <= len(value) <= 8 and value[0] in _NAME_FIRST
              and all(c in _NAME_REST for c in value))
        return None if ok else {"VALUE": value}
    if check["type"] == "num":                        # <checki type=num>: all digits
        v = value.strip().lstrip("+-")
        return None if (v and v.isdigit()) else {"VALUE": value}
    if check["type"] == "hex":                        # <checki type=hex>
        v = value.strip()
        return None if (v and all(c in "0123456789abcdefABCDEF" for c in v)) \
            else {"VALUE": value}
    if check["type"] == "len":                        # <checki type=len parm1=op parm2=n>
        cmp = {"EQ": lambda a, b: a == b, "NE": lambda a, b: a != b,
               "LT": lambda a, b: a < b, "GT": lambda a, b: a > b,
               "LE": lambda a, b: a <= b, "GE": lambda a, b: a >= b}.get(
                   check.get("op", "EQ"), lambda a, b: a == b)
        return None if cmp(len(value), check["len"]) \
            else {"VALUE": value, "LEN": check["len"]}
    if check["type"] == "pict":                       # <checki type=pict parm2=mask>
        return None if _pict_match(value, check["mask"]) else {"VALUE": value}
    if check["type"] == "bit":                        # <checki type=bit>: 0/1 only
        v = value.strip()
        return None if (v and all(c in "01" for c in v)) else {"VALUE": value}
    if check["type"] == "ipaddr4":                    # <checki type=ipaddr4>
        return None if _ipaddr4_ok(value) else {"VALUE": value}
    if check["type"] == "dsname":                     # <checki type=dsname[...]>
        ok = _dsname_ok(value, member=check.get("member", False),
                        member_required=check.get("member_required", False))
        return None if ok else {"VALUE": value}
    if check["type"] == "maxlen":                     # <varclass type='char N'>
        if len(value) > check["max"]:
            return {"VALUE": value, "MAX": check["max"]}
        return None
    if check["type"] == "maxdigits":                  # <varclass type='numeric N'>
        if sum(c.isdigit() for c in value) > check["max"]:
            return {"VALUE": value, "MAX": check["max"]}
        return None
    if check["type"] == "decimal":        # <varclass type='numeric total frac'>
        # A fixed-point number: optional sign, integer digits, an optional
        # fractional part. Fail if it isn't numeric, or if it carries more total
        # or fractional digits than the class allows.
        m = re.fullmatch(r"[-+]?(\d*)(?:\.(\d+))?", value)
        if not m or not (m.group(1) or m.group(2)):
            return {"VALUE": value, "MAX": check["total"], "FRAC": check["frac"]}
        int_digits = m.group(1) or ""
        frac_digits = m.group(2) or ""
        if (len(frac_digits) > check["frac"]
                or len(int_digits) + len(frac_digits) > check["total"]):
            return {"VALUE": value, "MAX": check["total"], "FRAC": check["frac"]}
        return None
    if check["type"] == "pattern":        # <varclass> date/time class format
        return None if re.fullmatch(check["regex"], value) else {"VALUE": value}
    return None  # unknown check type: treat as passing


def _emit_sba(buf: bytearray, row: int, col: int, cols: int = 80) -> None:
    buf.append(SBA)
    buf.extend(encode_pack_addr(row, col, cols))


def _frame_record(buf: bytearray) -> bytes:
    """IAC-escape a 3270 body and terminate it with a single IAC EOR (#402).

    A 0xFF in the body is Telnet IAC. Left raw, the client treats it as a
    command and drops or mis-frames the record. The terminator itself stays one
    IAC EOR — escaping it would turn the end of the record into a data byte.
    WSF and TN3270E headers escape on their own send paths and must not be
    passed through here again.
    """
    return iac_escape(bytes(buf)) + bytes([IAC, EOR])


# Commands whose second byte is a Write Control Character. Keyboard restore
# lives in that byte (bit 0x02); patching it never touches an IAC (a WCC is
# 0x40–0x4F), so it is safe on an already-escaped record.
_WCC_COMMANDS = frozenset({WRITE, ERASE_WRITE, ERASE_WRITE_ALTERNATE})
_WCC_KEYBOARD_RESTORE = 0x02


def with_keyboard_restore(record: bytes, restore: bool) -> bytes:
    """Return ``record`` with the WCC keyboard-restore bit set or cleared.

    Intermediate animation frames pass ``restore=False`` so the terminal keeps
    the keyboard locked; the last frame passes True. A record that does not
    start with a WCC-bearing command is returned unchanged.
    """
    if len(record) < 2 or record[0] not in _WCC_COMMANDS:
        return record
    wcc = record[1]
    if restore:
        wcc |= _WCC_KEYBOARD_RESTORE
    else:
        wcc &= ~_WCC_KEYBOARD_RESTORE
    if wcc == record[1]:
        return record
    return bytes((record[0], wcc)) + record[2:]


def _wrap_buffer_pos(row: int, col: int, cols: int, rows: int) -> Tuple[int, int]:
    """Fold ``(row, col)`` into the circular presentation space.

    The cell after the bottom-right cell is address 0, not ``cols*rows``. A field
    whose data ends on that last cell would otherwise emit its terminator SBA at
    linear address ``cols*rows`` (1920 on a 24x80 screen), which real terminals
    reject as "SBA address 1920 > maximum 1919" and then drop the session. The
    same wrap applies to a cursor parked on the first data cell when the field
    attribute itself occupies the last cell. Positions already inside the buffer
    are returned unchanged, so every other field encodes the same bytes.
    """
    addr = row * cols + col
    size = cols * rows
    if size > 0 and addr >= size:
        addr %= size
        return divmod(addr, cols)
    return row, col


def _emit_ra(buf: bytearray, stop: int, char_byte: int,
             cols: int = 80, rows: int = 24, ge: bool = False) -> None:
    """Repeat ``char_byte`` from the current buffer position up to (not
    including) the linear ``stop`` address.

    The 3270 buffer is circular, so a run that fills through the very last cell
    stops at address 0, not one past the end: ``stop`` is taken modulo the buffer
    size. Without this a full-width rule on the bottom row would encode a stop
    address of ``cols*rows`` (e.g. 1920 on a 24x80 screen), which real terminals
    reject as "RA address 1920 > maximum 1919".

    When ``ge`` is set the repeat character is drawn from the graphic (line-drawing)
    set: a ``GE`` byte is inserted before it, exactly where the RA order expects it
    (``RA`` addr ``GE`` char), so a full-width line-drawing rule is one 6-byte order.
    """
    stop %= cols * rows
    buf.append(RA)
    buf.extend(encode_pack_addr(stop // cols, stop % cols, cols))
    if ge:
        buf.append(GE)
    buf.append(char_byte)


@dataclass
class Text:
    """Protected, non-editable text positioned at ``(row, col)``.

    Renders as ``SBA`` + ``SF`` + attribute + EBCDIC text — the same shape the
    old ``_normal`` / ``_high`` / ``_highlighted`` helpers produced.
    """

    row: int
    col: int
    text: str
    intensity: DisplayIntensity = DisplayIntensity.NORMAL
    color: Optional[Color] = None
    background: Optional[Color] = None
    highlight: Optional[Highlight] = None
    outline: Optional["Outline"] = None
    # CUA element role (e.g. "title", "num") → a default colour on colour
    # terminals. Not part of identity: two items that render alike are equal.
    role: Optional[str] = _dc_field(default=None, compare=False)
    # Optional character-level attribute runs: a list of
    # ``(text, color_or_None, highlight_or_None)`` that colour parts of this one
    # field independently via SA orders (see :meth:`rich`). ``None`` means a plain
    # field whose whole text uses the base attribute.
    runs: Optional[list] = None
    # Field-level help panel (DTL <lstcol help=...> on a display column): shown when
    # the cursor is on this cell and HELP is pressed. Metadata — not part of identity.
    help: Optional[str] = _dc_field(default=None, compare=False)
    # Selector-pen / Cursor Select detectable (#104): render the detectable
    # attribute so the cursor-select key can pick this protected text. ``designator``,
    # if set, is the leading designator character; setting it implies ``detectable``.
    # Both default off, so ordinary text is byte-for-byte unchanged.
    detectable: bool = False
    designator: Optional[str] = None

    def data_addr(self, cols: int) -> int:
        """Linear buffer address (``row*cols + col+1``) where this text's data
        starts on a ``cols``-wide screen (``Screen.width``); the field-attribute
        byte occupies ``col``."""
        return self.row * cols + (self.col + 1)

    @classmethod
    def rich(cls, row, col, runs, *, intensity=DisplayIntensity.NORMAL,
             role=None, color=None, highlight=None, background=None) -> "Text":
        """Build a single protected field whose text is coloured in segments.

        ``runs`` is a list of ``(text, color)``, ``(text, color, highlight)``,
        ``(text, color, highlight, background)`` or a :func:`charset_run`; a
        ``None`` colour/highlight uses the field's base attribute. The field's
        ``text`` is the concatenation, so on a mono terminal it renders exactly
        like a plain :class:`Text` of that string (no SA). A run background is
        kept only when set, so a phrase with no background stays a 3-tuple. A
        character set is kept as a 5th element.
        """
        norm = []
        parts = []
        for r in runs:
            text = r[0]
            if isinstance(text, (bytes, bytearray)):
                text = bytes(text).decode("latin-1")
            hilite = r[2] if len(r) > 2 else None
            bg = r[3] if len(r) > 3 else None
            charset = r[4] if len(r) > 4 else None
            if charset is not None:
                norm.append((text, r[1], hilite, bg, charset))
            elif bg is not None:
                norm.append((text, r[1], hilite, bg))
            else:
                norm.append((text, r[1], hilite))
            parts.append(text)
        return cls(row, col, "".join(parts), intensity=intensity,
                   role=role, color=color, highlight=highlight,
                   background=background, runs=norm)

    def render(self, buf: bytearray, color: bool = False, cols: int = 80,
               rows: int = 24, code_page: str = None, bgcolor: bool = False) -> None:
        _emit_sba(buf, self.row, self.col, cols)
        fa = field_attribute(display=self.intensity, protected=True,
                             detectable=self.detectable or self.designator is not None)
        base_color = _role_colour(self.color, self.role) if color else None
        base_highlight = self.highlight if color else None
        base_background = self.background if color else None
        _emit_field_start(buf, fa, base_color, base_highlight,
                          self.outline if color else None,
                          background=base_background, bgcolor=bgcolor)
        # A detectable text's leading designator character (the cursor-select
        # key reads it) precedes the text.
        text = (self.designator + self.text) if self.designator else self.text
        if self.runs is not None and color:
            _emit_attr_runs(buf, self.runs, base_color, base_highlight, code_page,
                            base_background=base_background, bgcolor=bgcolor)
        elif len(text) >= _RA_MIN_RUN and len(set(text)) == 1:
            # A long run of one character (a rule line / fill) — repeat it with a
            # single RA order instead of one byte per character. The field start
            # occupies self.col, so the run begins at self.col + 1.
            start = self.row * cols + self.col + 1
            _emit_ra(buf, start + len(text), _display(text[0], code_page)[0],
                     cols, rows)
        else:
            buf.extend(_display(text, code_page))


def _emit_graphic(buf: bytearray, row: int, col: int, codes: bytes,
                  cols: int = 80, rows: int = 24) -> None:
    """Emit a sequence of Graphic-Escape code points as a field's data.

    Each code is written as ``GE`` (0x08) + code so it is taken from the graphic
    (line-drawing) set rather than the EBCDIC code page. A run of one repeated code
    long enough to be worth it is compacted into a single GE'd ``RA`` order — the
    same rule-line compaction :class:`Text` applies — so a full-width border costs
    one order, not two bytes per cell. The field-attribute byte occupies
    ``(row, col)``, so the data begins at ``col + 1``.
    """
    pos = row * cols + col + 1
    i, n = 0, len(codes)
    while i < n:
        j = i
        while j < n and codes[j] == codes[i]:
            j += 1
        run = j - i
        if run >= _RA_MIN_RUN:
            _emit_ra(buf, pos + run, codes[i], cols, rows, ge=True)
        else:
            for _ in range(run):
                buf.append(GE)
                buf.append(codes[i])
        pos += run
        i = j


@dataclass
class GraphicText:
    """Protected line-drawing text from the Graphic Escape (GE) character set.

    ``codes`` is a ``bytes`` of GE code points (see :class:`Line`) — e.g.
    ``bytes([Line.HORIZONTAL.value]) * 78`` for a rule, or corner+run+corner for a
    box edge. Renders as a protected, non-editable field like :class:`Text`, but
    every glyph comes from the terminal's graphic set via a ``GE`` order (identical
    runs compact to a GE'd ``RA``). A colour/role emits ``SFE`` on a colour terminal
    and plain ``SF`` on mono, exactly like :class:`Text`.
    """

    row: int
    col: int
    codes: bytes
    intensity: DisplayIntensity = DisplayIntensity.NORMAL
    color: Optional[Color] = None
    background: Optional[Color] = None
    highlight: Optional[Highlight] = None
    role: Optional[str] = _dc_field(default=None, compare=False)

    @classmethod
    def rule(cls, row, col, width, line: Line = Line.HORIZONTAL, **kw) -> "GraphicText":
        """A rule ``width`` cells wide drawn from ``line`` (default light
        horizontal). The attribute byte occupies ``col``; the rule spans columns
        ``col+1 .. col+width``."""
        return cls(row, col, bytes([line.value]) * width, **kw)

    @classmethod
    def box_top(cls, row, col, width, **kw) -> "GraphicText":
        """The top edge of a box ``width`` cells wide: ┌ + horizontals + ┐."""
        inner = max(0, width - 2)
        return cls(row, col, bytes([Line.TOP_LEFT.value])
                   + bytes([Line.HORIZONTAL.value]) * inner
                   + bytes([Line.TOP_RIGHT.value]), **kw)

    @classmethod
    def box_bottom(cls, row, col, width, **kw) -> "GraphicText":
        """The bottom edge of a box ``width`` cells wide: └ + horizontals + ┘."""
        inner = max(0, width - 2)
        return cls(row, col, bytes([Line.BOTTOM_LEFT.value])
                   + bytes([Line.HORIZONTAL.value]) * inner
                   + bytes([Line.BOTTOM_RIGHT.value]), **kw)

    def render(self, buf: bytearray, color: bool = False, cols: int = 80,
               rows: int = 24, code_page: str = None, bgcolor: bool = False) -> None:
        # ``code_page`` is accepted for the uniform item-render call; every glyph
        # here comes from the graphic (GE) set, so no code page is involved.
        _emit_sba(buf, self.row, self.col, cols)
        fa = field_attribute(display=self.intensity, protected=True)
        base_color = _role_colour(self.color, self.role) if color else None
        base_highlight = self.highlight if color else None
        base_background = self.background if color else None
        _emit_field_start(buf, fa, base_color, base_highlight,
                          background=base_background, bgcolor=bgcolor)
        _emit_graphic(buf, self.row, self.col, self.codes, cols, rows)


@dataclass
class Field:
    """An unprotected input field whose modified contents the client sends back.

    ``col`` is the column of the field-attribute byte; the readable data begins
    at ``col + 1`` and spans ``length`` characters. A protected terminator field
    is emitted immediately after the data so the input cannot bleed into the
    rest of the screen — exactly as the hand-written panels did. When
    ``cursor`` is set, an ``IC`` order is placed at the data start. The buffer
    is circular, so a terminator or cursor past the last cell wraps around
    (the cell after the bottom-right cell is address 0).
    """

    row: int
    col: int
    length: int
    name: Optional[str] = None
    default: str = ""
    intensity: DisplayIntensity = DisplayIntensity.NORMAL
    numeric: bool = False
    hidden: bool = False  # non-display (e.g. password) — overrides intensity
    mdt: bool = True
    cursor: bool = False
    terminator: bool = True
    color: Optional[Color] = None
    background: Optional[Color] = None
    highlight: Optional[Highlight] = None
    outline: Optional["Outline"] = None
    # Fill character for the field width not covered by ``default`` — the DTL
    # <lstcol> PAD/PADC pad character (NULLS → "\x00", a literal char, …). None
    # keeps the conventional space fill, so a field without PAD is byte-identical.
    pad: Optional[str] = None
    # Selector-pen / Cursor Select detectable (#104): the field carries the
    # detectable attribute so the cursor-select key can pick it. ``designator``, if
    # set, is the field's leading designator character ("?"/">" = a deferred
    # selection field, " "/"&" = an immediate attention field) rendered as the first
    # data byte; setting it implies ``detectable``. A plain field (both defaults)
    # renders byte-for-byte as before.
    detectable: bool = False
    designator: Optional[str] = None
    role: Optional[str] = _dc_field(default=None, compare=False)
    # Field-level help panel (DTL <dtafld help=...>): shown when the cursor is on
    # this field and HELP is pressed. Metadata — not rendered, not part of identity.
    help: Optional[str] = _dc_field(default=None, compare=False)
    # DTL AUTOTAB=YES: the cursor should auto-advance to the next field when this
    # one fills. The 3270 data stream has no field-attribute bit for it (it is a
    # client-side autotab behaviour), so it is carried as metadata only — not
    # rendered, not part of field identity.
    autotab: bool = _dc_field(default=False, compare=False)
    # Table (<lstfld>) input-cell identity: the model-row index this cell belongs
    # to. Every input cell in a given column shares the column's DATAVAR (``name``),
    # so the row index is what distinguishes one displayed row from the next when
    # the modified cells are read back (see Screen.read_table_rows). None on a plain
    # (non-table) field. Metadata — not rendered, not part of field identity.
    row_index: Optional[int] = _dc_field(default=None, compare=False)
    # DTL <lstcol CAPS=ON>: the column is uppercase-input. ISPF generates CAPS(ON)
    # in the panel )ATTR and folds the field to uppercase; this display server folds
    # the typed value to uppercase on read-back (Screen.read_table_rows). Metadata —
    # not rendered, not part of field identity.
    caps: bool = _dc_field(default=False, compare=False)
    # DTL <lstcol REQUIRED=YES MSG=id>: this input cell must be non-blank on a
    # modified row. ISPF compiles it to VER(var, NONBLANK, MSG=id) in the panel
    # )PROC; this server validates it on read-back (Screen.table_required_errors),
    # surfacing ``msg`` when a required cell is left blank. Metadata — not rendered,
    # not part of field identity.
    required: bool = _dc_field(default=False, compare=False)
    msg: Optional[str] = _dc_field(default=None, compare=False)
    # DTL <cmdarea CMDLOC=DEFAULT|ASIS>: where the command line sits. "asis" keeps
    # the coded position; "default" is the ISPF-repositioned default. Our placement
    # is already as-coded, so this is carried as metadata for callers that care —
    # not rendered, not part of field identity.
    cmdloc: Optional[str] = _dc_field(default=None, compare=False)

    def data_addr(self, cols: int) -> int:
        """Linear buffer address (``row*cols + col+1``) where this field's data
        starts on a ``cols``-wide screen (``Screen.width``); the field-attribute
        byte occupies ``col``."""
        return self.row * cols + (self.col + 1)

    def render(self, buf: bytearray, color: bool = False, cols: int = 80,
               rows: int = 24, code_page: str = None, bgcolor: bool = False) -> None:
        display = DisplayIntensity.NON_DISPLAY if self.hidden else self.intensity
        ftype = FieldType.NUMERIC if self.numeric else FieldType.ALPHANUMERIC
        _emit_sba(buf, self.row, self.col, cols)
        fa = field_attribute(
            display=display,
            protected=False,
            field_type=ftype,
            mdt=self.mdt,
            detectable=self.detectable or self.designator is not None,
        )
        # A hidden (password) field keeps its non-display attribute; colouring it
        # would be pointless and could fight the non-display intensity.
        show = color and not self.hidden
        _emit_field_start(
            buf, fa,
            _role_colour(self.color, self.role) if show else None,
            self.highlight if show else None,
            self.outline if show else None,
            background=self.background if show else None,
            bgcolor=bgcolor,
        )
        # A detectable field's leading designator character occupies the first data
        # byte (the cursor-select key reads/toggles it); the rest of the width holds
        # the field value.
        fill = self.pad if self.pad is not None else " "
        data = (self.designator + self.default) if self.designator else self.default
        buf.extend(_display(data.ljust(self.length, fill)[: self.length], code_page))
        if self.terminator:
            trow, tcol = _wrap_buffer_pos(
                self.row, self.col + 1 + self.length, cols, rows)
            _emit_sba(buf, trow, tcol, cols)
            buf.append(SF)
            buf.append(field_attribute(protected=True))
        if self.cursor:
            crow, ccol = _wrap_buffer_pos(self.row, self.col + 1, cols, rows)
            _emit_sba(buf, crow, ccol, cols)
            buf.append(IC)


def _bgcolor_enabled(session, bgcolor):
    """Whether this render may emit XA 0x45.

    An explicit ``bgcolor`` wins. Otherwise the session model's Query Reply
    flag (``background_color``) decides. No session, or a terminal that did
    not advertise background colour, means the reverse-video fallback.
    """
    if bgcolor is not None:
        return bool(bgcolor)
    model = getattr(session, "model", None) if session is not None else None
    return bool(getattr(model, "background_color", False))


def _paint_item(item, buf, *, color, cols, rows, code_page, bgcolor):
    """Render one item. ``bgcolor`` is passed only when the renderer accepts
    it, so a stand-in item (tests) keeps its original signature."""
    kw = {"color": color, "cols": cols, "rows": rows, "code_page": code_page}
    if bgcolor:
        fn = getattr(item.render, "__func__", item.render)
        names = getattr(getattr(fn, "__code__", None), "co_varnames", ())
        if "bgcolor" in names:
            kw["bgcolor"] = True
    item.render(buf, **kw)


def _modify_address(target, cols: int) -> Tuple[int, int]:
    """The field-attribute cell of an item, a ``(row, col)`` pair, or a linear
    buffer address."""
    if isinstance(target, int) and not isinstance(target, bool):
        if target < 0:
            raise ValueError("Modify Field address out of range")
        return divmod(target, cols)
    if isinstance(target, tuple):
        if (len(target) != 2
                or any(isinstance(n, bool) or not isinstance(n, int) for n in target)):
            raise ValueError("Modify Field target must be (row, col)")
        return target
    row = getattr(target, "row", None)
    col = getattr(target, "col", None)
    if (isinstance(row, bool) or isinstance(col, bool)
            or not isinstance(row, int) or not isinstance(col, int)):
        raise TypeError(
            "Modify Field target must be a screen item, (row, col), or a buffer address")
    return row, col


def _shared_modify_spec(attrs, fa, color, highlight, background, outline):
    """The attributes applied to every target, or ``None`` to use each item's own.

    ``attrs`` is a dict of the same keys as the keyword arguments. A keyword
    that is not ``None`` overrides the dict. An empty result means "no shared
    attributes were given".
    """
    spec = {}
    if attrs is not None:
        if not isinstance(attrs, dict):
            raise TypeError("Modify Field attrs must be a dict")
        unknown = set(attrs) - {"fa", "color", "highlight", "background", "outline"}
        if unknown:
            raise ValueError("invalid Modify Field attribute " + sorted(unknown)[0])
        spec.update(attrs)
    for key, val in (("fa", fa), ("color", color), ("highlight", highlight),
                     ("background", background), ("outline", outline)):
        if val is not None:
            spec[key] = val
    return spec or None


def _attrs_for_target(target, spec):
    """Shared ``spec``, or the attributes carried on the item itself.

    A bare address has no attributes of its own; the caller has to pass them.
    """
    if spec is not None:
        return spec
    if isinstance(target, (int, tuple)):
        raise ValueError("Modify Field requires at least one attribute pair")
    return {
        "fa": getattr(target, "fa", None),
        "color": getattr(target, "color", None),
        "highlight": getattr(target, "highlight", None),
        "background": getattr(target, "background", None),
        "outline": getattr(target, "outline", None),
    }


@dataclass
class ModifyField:
    """An in-place change to the field attribute at ``(row, col)`` (SBA + MF).

    Rendering appends a Modify Field order and no data bytes, so a partial
    Write of one of these — or a frame played by the scheduler — retints or
    re-highlights the field and leaves its text where it is. ``fa`` is the
    basic field attribute (type 0xC0); colour, highlight, background, and
    outline are the extended pairs. ``Color.DEFAULT``, ``Highlight.DEFAULT``,
    and ``Outline.NONE`` are omitted, matching Start Field Extended.
    """

    row: int
    col: int
    fa: Optional[int] = None
    color: Optional[Color] = None
    highlight: Optional[Highlight] = None
    background: Optional[Color] = None
    outline: Optional[Outline] = None

    def render(self, buf: bytearray, color: bool = False, cols: int = 80,
               rows: int = 24, code_page: str = None, bgcolor: bool = False) -> None:
        # ``color``, ``rows``, and ``code_page`` match the item-render signature
        # used by partial Writes. An explicit modify is emitted even when the
        # terminal flag is mono — the caller named the attributes to change.
        # Background still follows ``bgcolor`` (#405).
        emit_modify_field(
            buf, self.row, self.col, cols,
            fa=self.fa, color=self.color, highlight=self.highlight,
            background=self.background, outline=self.outline, bgcolor=bgcolor,
        )


@dataclass
class Screen:
    """An ordered collection of screen items that renders to a 3270 data stream."""

    items: List[object] = _dc_field(default_factory=list)
    title: Optional[str] = None
    # Name of this panel's help panel (DTL <panel help="...">), or None.
    help: Optional[str] = None
    # Presentation-space size (DTL <panel width=... depth=...>); a model-2 24x80
    # screen by default. Used to bounds-check element positions at load time.
    width: int = 80
    depth: int = 24
    # Render on the terminal's *alternate* (model-specific) presentation space
    # via ERASE/WRITE ALTERNATE, sizing buffer addresses by ``width``. Left False
    # for the default 24x80 space, where the panels are byte-for-byte unchanged.
    alternate: bool = False
    # <panel WIDTH=FIT> / <DEPTH=FIT>. A FIT axis stays at the default until
    # :func:`place_on_canvas` fills it from the terminal's addressable canvas.
    fit_width: bool = False
    fit_depth: bool = False
    erase: bool = True
    reset_mdts: bool = True
    keyboard_restore: bool = True
    sound_alarm: bool = False
    # Function-key → command map (e.g. {"PF3": "EXIT"}), from a DTL <keyl>.
    # Pure metadata: it is not rendered, so it never affects the data stream.
    keylist: Dict[str, str] = _dc_field(default_factory=dict)
    # The keylist's NAME / APPLID (DTL <keyl name=.. applid=..>): the inline
    # <keyl>'s own name, and the application it is scoped to. Metadata (not
    # rendered); None when the panel declares no inline keylist.
    keylist_name: Optional[str] = None
    keylist_applid: Optional[str] = None
    # The keylist's HELP panel (DTL <keyl HELP=...>) and maintenance ACTION
    # (UPDATE|DELETE — a keylist-table directive, codegen only). Metadata; not
    # rendered. None when absent.
    keylist_help: Optional[str] = None
    keylist_action: Optional[str] = None
    # Function-key → its function-key-area label text (DTL <keyi>'s FKA-text, e.g.
    # {"PF3": "Exit"}); a key with FKA=NO or no text is absent. Metadata.
    keylist_fka: Dict[str, str] = _dc_field(default_factory=dict)
    # The name of the key-list this panel activates by REFERENCE (DTL <panel/help
    # KEYLIST=...>), or None. Distinct from `keylist_name` above (an inline <keyl>'s
    # own NAME) and `keylist` (the actual bindings): this is just the referenced list
    # name a dialog would ISPEXEC KEYLIST on. Pure metadata: not rendered.
    keylist_ref: Optional[str] = None
    # Pop-up window panel (DTL <panel WINDOW=YES>): shown in an ISPF ADDPOP
    # window rather than as a full-screen erase. Recorded at load. The session
    # frames it with a GE box when it is shown (effects.frame_window, #410);
    # the load itself does not add items.
    window: bool = False
    # The pop-up window's title text (DTL <panel/help WINTITLE=...>), or None.
    # Drawn on the top edge of the frame when the window is shown, not at load.
    window_title: Optional[str] = None
    # The field the cursor should start in (DTL <panel CURSOR=field-name>), or None.
    # Recorded as metadata; the actual IC placement is done on the matching Field
    # (see DTLParser._place_panel_cursor).
    cursor_field: Optional[str] = None
    # The panel's command-area input field (the ISPF "Option/Command ===>" line),
    # from a DTL <cmdarea>. None if the panel has no command area.
    command_field: Optional["Field"] = None
    # Selectable menu values → choice name, from each <choice>'s MATCH (else its
    # num). Lets the dialog validate/route a typed option against the panel's own
    # declared choices. Metadata: not rendered.
    selections: Dict[str, str] = _dc_field(default_factory=dict)
    # Screen row → the option value of the <choice> rendered on it. Lets the
    # dialog resolve a cursor position to a menu choice (point-and-shoot: put
    # the cursor on a choice and press Enter). Metadata: not rendered.
    selection_rows: Dict[int, str] = _dc_field(default_factory=dict)
    # Typed option → its selection string (e.g. "1" → "PGM(view)"), from the
    # panel's )PROC `&ZSEL = TRANS(&ZCMD ...)`. Lets the server dispatch a menu
    # option declaratively (as ISPF does) instead of hard-coding the routing.
    # Metadata: not rendered. See docs/dtl-action-routing-plan.md (#55).
    selection_targets: Dict[str, str] = _dc_field(default_factory=dict)
    # Multi-select mark fields (DTL <selfld type=multi>): each choice has its own
    # 1-char input field the user marks (any non-blank char selects it), so more
    # than one choice can be chosen. [{"value": match, "name": choice, "addr": n}].
    # The mark Fields are also emitted as items; this records how to read them.
    selection_fields: List[dict] = _dc_field(default_factory=list)
    # Screen row → (variable, value) for a DTL <ps> point-and-shoot phrase on that
    # row: cursoring onto it and pressing Enter sets the variable to the value
    # (ISPF sets it before )PROC). Metadata: not rendered. See point_and_shoot_at.
    ps_rows: Dict[int, Tuple[str, str]] = _dc_field(default_factory=dict)
    # Horizontally scrollable fields (DTL <scrfld> nested in a <dtafld>/<lstcol>):
    # each entry records the field's DISPLEN (its logical data length, wider than
    # the on-screen window) and any scroll-indicator variables. The window itself
    # renders at the enclosing field's entwidth/colwidth; ISPF scrolls the longer
    # data through it. [{"name", "displen", "scroll", "sindvar", "scale", ...}].
    # Metadata: not rendered (the generated scale/separator line is a normal item).
    scroll_fields: List[dict] = _dc_field(default_factory=list)
    # Field name (upper) → {"checkmsg": id, "checks": [...]}, from a variable's
    # <varclass> validation (<checkl>/<checki>). Metadata: not rendered.
    validations: Dict[str, dict] = _dc_field(default_factory=dict)
    # Field name (upper) → {external → internal} value translations, from a DTL
    # <xlatl>/<xlati>: maps a typed/displayed value back to its internal form.
    translations: Dict[str, dict] = _dc_field(default_factory=dict)
    # Field name (upper) → {"destvar": str, "map": {value(upper) → result}}, from
    # a DTL <dtafld><assignl destvar=X><assigni value=v result=r>. On submit, the
    # field's value is looked up in the map and the matching RESULT assigned to the
    # destination variable X — ISPF compiles the assignment list into a )PROC
    # `&X = TRANS(&field v,'r' …)` assignment. Metadata: not rendered. See #55.
    assignments: Dict[str, dict] = _dc_field(default_factory=dict)
    # Command name (upper) → {"action": str, "trunc": int}, from a DTL <cmdtbl>.
    # Lets the command line recognise named commands (with truncation).
    commands: Dict[str, dict] = _dc_field(default_factory=dict)
    # The <cmdtbl APPLID=...> application id the command table is scoped to, or
    # None. Metadata (the table renders nothing); the SORT attribute has no
    # host-display effect. See #126.
    commands_applid: Optional[str] = None
    # Action-bar choices from a DTL <ab>: [{"label": str, "pdc": [...]}]. The
    # choice labels are also emitted as Text items; the pull-down structure is
    # kept here for future point-and-shoot interaction.
    action_bar: List[dict] = _dc_field(default_factory=list)
    # Optional (row, col) where the cursor should be placed (an extra IC order),
    # e.g. to land it on an action-bar choice for F10/F11 keyboard navigation.
    # None leaves cursor placement to the items' own IC (or the default).
    cursor_at: Optional[Tuple[int, int]] = None
    # Panel classification / codepage metadata (DTL <panel>/<help>/<pandef>):
    # MENU marks a selection menu, ACTBAR forces an action-bar area, CCSID names
    # the coded-character-set, EXPAND=xy the two field-expansion characters. None
    # of these change the rendered field stream on this single-byte text server —
    # they are recorded so a dialog/compiler can act on them (#117, #125).
    menu: bool = False
    actbar: bool = False
    ccsid: Optional[str] = None
    expand: Optional[str] = None
    # Dynamic areas (DTL <da>): each records the area's NAME, SCROLL mode and
    # SCROLLVAR. The body renders as static fields here; SCROLL/SHADOW/USERMOD/
    # DATAMOD/LVLINE are dynamic-area / GDDM concerns a static text render does not
    # perform, so they are recorded rather than acted on. [{"name","scroll",...}].
    dynamic_areas: List[dict] = _dc_field(default_factory=list)
    # Point-and-shoot phrase metadata (DTL <ps>): CSRGRP (the cursor group the
    # phrase joins) and DEPTH (how many rows the phrase spans). The phrase's row →
    # (var, value) mapping lives in `ps_rows`; these extra attributes have no
    # host-display effect on a text terminal, so they are recorded here. #115.
    ps_meta: List[dict] = _dc_field(default_factory=list)

    def add(self, item) -> "Screen":
        self.items.append(item)
        return self

    def action_choice_at(self, cursor_addr: Optional[int]) -> Optional[dict]:
        """The action-bar choice the cursor is on (point-and-shoot), or ``None``.

        ``cursor_addr`` is the linear buffer address from the inbound reply; it
        is on a choice when it falls within that choice's rendered label.
        """
        if cursor_addr is None:
            return None
        row, col = divmod(cursor_addr, self.width)
        for choice in self.action_bar:
            if choice.get("row") == row and \
                    choice["col"] < col <= choice["col"] + len(choice["label"]):
                return choice
        return None

    def selection_at(self, cursor_addr: Optional[int]) -> Optional[str]:
        """The option value of the menu choice the cursor's row is on, or
        ``None`` (point-and-shoot: put the cursor on a choice and press Enter).
        """
        if cursor_addr is None:
            return None
        return self.selection_rows.get(cursor_addr // self.width)

    def point_and_shoot_at(self, cursor_addr: Optional[int]) -> Optional[Tuple[str, str]]:
        """The ``(variable, value)`` of the DTL ``<ps>`` point-and-shoot phrase the
        cursor's row is on, or ``None``. Cursoring onto a point-and-shoot phrase and
        pressing Enter sets ``variable`` to ``value`` (ISPF does this before )PROC).
        """
        if cursor_addr is None:
            return None
        return self.ps_rows.get(cursor_addr // self.width)

    def command_point_and_shoot(self, cursor_addr: Optional[int]) -> Optional[str]:
        """The command-line value a DTL ``<ps>`` phrase under the cursor sets, or
        ``None``. Only a ``<ps>`` whose VAR is this panel's command variable (the
        ``<cmdarea>``, e.g. ZCMD) drives the option line — the common point-and-shoot
        menu (see the DTL guide's Figure 151). Other point-and-shoot variables are
        recorded in :attr:`ps_rows` but need an application variable pool to act on.
        """
        ps = self.point_and_shoot_at(cursor_addr)
        if ps is None or self.command_field is None:
            return None
        var, value = ps
        if var.strip().upper() == (self.command_field.name or "").upper():
            return value
        return None

    def selected_values(self, fields_by_addr: Dict[int, str]) -> List[str]:
        """For a multi-select panel (DTL ``<selfld type=multi>``), the MATCH
        values of the choices the client marked — every mark field whose returned
        value is a non-blank character. Empty when the panel has no multi-select
        field or nothing was marked."""
        return [sf["value"] for sf in self.selection_fields
                if (fields_by_addr.get(sf["addr"], "") or "").strip()]

    def selected_designators(self, fields_by_addr: Dict[int, str]) -> List[object]:
        """The detectable *selection* fields (DTL/3270 designator ``?``/``>``) the
        client selected — every such item whose returned leading designator came
        back as ``>`` (selected). Cursor-select on a selection field toggles its
        designator ``?``→``>`` and sets its MDT locally; the modified ``>`` fields
        are then read on the next Enter (see #104). Returns the selected items (each
        keeps its ``name``/``row``/``col`` for the caller to route)."""
        selected = []
        for it in self.items:
            if getattr(it, "designator", None) in ("?", ">"):
                returned = fields_by_addr.get(it.data_addr(self.width), "") or ""
                if returned[:1] == ">":
                    selected.append(it)
        return selected

    def lookup_command(self, typed: Optional[str]) -> Optional[str]:
        """Resolve a typed command against the command table, honouring each
        command's truncation (e.g. KEYLIST trunc=3 matches KEY/KEYL/…). Returns
        the command's action string, or ``None`` if it is not a known command.
        """
        if not typed:
            return None
        t = typed.strip().upper()
        for name, c in self.commands.items():
            if t == name:
                return c["action"]
            trunc = c.get("trunc") or 0
            if trunc and len(t) >= trunc and name.startswith(t):
                return c["action"]
        return None

    def internal_value(self, name: str, typed: str) -> str:
        """Translate a field's typed/displayed value back to its internal form
        via its <xlatl>/<xlati> map (e.g. "Enabled" → "1"). Values with no
        translation — and fields with no translate list — pass through unchanged."""
        m = self.translations.get((name or "").upper())
        if not m:
            return typed
        return m.get(typed, m.get(typed.upper(), typed))

    def assigned_value(self, name: str, typed: str):
        """Apply a field's <assignl>/<assigni> assignment list to a submitted
        value: look ``typed`` up in the field's value→result map and return
        ``(destvar, result)`` — the variable ISPF would assign and the value to
        assign it — or ``None`` when the field has no assignment list or the
        submitted value matches no <assigni>. Matching is case-insensitive (an
        ISPF assignment list maps discrete tokens), mirroring how internal_value
        reads an <xlatl> map. This is the read side of the )PROC assignment the
        list compiles into; the server can use it to set the destination variable
        when the field comes back."""
        spec = self.assignments.get((name or "").upper())
        if not spec:
            return None
        result = spec["map"].get((typed or "").strip().upper())
        if result is None:
            return None
        return spec["destvar"], result

    def first_validation_error(self, fields_by_addr: Dict[int, str]):
        """Validate submitted fields against their <varclass> checks.

        Returns ``(msgid, subs)`` for the first field whose value fails a check
        (``subs`` are substitution values for the message, e.g. MIN/MAX/VALUE),
        or ``None`` if everything validates. An empty field fails only if it is
        REQUIRED (DTL ``<dtafld required=yes>``); otherwise it is not checked.
        """
        addr_by_name = {
            f.name.upper(): f.data_addr(self.width)
            for f in self.items
            if isinstance(f, Field) and f.name
        }
        for name, spec in self.validations.items():
            addr = addr_by_name.get(name.upper())
            if addr is None:
                continue
            value = (fields_by_addr.get(addr) or "").strip()
            if not value:
                required_msg = spec.get("required_msg")
                if required_msg:
                    return required_msg, {}
                continue
            for check in spec["checks"]:
                subs = _check_failure(check, value)
                if subs is not None:
                    # A check may name its own MSG (e.g. an <xlatl>); otherwise the
                    # field's class-level checkmsg applies.
                    return check.get("msg") or spec["checkmsg"], subs
        return None

    def command_value(self, fields_by_addr: Dict[int, str]) -> Optional[str]:
        """The text the client typed into the command area, or ``None``.

        Looks the command field up by buffer address in a parsed response so the
        session loop can read the command by role (like ISPF reading ``ZCMD``)
        rather than by a hard-coded address constant.
        """
        if self.command_field is None:
            return None
        return fields_by_addr.get(self.command_field.data_addr(self.width))

    def command_for(self, key: Optional[str]) -> Optional[str]:
        """The command bound to a function key (e.g. ``"PF3"``) by the keylist.

        Matches ISPF keylist semantics: a key press resolves to a command name
        (``EXIT``, ``HELP``, …) that the dialog then acts on. Returns ``None``
        when the key is unbound. Lookup is case-insensitive on the key name.
        """
        if not key:
            return None
        return self.keylist.get(key.upper())

    def help_for(self, cursor_addr: Optional[int]) -> Optional[str]:
        """The context-sensitive help panel for whatever the cursor is on, or
        ``None``.

        ISPF's HELP key is context-sensitive: with the cursor in a field that has
        its own ``<dtafld help=...>`` panel — or on an action-bar choice with a
        ``<abc help=...>`` — HELP shows that instead of the panel's general help.
        ``cursor_addr`` is the linear buffer address from the reply; it's "on" an
        element when it falls within that element's span.
        """
        if cursor_addr is None:
            return None
        for f in self.items:
            if isinstance(f, Field) and f.help:
                start = f.data_addr(self.width)
                if start <= cursor_addr < start + f.length:
                    return f.help
            # A display cell (e.g. an output <lstcol help=...>) can also carry
            # field-level help; its data spans data_addr .. +len(text).
            if isinstance(f, Text) and f.help:
                start = f.data_addr(self.width)
                if start <= cursor_addr < start + len(f.text):
                    return f.help
        for choice in self.action_bar:
            start = choice["row"] * self.width + choice["col"]
            if choice.get("help") and start <= cursor_addr < start + len(choice["label"]):
                return choice["help"]
        return None

    def text(self, row, col, s, intensity=DisplayIntensity.NORMAL) -> "Screen":
        return self.add(Text(row, col, s, intensity))

    def field(self, row, col, length, **kw) -> "Screen":
        return self.add(Field(row, col, length, **kw))

    def render(self, color: bool = None,
               session: "Optional[SessionContext]" = None,
               bgcolor: bool = None) -> bytes:
        """Render to a 3270 data stream. When ``color`` is true, items carrying
        a colour/highlight emit Start Field Extended; otherwise (a mono terminal,
        or an item with no colour) they emit plain Start Field, so the mono data
        stream is byte-for-byte identical to before extended attributes existed.

        ``session`` is the explicit per-connection context (#352): its code page
        encodes every item's text and its colour capability is the default when
        ``color`` is omitted — so a render is deterministic with no thread-local
        setup. An explicit ``color`` always wins. With no ``session``, text
        encodes through the ambient thread-local shim, exactly as before.

        ``bgcolor`` is whether the terminal paints background colour (XA 0x45).
        Omitted, it comes from ``session.model.background_color`` — set when the
        Color Query Reply carries the background self-defining parameter. Without
        that, a background falls back to reverse video. An item with no
        background is unchanged either way.
        """
        if color is None:
            color = session.color if session is not None else False
        bgcolor = _bgcolor_enabled(session, bgcolor)
        code_page = session.code_page if session is not None else None
        buf = bytearray()
        if self.erase:
            buf.append(ERASE_WRITE_ALTERNATE if self.alternate else ERASE_WRITE)
        buf.extend(
            write_control_character(
                reset_mdts=self.reset_mdts,
                keyboard_restore=self.keyboard_restore,
                sound_alarm=self.sound_alarm,
            )
        )
        for item in self.items:
            # Drop anything that flowed off the bottom of the panel: the buffer is
            # depth*width cells and 3270 addressing wraps, so a row >= depth would
            # otherwise reappear on row 0 and corrupt the top of the screen.
            if not (0 <= getattr(item, "row", 0) < self.depth):
                continue
            _paint_item(item, buf, color=color, cols=self.width, rows=self.depth,
                        code_page=code_page, bgcolor=bgcolor)
        if self.cursor_at is not None:
            _emit_sba(buf, self.cursor_at[0], self.cursor_at[1], self.width)
            buf.append(IC)
        return _frame_record(buf)

    def render_partial(self, items, color: bool = None,
                       cursor_at: Optional[Tuple[int, int]] = None,
                       session: "Optional[SessionContext]" = None,
                       keyboard_restore: bool = True,
                       sound_alarm: Optional[bool] = None,
                       bgcolor: bool = None) -> bytes:
        """Render a plain **Write** (0xF1) that updates only ``items``, leaving
        the rest of the presentation space — and the modified-data tags — alone.

        Unlike :meth:`render` this emits no ERASE, so the panel is *not*
        repainted and whatever the user has typed stays on screen and modified.
        Used to patch a message line or status field in place (e.g. the ISPF
        menu redisplaying "INVALID OPTION" without clobbering the typed option).
        ``cursor_at`` optionally repositions the cursor with an ``IC`` order.
        ``session``/``color``/``bgcolor`` resolve exactly as in :meth:`render`
        (#352, background colour from the Query Reply).

        ``keyboard_restore`` defaults to True: the ISPF message line unlocks the
        keyboard for the next entry. An animation frame passes False so the
        keyboard stays locked until the last frame (#404). ``sound_alarm``
        overrides :attr:`sound_alarm` for this record only; ``None`` keeps it.
        """
        if color is None:
            color = session.color if session is not None else False
        bgcolor = _bgcolor_enabled(session, bgcolor)
        code_page = session.code_page if session is not None else None
        if sound_alarm is None:
            sound_alarm = self.sound_alarm
        buf = bytearray([WRITE])
        buf.extend(
            write_control_character(
                reset_mdts=False,           # keep the user's modified input
                keyboard_restore=keyboard_restore,
                sound_alarm=sound_alarm,
            )
        )
        for item in items:
            _paint_item(item, buf, color=color, cols=self.width, rows=self.depth,
                        code_page=code_page, bgcolor=bgcolor)
        if cursor_at is not None:
            _emit_sba(buf, cursor_at[0], cursor_at[1], self.width)
            buf.append(IC)
        return _frame_record(buf)

    def render_modify(self, items_or_addrs, attrs=None, *,
                      fa=None, color=None, highlight=None,
                      background=None, outline=None,
                      keyboard_restore: bool = True,
                      sound_alarm: Optional[bool] = None,
                      session: "Optional[SessionContext]" = None,
                      bgcolor: bool = None) -> bytes:
        """Render a plain Write that changes field attributes in place.

        Each target is a screen item (its ``row``/``col`` is the field-attribute
        cell), a ``(row, col)`` pair, or a linear buffer address. The record is
        ``WRITE`` + WCC + one ``SBA`` + ``MF`` per target and contains no field
        data, so the text stays on the screen. The WCC does not reset MDTs.

        ``attrs`` is a dict of ``fa`` / ``color`` / ``highlight`` / ``background``
        / ``outline`` applied to every target; a keyword that is not ``None``
        overrides the dict. With no shared attributes, each item supplies its
        own. ``Color.DEFAULT`` and ``Highlight.DEFAULT`` are omitted, as for
        SFE, and an empty pair list is rejected. Background is XA 0x45 when the
        terminal supports it and the reverse-video fallback otherwise (#405).

        ``keyboard_restore`` defaults to True, matching :meth:`render_partial`.
        An animation frame passes False; :func:`session.play_frames` restores
        the keyboard on the last frame. The record is IAC-escaped (#402), so a
        true-white ``0xFF`` colour stays data.
        """
        spec = _shared_modify_spec(attrs, fa, color, highlight, background, outline)
        targets = list(items_or_addrs)
        if not targets:
            raise ValueError("Modify Field requires at least one field")
        items = []
        for target in targets:
            row, col = _modify_address(target, self.width)
            items.append(ModifyField(row, col, **_attrs_for_target(target, spec)))
        return self.render_partial(
            items,
            keyboard_restore=keyboard_restore,
            sound_alarm=sound_alarm,
            session=session,
            bgcolor=bgcolor,
        )

    def render_erase_input(self, cursor_at: Optional[Tuple[int, int]] = None,
                           keyboard_restore: bool = True,
                           sound_alarm: Optional[bool] = None) -> bytes:
        """Render a plain **Write** that erases every *unprotected* (input) field
        with an **EUA** order, leaving the protected text on screen intact — the
        native "clear the entry fields" operation. Pairs with :meth:`render_partial`
        to reset a form's input in place, without repainting the whole panel.

        Positions at the top of the buffer and issues EUA back to the top, so the
        erase wraps the whole presentation space (every unprotected field). The
        WCC resets the modified-data tags, so the cleared fields read as empty.
        ``cursor_at`` optionally repositions the cursor. ``keyboard_restore`` and
        ``sound_alarm`` match :meth:`render_partial`: the keyboard is unlocked
        unless an animation frame asks to keep it locked (#404).
        """
        if sound_alarm is None:
            sound_alarm = self.sound_alarm
        buf = bytearray([WRITE])
        buf.extend(
            write_control_character(
                reset_mdts=True,            # the cleared fields are no longer modified
                keyboard_restore=keyboard_restore,
                sound_alarm=sound_alarm,
            )
        )
        _emit_sba(buf, 0, 0, self.width)   # to the top of the buffer …
        buf.append(EUA)
        buf.extend(encode_pack_addr(0, 0, self.width))   # … erase around to the top
        if cursor_at is not None:
            _emit_sba(buf, cursor_at[0], cursor_at[1], self.width)
            buf.append(IC)
        return _frame_record(buf)

    # ── reading the response back ────────────────────────────────────────────

    def _addr_to_name(self) -> Dict[int, str]:
        return {
            f.data_addr(self.width): f.name
            for f in self.items
            if isinstance(f, Field) and f.name is not None
        }

    def field_addr(self, name: str) -> Optional[int]:
        """The linear data address of the named input field, or ``None``."""
        for f in self.items:
            if isinstance(f, Field) and f.name == name:
                return f.data_addr(self.width)
        return None

    def parse(self, aid: int, fields_by_addr: Dict[int, str]) -> Tuple[int, Dict[str, str]]:
        """Map a parsed ``{addr: text}`` response onto this screen's field names.

        Addresses that match a named field become ``{name: text}``; any
        unrecognised addresses are dropped. Returns ``(aid, {name: text})``.
        """
        addr_to_name = self._addr_to_name()
        named = {
            addr_to_name[addr]: text
            for addr, text in fields_by_addr.items()
            if addr in addr_to_name
        }
        return aid, named

    def read_table_rows(self, fields_by_addr: Dict[int, str]) -> List[Dict[str, str]]:
        """Read a rendered ``<lstfld>`` table's input cells back as row data.

        ``Screen.parse`` collapses a table: every displayed row's cell in a given
        column shares the column's ``DATAVAR``, so a plain ``{name: text}`` map
        keeps only the last row's value. This instead uses each input cell's
        recorded ``row_index`` (see :class:`Field`) to keep the rows distinct,
        returning ``[{datavar: value}, …]`` — one dict per displayed model row,
        mirroring the ``rows=`` list :func:`dtl.load_panel` was given.

        A cell the client did not modify is absent from ``fields_by_addr`` (only
        modified fields are returned in an inbound reply); its originally rendered
        value (the field's ``default``) is used, so the result reflects the full
        table as it now stands, not just the edits. A cell the client *cleared*
        arrives as ``""`` (see ``_parse_3270_reply``, #346) and overrides the
        default, so blanking a cell sticks. Rows with no input cells at all
        (a fully display-only table) yield an empty list.
        """
        cells = [f for f in self.items
                 if isinstance(f, Field) and f.row_index is not None]
        if not cells:
            return []
        rows: List[Dict[str, str]] = [
            {} for _ in range(max(f.row_index for f in cells) + 1)
        ]
        for f in cells:
            text = fields_by_addr.get(f.data_addr(self.width))
            value = text if text is not None else f.default
            # <lstcol CAPS=ON>: ISPF folds the field to uppercase; do the same on
            # read-back so the dialog sees the uppercased value it would on z/OS.
            if f.caps:
                value = value.upper()
            if f.name is not None:
                rows[f.row_index][f.name] = value
        return rows

    def table_required_errors(
        self, fields_by_addr: Dict[int, str]
    ) -> List[Tuple[int, Optional[str], Optional[str]]]:
        """Validate the ``<lstcol REQUIRED=YES>`` cells of a rendered table.

        Mirrors ISPF's ``VER(var, NONBLANK, MSG=id)`` on a table display: for each
        **modified** model row, a required input cell that is left blank is an
        error. Returns ``[(row_index, datavar, msg), …]`` — one per offending
        cell, in row order — so the caller can redisplay with the column's
        ``MSG`` and reposition. An unmodified row is not validated (the user
        never touched it), matching how ISPF only verifies rows processed on
        this pass.

        The table's cells are rendered with their MDT pre-set, so a real
        terminal returns *every* cell on every AID — blank ones as ``""``
        (#346). Mere presence in ``fields_by_addr`` therefore can't mean
        "modified"; a row counts as modified when some returned cell *differs*
        from the value the server rendered (the field ``default``). That still
        catches the case the pre-#346 heuristic never could: clearing a
        previously filled required cell now differs from its rendered value,
        so the NONBLANK error fires on it.
        """
        cells = [f for f in self.items
                 if isinstance(f, Field) and f.row_index is not None]
        if not cells:
            return []
        modified_rows = set()
        for f in cells:
            returned = fields_by_addr.get(f.data_addr(self.width))
            if returned is not None and \
                    returned.strip() != (f.default or "").strip():
                modified_rows.add(f.row_index)
        errors: List[Tuple[int, Optional[str], Optional[str]]] = []
        for f in sorted(cells, key=lambda c: c.row_index):
            if not f.required or f.row_index not in modified_rows:
                continue
            value = fields_by_addr.get(f.data_addr(self.width), f.default)
            if not value.strip():
                errors.append((f.row_index, f.name, f.msg))
        return errors


def place_on_canvas(screen: "Screen", rows: int, cols: int) -> "Screen":
    """Size ``screen`` onto an addressable canvas and select the alternate space.

    ``rows`` and ``cols`` are the terminal's addressable geometry
    (:func:`effects.addressable_canvas`): the Query usable area when it fits
    in 12-bit addressing, otherwise the type-string size. A product past
    :data:`MAX_ADDRESSABLE_CELLS` is refused and the screen is left as parsed,
    so a render cannot raise or encode a raw ``0xFF`` address (#348, #409).

    WIDTH=FIT / DEPTH=FIT take the canvas on that axis. An explicit WIDTH or
    DEPTH is kept when it fits in the canvas; an axis past it becomes the
    canvas size. The result uses Erase/Write Alternate when it is larger than
    the 24x80 default. A panel that did not say FIT, is still 24x80, and was
    not already alternate is unchanged, so bundled ISPF panels stay on
    Erase/Write unless a caller opts them in.
    """
    if rows < 1 or cols < 1 or rows * cols > MAX_ADDRESSABLE_CELLS:
        return screen
    if screen.fit_width:
        screen.width = cols
    if screen.fit_depth:
        screen.depth = rows
    if screen.width > cols or screen.width < 1:
        screen.width = cols
    if screen.depth > rows or screen.depth < 1:
        screen.depth = rows
    if screen.width * screen.depth > MAX_ADDRESSABLE_CELLS:
        screen.width, screen.depth = cols, rows
    larger = screen.width > 80 or screen.depth > 24
    if screen.fit_width or screen.fit_depth or screen.alternate or larger:
        screen.alternate = larger
    return screen
