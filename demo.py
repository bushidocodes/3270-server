"""Demoscene gallery: seven intros, plus an After Dark set, on the 3270 orders
this server already sends.

``intro_frames`` builds one intro as a list of rendered records for
:func:`session.play_frames`. The target rate is :data:`TARGET_FPS` (10). A
frame is a partial Write — RA fills, Graphic Escape, Set Attribute, or
Modify Field — except the cuts, which are Erase/Write or Erase/Write
Alternate. The same seed produces the same bytes. Colour terminals get the
16-colour palette, and background colour (XA 0x45) when the terminal
advertised it; everyone else gets the reverse-video fallback or, on a mono
terminal, the same motion drawn with characters and no extended attributes.
Model 2 stays on the 24x80 default space. A larger addressable canvas
(model 4/5, or a Query usable area inside the 12-bit cap) is Erase/Write
Alternate.

The intros use the helpers in :mod:`effects` (box via the window frame and
the split, bar, marquee, sprite, wipe, scroll, dissolve, page flip,
attention, split view). Plasma and the fire are one field whose data wraps
the screen: Set Attribute paints a background on every cell, so a field
start never leaves a dark column. Copper bars are that same fill. The sine
scroller is coloured glyphs with no background, so the letters stay visible
on a terminal that only has reverse video.

Options 8-13 are the After Dark set on the same menu: flying toasters (the
toast is an APL full block), an aquarium, a night skyline, a warp starfield,
a waving flag, and a text marquee. The flag is 13 red and white stripes
and a blue canton of white stars. A sine shifts each column and a second sine
lights a crest, so the cloth ripples. Stars and any glyph that has to stay
readable are drawn with no background: on a terminal without background colour
a filled cell is reverse video and would hide the character.
"""
import random

from ds3270 import DisplayIntensity
from effects import (
    addressable_canvas,
    attention_frames,
    bar,
    dissolve,
    frame_window,
    marquee,
    page_flip,
    pane_text,
    render_pane,
    scroll,
    split_view,
    sprite,
    wipe,
)
from screen import (
    Color,
    GraphicText,
    Screen,
    Text,
)

# play_frames sleeps 1/TARGET_FPS between records. Ten a second keeps a
# full-screen colour frame (a few kilobytes) comfortable on an ordinary
# TN3270 link and smooth enough for a 30 fps capture.
TARGET_FPS = 10

# Default length of each looping intro, in frames. The finale uses a
# shorter clip of each. Boot and the finale size themselves.
_FRAMES = {
    "1": 40,
    "2": 36,
    "3": 36,
    "4": 56,
    "5": 32,
    "8": 40,
    "9": 40,
    "10": 36,
    "11": 36,
    "12": 32,
    "13": 48,
}

# (key, keyword, one-line title). Keys match panels/demo.dtl's choices.
INTROS = (
    ("1", "COPPER", "Copper bars"),
    ("2", "PLASMA", "Plasma"),
    ("3", "STARFIELD", "Starfield"),
    ("4", "SCROLLER", "Big-text scroller"),
    ("5", "FIRE", "Fire"),
    ("6", "BOOT", "Mainframe boot"),
    ("7", "FINALE", "Finale"),
    ("8", "TOASTERS", "Flying toasters"),
    ("9", "FISH", "Aquarium"),
    ("10", "NIGHT", "Starry night"),
    ("11", "WARP", "Warp starfield"),
    ("12", "FLAG", "Waving flag"),
    ("13", "MESSAGES", "Text marquee"),
)

_BY_KEY = {key: (name, title) for key, name, title in INTROS}
_BY_NAME = {name: key for key, name, _title in INTROS}

# One cycle, 64 steps, signed thousandths. Written out so a frame does not
# depend on libm and is the same bytes everywhere.
_SIN = (
    0, 98, 195, 290, 383, 471, 556, 634,
    707, 773, 831, 882, 924, 957, 981, 995,
    1000, 995, 981, 957, 924, 882, 831, 773,
    707, 634, 556, 471, 383, 290, 195, 98,
    0, -98, -195, -290, -383, -471, -556, -634,
    -707, -773, -831, -882, -924, -957, -981, -995,
    -1000, -995, -981, -957, -924, -882, -831, -773,
    -707, -634, -556, -471, -383, -290, -195, -98,
)

# Rainbow order for bars, the scroller, and the plasma palette. All sixteen
# host colours show up across the gallery; these are the ones that read as
# light on a dark glass.
_RAINBOW = (
    Color.RED, Color.ORANGE, Color.YELLOW, Color.PALE_GREEN,
    Color.GREEN, Color.TURQUOISE, Color.PALE_TURQUOISE, Color.BLUE,
    Color.DEEP_BLUE, Color.PURPLE, Color.PINK, Color.WHITE,
)
_PLASMA = (
    Color.DEEP_BLUE, Color.BLUE, Color.PURPLE, Color.PINK,
    Color.RED, Color.ORANGE, Color.YELLOW, Color.PALE_GREEN,
    Color.GREEN, Color.TURQUOISE, Color.PALE_TURQUOISE, Color.TRUE_WHITE,
)
_FIRE = (
    Color.BLACK, Color.RED, Color.RED, Color.ORANGE, Color.ORANGE,
    Color.YELLOW, Color.YELLOW, Color.TRUE_WHITE, Color.WHITE,
)
_FIRE_CHAR = " .:-=+*#%"

# APL graphic set (x3270 apl2uc): space, upper half, lower half, black square.
_BLANK, _UP, _DN, _BOTH = 0x40, 0x93, 0x94, 0x95

_COPPER_TEXT = (
    "  *** 3270 DEMOSCENE *** COPPER BARS ON SIXTEEN COLOURS *** "
    "GREETINGS TO EVERYONE ON THE GLASS ***  "
)
_SCROLL_TEXT = (
    "   3270 SERVER   BUSHIDOCODES   GRAPHIC ESCAPE   MODIFY FIELD"
    "   SIXTEEN COLOURS   "
)
_BIG_TEXT = "  GREETINGS FROM THE 3270    DEMOSCENE    NEVER DIES   "

# 5x7 pixel font. '#' is ink. Packed into four APL half-block rows.
_GLYPHS = {
    " ": (".....", ".....", ".....", ".....", ".....", ".....", "....."),
    "A": (".###.", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"),
    "B": ("####.", "#...#", "#...#", "####.", "#...#", "#...#", "####."),
    "C": (".###.", "#...#", "#....", "#....", "#....", "#...#", ".###."),
    "D": ("####.", "#...#", "#...#", "#...#", "#...#", "#...#", "####."),
    "E": ("#####", "#....", "#....", "####.", "#....", "#....", "#####"),
    "F": ("#####", "#....", "#....", "####.", "#....", "#....", "#...."),
    "G": (".###.", "#...#", "#....", "#.###", "#...#", "#...#", ".###."),
    "H": ("#...#", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"),
    "I": ("#####", "..#..", "..#..", "..#..", "..#..", "..#..", "#####"),
    "J": ("..###", "...#.", "...#.", "...#.", "#..#.", "#..#.", ".##.."),
    "K": ("#...#", "#..#.", "#.#..", "##...", "#.#..", "#..#.", "#...#"),
    "L": ("#....", "#....", "#....", "#....", "#....", "#....", "#####"),
    "M": ("#...#", "##.##", "#.#.#", "#.#.#", "#...#", "#...#", "#...#"),
    "N": ("#...#", "##..#", "#.#.#", "#..##", "#...#", "#...#", "#...#"),
    "O": (".###.", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."),
    "P": ("####.", "#...#", "#...#", "####.", "#....", "#....", "#...."),
    "Q": (".###.", "#...#", "#...#", "#...#", "#.#.#", "#..#.", ".##.#"),
    "R": ("####.", "#...#", "#...#", "####.", "#.#..", "#..#.", "#...#"),
    "S": (".####", "#....", "#....", ".###.", "....#", "....#", "####."),
    "T": ("#####", "..#..", "..#..", "..#..", "..#..", "..#..", "..#.."),
    "U": ("#...#", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."),
    "V": ("#...#", "#...#", "#...#", "#...#", "#...#", ".#.#.", "..#.."),
    "W": ("#...#", "#...#", "#...#", "#.#.#", "#.#.#", "##.##", "#...#"),
    "X": ("#...#", "#...#", ".#.#.", "..#..", ".#.#.", "#...#", "#...#"),
    "Y": ("#...#", "#...#", ".#.#.", "..#..", "..#..", "..#..", "..#.."),
    "Z": ("#####", "....#", "...#.", "..#..", ".#...", "#....", "#####"),
    "0": (".###.", "#...#", "#..##", "#.#.#", "##..#", "#...#", ".###."),
    "1": ("..#..", ".##..", "..#..", "..#..", "..#..", "..#..", ".###."),
    "2": (".###.", "#...#", "....#", "..##.", ".#...", "#....", "#####"),
    "3": (".###.", "#...#", "....#", "..##.", "....#", "#...#", ".###."),
    "4": ("...#.", "..##.", ".#.#.", "#..#.", "#####", "...#.", "...#."),
    "5": ("#####", "#....", "####.", "....#", "....#", "#...#", ".###."),
    "6": (".##..", "#....", "####.", "#...#", "#...#", "#...#", ".###."),
    "7": ("#####", "....#", "...#.", "..#..", ".#...", "#....", "#...."),
    "8": (".###.", "#...#", "#...#", ".###.", "#...#", "#...#", ".###."),
    "9": (".###.", "#...#", "#...#", ".####", "....#", "....#", ".##.."),
}

_BOOT_LINES = (
    "IEA371I SYS1.NUCLEUS LOADED",
    "IEA246I LOAD REAL ADDR 00000000",
    "IEA101A SPECIFY SYSTEM PARAMETERS FOR 3270",
    "IEA847I NUCLEUS 1 SELECTED",
    "IEA888I CONSOLE 3270 ACTIVE",
    "IEF403I 3270 - STARTED - TIME=12.34.56",
    "IEF196I 0327 ALLOCATED TO SYSLOG",
    "SHASP426 DEMO   STARTED",
    "SHASP373 DEMO   STARTED",
    "IKT005I TCAS STARTED",
    "IST020I VTAM INITIALIZATION COMPLETE",
    "ICH70001I IBMUSER LAST ACCESS AT 12:34",
    "ISPF 7.1.0 DEMO GALLERY READY",
    "*** GREETINGS FROM THE 3270 ***",
)


def resolve_intro(option):
    """The intro key for a gallery choice, or None.

    ``1`` and ``COPPER`` both select the copper bars. Blank is None.
    """
    text = " ".join((option or "").split()).upper()
    if not text:
        return None
    if text in _BY_KEY:
        return text
    return _BY_NAME.get(text)


def intro_frames(key, model, *, color=False, bgcolor=False, session=None,
                 seed=1, count=None):
    """Rendered records for intro ``key`` on ``model``'s addressable canvas.

    ``seed`` fixes every random choice. ``count`` overrides the default
    length of the looping intros (the finale passes a short clip). Model 2
    and a mono terminal still get a full sequence.
    """
    key = resolve_intro(key) or key
    if key not in _BY_KEY:
        raise ValueError(f"unknown intro {key!r}")
    rows, cols, alt = _canvas(model)
    kw = dict(color=bool(color), bgcolor=bool(bgcolor), session=session,
              seed=int(seed))
    if key == "6":
        return _boot(rows, cols, alt, model, **kw)
    if key == "7":
        return _finale(rows, cols, alt, model, **kw)
    n = _FRAMES[key] if count is None else int(count)
    if n < 1:
        raise ValueError("an intro needs at least one frame")
    builders = {
        "1": _copper_items,
        "2": _plasma_items,
        "3": _star_items,
        "4": _scroll_items,
        "5": _fire_items,
        "8": _toaster_items,
        "9": _fish_items,
        "10": _night_items,
        "11": _warp_items,
        "12": _flag_items,
        "13": _message_items,
    }
    return _emit_all(rows, cols, alt, builders[key](rows, cols, n, **kw), **kw)


def _sin(turns):
    """Sine of ``turns`` cycles, in -1..1, from the fixed table."""
    x = float(turns) % 1.0
    if x < 0:
        x += 1.0
    return _SIN[int(x * 64) % 64] / 1000.0


def _canvas(model):
    """``(rows, cols, alternate)`` for an intro, matching ``page_flip``."""
    rows, cols = addressable_canvas(model)
    if model is None:
        return rows, cols, False
    alt = (rows > getattr(model, "default_rows", 24)
           or cols > getattr(model, "default_cols", 80))
    return rows, cols, alt


def _hue(color, value):
    return value if color else None


def _label(text, color):
    return Text(0, 1, text, DisplayIntensity.HIGH, color=_hue(color, Color.WHITE))


def _blank(rows, cols, *, color, fg=None, bg=None):
    """One data cell per buffer position after the attribute at (0, 0)."""
    n = rows * cols - 1
    if color:
        return [[" ", fg, bg] for _ in range(n)]
    return [[" ", None, None] for _ in range(n)]


def _put(cells, cols, row, col, char, fg=None, bg=None, clear_bg=False):
    """Paint one data cell. Column 0 of row 0 is the field attribute.

    ``clear_bg`` drops a background left by an earlier fill. A glyph with a
    background is drawn in reverse video on a terminal that has no background
    colour, which turns the letter into a solid block of that colour.
    """
    if row < 0 or col < 0 or (row == 0 and col == 0):
        return
    idx = row * cols + col - 1
    if idx < 0 or idx >= len(cells):
        return
    cell = cells[idx]
    cell[0] = char[:1] if char else " "
    if fg is not None:
        cell[1] = fg
    if clear_bg:
        cell[2] = None
    elif bg is not None:
        cell[2] = bg


def _write(cells, cols, row, col, text, fg=None, bg=None, clear_bg=False):
    for i, ch in enumerate(text):
        _put(cells, cols, row, col + i, ch, fg, bg, clear_bg=clear_bg)


def _paint(cells, *, color):
    """One protected field covering every cell but the attribute at (0, 0).

    The data wraps, so a later row's column 0 is a character, not another
    field start. A colour render coalesces Set Attribute runs; a mono render
    is the characters alone.
    """
    if not color:
        return Text(0, 0, "".join(c[0] for c in cells),
                    intensity=DisplayIntensity.HIGH)
    runs = []
    buf = []
    cur = None

    def flush():
        if not buf:
            return
        text = "".join(buf)
        fg, bg = cur
        if bg is None:
            runs.append((text, fg))
        else:
            runs.append((text, fg, None, bg))
        buf.clear()

    for ch, fg, bg in cells:
        key = (fg, bg)
        if cur is None:
            cur = key
        elif key != cur:
            flush()
            cur = key
        buf.append(ch)
    flush()
    return Text.rich(0, 0, runs or [(" ", None)], intensity=DisplayIntensity.HIGH)


def _emit(screen, items, *, erase, color, bgcolor, session):
    if erase:
        screen.items = list(items)
        screen.sound_alarm = False
        return screen.render(color=color, session=session, bgcolor=bgcolor)
    return screen.render_partial(
        items, color=color, session=session, bgcolor=bgcolor,
        keyboard_restore=False)


def _emit_all(rows, cols, alt, item_frames, *, color, bgcolor, session, seed=1):
    screen = Screen(width=cols, depth=rows, alternate=alt)
    return [
        _emit(screen, items, erase=(i == 0), color=color, bgcolor=bgcolor,
              session=session)
        for i, items in enumerate(item_frames)
    ]


def _pack(pattern):
    """Four APL half-block rows for a 7-pixel-high pattern."""
    rows = list(pattern) + ["." * len(pattern[0])]
    packed = []
    for i in range(0, 8, 2):
        line = bytearray()
        for top, bot in zip(rows[i], rows[i + 1]):
            up, down = top == "#", bot == "#"
            if up and down:
                line.append(_BOTH)
            elif up:
                line.append(_UP)
            elif down:
                line.append(_DN)
            else:
                line.append(_BLANK)
        packed.append(bytes(line))
    return tuple(packed)


_FONT = {ch: _pack(pattern) for ch, pattern in _GLYPHS.items()}


def _big_strip(message):
    """Four byte-rows of APL glyphs for ``message``, plus a one-column gap."""
    rows = [bytearray() for _ in range(4)]
    gap = bytes([_BLANK])
    for ch in message.upper():
        glyph = _FONT.get(ch, _FONT[" "])
        for i in range(4):
            rows[i].extend(glyph[i])
            rows[i].extend(gap)
    if not rows[0]:
        for i in range(4):
            rows[i].extend(gap)
    return tuple(bytes(r) for r in rows)


def _window(strip_row, start, width):
    if width < 1:
        width = 1
    if not strip_row:
        return bytes([_BLANK]) * width
    start %= len(strip_row)
    doubled = strip_row + strip_row
    window = doubled[start:start + width]
    if len(window) < width:
        window += bytes([_BLANK]) * (width - len(window))
    return window


def _copper_items(rows, cols, count, *, color, seed, **_kw):
    """Thick rainbow bars on two sines, and a sine scroller with a sprite."""
    scroll_rows = 4 if rows >= 16 else 2
    bar_top = 1
    bar_bot = max(bar_top + 1, rows - scroll_rows)
    scroll_top = rows - scroll_rows
    text = _COPPER_TEXT
    rider = "<*>"
    frames = []
    for t in range(count):
        cells = _blank(rows, cols, color=color, fg=Color.DEEP_BLUE, bg=Color.DEEP_BLUE)
        phase = (seed % 16) / 16.0
        span = max(1, bar_bot - bar_top - 1)
        for i, hue in enumerate(_RAINBOW):
            direction = 1 if i % 2 == 0 else -1
            center = bar_top + int(span * (0.5 + 0.5 * _sin(
                direction * t / count + phase + i / len(_RAINBOW))))
            # A bright core with a coloured edge reads as a copper bar on
            # both real background colour and the reverse-video fallback.
            for dy, bg in ((-1, hue), (0, Color.TRUE_WHITE), (1, hue)):
                y = center + dy
                if not (bar_top <= y < bar_bot):
                    continue
                glyph = "#" if dy == 0 else "="
                for x in range(0 if y else 1, cols):
                    if color:
                        _put(cells, cols, y, x, " ", Color.BLACK, bg)
                    else:
                        _put(cells, cols, y, x, glyph)
        _write(cells, cols, 0, 1, "COPPER",
               Color.WHITE if color else None, Color.DEEP_BLUE if color else None)
        # The scroll band is the glass itself. A reverse-video fill there
        # turns each letter into a dark cell on the blue field.
        if color:
            for y in range(scroll_top, rows):
                for x in range(cols):
                    _put(cells, cols, y, x, " ", clear_bg=True)
        bright = (
            Color.WHITE, Color.YELLOW, Color.PINK, Color.TURQUOISE,
            Color.PALE_GREEN, Color.ORANGE, Color.PALE_TURQUOISE,
        )
        hue = bright[(t + seed) % len(bright)]
        amp = scroll_rows - 1
        for x in range(cols):
            ch = text[(x + t) % len(text)]
            y = scroll_top + int(amp * (0.5 + 0.5 * _sin(x / 6.0 + t / count)))
            if y == 0 and x == 0:
                continue
            _put(cells, cols, y, x, ch, hue if color else None, clear_bg=True)
        items = [_paint(cells, color=color)]
        span_x = max(1, cols - 2 - len(rider))
        rx = int(span_x * (0.5 + 0.5 * _sin(2 * t / count + 0.2)))
        ry = scroll_top + int(amp * (0.5 + 0.5 * _sin(0.25 + t / count)))
        items.extend(sprite(
            ry, rx, rider, color=_hue(color, Color.YELLOW),
            intensity=DisplayIntensity.HIGH))
        frames.append(items)
    return frames


def _plasma_index(x, y, t, rows, cols):
    """A smooth 0..len(palette)-1 index. Low frequencies keep long colour runs."""
    v = (
        _sin(x * 0.028 + t * 0.55)
        + _sin(y * 0.041 + t * 0.37)
        + _sin((x + y) * 0.016 + t * 0.22)
        + _sin(((x - cols / 2) ** 2 + (y - rows / 2) ** 2) ** 0.5 * 0.022 - t * 0.45)
    )
    idx = int((v + 4.0) / 8.0 * (len(_PLASMA) - 1) + 0.5)
    return max(0, min(len(_PLASMA) - 1, idx))


def _plasma_items(rows, cols, count, *, color, seed, **_kw):
    """Full-screen plasma. Every cell is a Set Attribute background, no gaps."""
    origin = (seed % 64) / 64.0
    frames = []
    for t in range(count):
        phase = origin + t / count
        # The same shift for every cell rotates the palette without breaking runs.
        shift = (t + seed) % len(_PLASMA)
        cells = _blank(rows, cols, color=color)
        for pos in range(1, rows * cols):
            y, x = divmod(pos, cols)
            pi = (_plasma_index(x, y, phase, rows, cols) + shift) % len(_PLASMA)
            if color:
                _put(cells, cols, y, x, " ", Color.BLACK, _PLASMA[pi])
            else:
                _put(cells, cols, y, x, _FIRE_CHAR[pi % len(_FIRE_CHAR)])
        # One shared background keeps the word a single run, and a light chip
        # stays readable on both real background colour and reverse video.
        _write(cells, cols, 0, 1, "PLASMA",
               Color.BLACK if color else None,
               Color.TRUE_WHITE if color else None)
        frames.append([_paint(cells, color=color)])
    return frames


def _star_items(rows, cols, count, *, color, seed, **_kw):
    """A 3D starfield. Near stars are ``*`` with a short trail; far stars are ``.``."""
    rng = random.Random(seed)
    n = max(64, min(220, (rows * cols) // 18))
    stars = [
        [rng.uniform(-1.0, 1.0), rng.uniform(-1.0, 1.0), rng.uniform(0.12, 1.0)]
        for _ in range(n)
    ]
    trails = (
        (0.22, ".", Color.DEEP_BLUE),
        (0.10, "+", Color.TURQUOISE),
        (0.0, "*", Color.TRUE_WHITE),
    )
    frames = []
    for _t in range(count):
        cells = _blank(rows, cols, color=color)
        for star in stars:
            star[2] -= 0.09
            if star[2] <= 0.08:
                star[0] = rng.uniform(-1.0, 1.0)
                star[1] = rng.uniform(-1.0, 1.0)
                star[2] = 1.0
            for extra, ch, hue in trails:
                z = star[2] + extra
                if z <= 0.05:
                    continue
                sx = int(round(cols / 2 + star[0] / z * cols * 0.46))
                sy = int(round(rows / 2 + star[1] / z * rows * 0.46))
                _put(cells, cols, sy, sx, ch, hue if color else None)
        _write(cells, cols, 0, 1, "STARFIELD", Color.WHITE if color else None)
        frames.append([_paint(cells, color=color)])
    return frames


def _scroll_items(rows, cols, count, *, color, seed, **_kw):
    """A half-block marquee bouncing like a cracktro, plus a small scroller."""
    strip = _big_strip(_BIG_TEXT)
    glyph_w = max(1, cols - 2)
    meter_row = rows - 2 if rows >= 12 else None
    marquee_row = rows - 1
    ceiling = meter_row if meter_row is not None else marquee_row
    span = max(0, ceiling - 4)
    small = marquee(
        marquee_row, 1, max(1, cols - 3), _SCROLL_TEXT, steps=count,
        color=_hue(color, Color.TRUE_WHITE),
        background=_hue(color, Color.BLUE))
    phase = (seed % 8) / 8
    frames = []
    for t in range(count):
        base = int(span * (0.5 + 0.5 * _sin(t / count + phase)))
        if base + 3 >= ceiling:
            base = max(0, ceiling - 4)
        items = []
        for r in range(ceiling):
            if color:
                items.append(Text(
                    r, 0, " " * (cols - 1), color=Color.DEEP_BLUE,
                    background=Color.DEEP_BLUE, intensity=DisplayIntensity.HIGH))
            else:
                items.append(Text(r, 0, " " * (cols - 1)))
        hue = _RAINBOW[(t // 2 + seed) % len(_RAINBOW)]
        for i in range(4):
            items.append(GraphicText(
                base + i, 1, _window(strip[i], t + seed, glyph_w),
                intensity=DisplayIntensity.HIGH, color=_hue(color, hue)))
        if meter_row is not None:
            width = max(4, cols - 6)
            filled = int(width * (0.15 + 0.85 * (0.5 + 0.5 * _sin(t / count + 0.25))))
            items.append(Text(meter_row, 1, " " * (width + 1)))
            items.extend(bar(
                meter_row, 1, width, filled, fill="#", track=".",
                color=_hue(color, Color.YELLOW),
                background=_hue(color, Color.ORANGE),
                track_color=_hue(color, Color.BLUE)))
        items.append(small[t])
        frames.append(items)
    return frames


def _fire_items(rows, cols, count, *, color, seed, **_kw):
    """Classic fire. Heat rises from the bottom row and cools as it climbs."""
    rng = random.Random(seed)
    heat = [[0] * cols for _ in range(rows)]
    frames = []
    for _t in range(count):
        for x in range(cols):
            heat[-1][x] = 8 if rng.random() > 0.15 else rng.randrange(4, 9)
        for y in range(rows - 2, -1, -1):
            for x in range(cols):
                src = min(cols - 1, max(0, x + rng.choice((-1, 0, 0, 1))))
                heat[y][x] = max(0, heat[y + 1][src] - rng.choice((0, 0, 1, 1)))
        cells = _blank(rows, cols, color=color)
        for y in range(rows):
            for x in range(cols):
                v = min(8, heat[y][x])
                if color:
                    _put(cells, cols, y, x, " ", Color.BLACK, _FIRE[v])
                else:
                    _put(cells, cols, y, x, _FIRE_CHAR[v])
        _write(cells, cols, 0, 1, "FIRE",
               Color.YELLOW if color else None, clear_bg=True)
        frames.append([_paint(cells, color=color)])
    return frames


def _stamp(cells, cols, name, color):
    """A readable name in the title row. No background, so reverse video keeps it."""
    _write(cells, cols, 0, 1, name, Color.WHITE if color else None, clear_bg=True)


def _flyer_pos(x, y, speed, t, cols, rows, w, h):
    """Wrap a sprite that drifts left and down. ``(x, y)`` is the t=0 origin.

    The result can sit a sprite-width outside the glass, so a figure slides
    off one edge and back in from the other instead of popping.
    """
    span_x = cols + w
    span_y = rows + h
    return (x - speed * t) % span_x - w, (y + speed * t) % span_y - h


_TOASTER_A = (
    " \\~/ ",
    ".---.",
    "|[] |",
    "`---'",
)
_TOASTER_B = (
    " /~\\ ",
    ".---.",
    "| []|",
    "`---'",
)


def _toaster_hue(ch, color):
    if not color:
        return None
    if ch in "\\/~":
        return Color.PALE_TURQUOISE
    if ch in "[]":
        return Color.YELLOW
    return Color.WHITE


def _blit(cells, cols, row, col, art, color, hue_of):
    for dy, line in enumerate(art):
        for dx, ch in enumerate(line):
            if ch == " ":
                continue
            _put(cells, cols, row + dy, col + dx, ch, hue_of(ch, color), clear_bg=True)


def _toast_glyphs(row, col, rows, cols, color):
    """A toast slice: two rows of APL full blocks. The attribute sits one
    column left of the glyphs, so ``col`` is the first visible cell."""
    if row < 0 or col < 1 or col + 2 >= cols:
        return []
    items = []
    for dy, hue in enumerate((Color.ORANGE, Color.YELLOW)):
        if row + dy >= rows:
            break
        items.append(GraphicText(
            row + dy, col - 1, bytes([_BOTH, _BOTH, _BOTH]),
            intensity=DisplayIntensity.HIGH, color=_hue(color, hue)))
    return items


def _fleet(seed, cols, rows):
    """Toasters and toast. Two of them start on the glass; the rest are seeded."""
    rng = random.Random(seed)
    n = 5 if cols < 100 else 7
    fleet = []
    for i in range(n):
        kind = "toast" if i % 3 == 2 else "toaster"
        w, h = (3, 2) if kind == "toast" else (5, 4)
        x = rng.randrange(cols + w)
        y = rng.randrange(rows + h)
        if i == 0:
            x, y = cols // 2 + w, rows // 4 + h
        elif i == 2:
            x, y = cols // 3 + w, rows // 3 + h
        fleet.append({
            "kind": kind, "x": x, "y": y, "w": w, "h": h,
            "speed": 1 + (i % 3), "flap": i % 2,
        })
    return fleet


def _toaster_items(rows, cols, count, *, color, seed, **_kw):
    """Winged toasters and toast, drifting down-left the way After Dark did."""
    fleet = _fleet(seed, cols, rows)
    frames = []
    for t in range(count):
        cells = _blank(rows, cols, color=color)
        glyphs = []
        for spec in fleet:
            x, y = _flyer_pos(
                spec["x"], spec["y"], spec["speed"], t, cols, rows,
                spec["w"], spec["h"])
            if spec["kind"] == "toaster":
                art = _TOASTER_B if (t // 2 + spec["flap"]) % 2 else _TOASTER_A
                _blit(cells, cols, y, x, art, color, _toaster_hue)
            else:
                glyphs.extend(_toast_glyphs(y, x, rows, cols, color))
        _stamp(cells, cols, "TOASTERS", color)
        frames.append([_paint(cells, color=color), *glyphs])
    return frames


def _fish_col(x, direction, speed, t, cols, art_len):
    """Horizontal wrap. Positive ``direction`` swims right."""
    span = cols + art_len
    return (x + direction * speed * t) % span - art_len


def _bubble_row(index, t, rows, speed):
    """A bubble's row. It climbs, then reappears at the bottom."""
    span = max(1, rows - 2)
    start = (index * 5 + 3) % span
    return (start - speed * t) % span + 1


_FISH = (
    ("><>", 1, Color.YELLOW),
    ("<><", -1, Color.ORANGE),
    ("><)))>", 1, Color.PINK),
    ("<(((><", -1, Color.TURQUOISE),
    ("><>>", 1, Color.PALE_GREEN),
    ("<<><", -1, Color.WHITE),
)


def _fish_items(rows, cols, count, *, color, seed, **_kw):
    """Fish at different speeds, bubbles rising, seaweed leaning with the sine."""
    rng = random.Random(seed + 5)
    nfish = 4 if cols < 100 else 6
    fish = []
    for i in range(nfish):
        art, direction, hue = _FISH[i % len(_FISH)]
        fish.append({
            "art": art, "dir": direction, "hue": hue,
            "x": rng.randrange(cols),
            "y": 2 + (i * max(1, (rows - 6)) // nfish) % max(1, rows - 5),
            "speed": 1 + (i % 3),
            "bob": (i % 5) / 5.0,
        })
    # One fish of each direction starts where the first frame can show it.
    fish[0]["x"] = max(0, cols // 5)
    if len(fish) > 1:
        fish[1]["x"] = max(0, cols // 2)
    nbub = max(6, min(16, cols // 10))
    bubbles = [(rng.randrange(max(1, cols)), i, 1 + (i % 3)) for i in range(nbub)]
    nweed = max(3, min(10, cols // 14))
    weeds = [3 + (i * max(1, cols - 6) // nweed) % max(1, cols - 4) for i in range(nweed)]
    frames = []
    for t in range(count):
        cells = _blank(rows, cols, color=color)
        phase = t / count
        for y in range(2, max(2, rows - 3)):
            if y % 3 != 2:
                continue
            for x in range(cols):
                if _sin(x / 9.0 + y / 6.0 + phase) > 0.15:
                    _put(cells, cols, y, x, "~",
                         Color.BLUE if color else None, clear_bg=True)
        for y in range(max(0, rows - 2), rows):
            for x in range(0 if y else 1, cols):
                if color:
                    _put(cells, cols, y, x, " ", Color.BLACK, Color.BLUE)
                else:
                    _put(cells, cols, y, x, "~")
        for i, x in enumerate(weeds):
            lean = 1 if _sin(phase + i / 3.0) >= 0 else -1
            height = 2 + (i % 3)
            for dy in range(height):
                ch = "|" if dy == 0 else ("/" if lean > 0 else "\\")
                _put(cells, cols, rows - 2 - dy, x + lean * dy, ch,
                     Color.GREEN if color else None, clear_bg=True)
        for i, (x, index, speed) in enumerate(bubbles):
            by = _bubble_row(index, t, rows, speed)
            ch = "o" if i % 2 == 0 else "."
            _put(cells, cols, by, x, ch,
                 Color.PALE_TURQUOISE if color else None, clear_bg=True)
        for spec in fish:
            x = _fish_col(spec["x"], spec["dir"], spec["speed"], t, cols, len(spec["art"]))
            bob = int(round(_sin(phase + spec["bob"])))
            y = spec["y"] + bob
            for dx, ch in enumerate(spec["art"]):
                _put(cells, cols, y, x + dx, ch,
                     spec["hue"] if color else None, clear_bg=True)
        _stamp(cells, cols, "FISH", color)
        frames.append([_paint(cells, color=color)])
    return frames


def _window_lit(x, y, t, seed):
    """A window's lamp. The period is a few frames, so the skyline twinkles."""
    return (x * 3 + y * 5 + t // 3 + seed) % 5 != 0


def _shooting_star(t, seed, cols, rows):
    """A short diagonal streak, present for the first half of each period."""
    period = 16
    age = (t + seed) % period
    if age >= 7:
        return []
    x = 6 + age * max(3, cols // 18)
    y = 1 + age
    return [(y + k, x - k * 2, ch) for k, ch in enumerate("*+.")]


def _skyline(seed, cols, rows):
    rng = random.Random(seed + 11)
    buildings = []
    x = 1
    stride = 7 if cols < 100 else 8
    while x < cols - 3:
        w = 4 if cols < 100 else 5
        room = max(2, rows // 3)
        h = 3 + rng.randrange(room)
        buildings.append((x, w, min(h, rows - 3)))
        x += stride
    nstars = max(8, min(36, cols // 4))
    stars = []
    for i in range(nstars):
        stars.append((
            rng.randrange(max(1, cols)),
            rng.randrange(1, max(2, rows // 3)),
            i,
        ))
    return buildings, stars


def _night_items(rows, cols, count, *, color, seed, **_kw):
    """A skyline on a deep-blue night, twinkling windows, and a shooting star."""
    buildings, stars = _skyline(seed, cols, rows)
    base = rows - 1
    frames = []
    for t in range(count):
        cells = _blank(rows, cols, color=color, fg=Color.BLACK, bg=Color.DEEP_BLUE)
        if not color:
            cells = _blank(rows, cols, color=False)
        for sx, sy, i in stars:
            glyph = " .+*"[(t + i + seed) % 4]
            if glyph != " ":
                hue = Color.WHITE if (i + t) % 3 else Color.PALE_TURQUOISE
                _put(cells, cols, sy, sx, glyph, hue if color else None, clear_bg=True)
        for sy, sx, ch in _shooting_star(t, seed, cols, rows):
            _put(cells, cols, sy, sx, ch,
                 Color.TRUE_WHITE if color else None, clear_bg=True)
        for bx, bw, bh in buildings:
            for dy in range(bh):
                y = base - dy
                for dx in range(bw):
                    cx = bx + dx
                    lit = (dx == bw // 2 and dy % 2 == 1
                           and _window_lit(cx, y, t, seed))
                    if color:
                        bg = Color.YELLOW if lit else Color.BLACK
                        _put(cells, cols, y, cx, " ", Color.BLACK, bg)
                    else:
                        _put(cells, cols, y, cx, "*" if lit else "#")
        _stamp(cells, cols, "NIGHT", color)
        frames.append([_paint(cells, color=color)])
    return frames


def _warp_point(x, y, z, cols, rows):
    """Project one star. A smaller ``z`` sits further from the centre."""
    if z < 0.05:
        z = 0.05
    sx = int(round(cols / 2 + x / z * cols * 0.48))
    sy = int(round(rows / 2 + y / z * rows * 0.48))
    return sx, sy


def _warp_items(rows, cols, count, *, color, seed, **_kw):
    """Stars streaking out from the centre, with a longer tail than the intro."""
    rng = random.Random(seed + 23)
    n = max(28, min(80, (rows * cols) // 50))
    stars = [
        [rng.uniform(-1.0, 1.0), rng.uniform(-1.0, 1.0), rng.uniform(0.2, 1.0)]
        for _ in range(n)
    ]
    trail = (
        (0.32, ".", Color.BLUE),
        (0.22, ".", Color.TURQUOISE),
        (0.12, "+", Color.PALE_TURQUOISE),
        (0.05, "+", Color.YELLOW),
        (0.0, "*", Color.TRUE_WHITE),
    )
    frames = []
    for _t in range(count):
        cells = _blank(rows, cols, color=color)
        _put(cells, cols, rows // 2, cols // 2, "+",
             Color.GRAY if color else None, clear_bg=True)
        for star in stars:
            star[2] -= 0.12
            if star[2] <= 0.06:
                star[0] = rng.uniform(-1.0, 1.0)
                star[1] = rng.uniform(-1.0, 1.0)
                star[2] = 1.0
            for extra, ch, hue in trail:
                sx, sy = _warp_point(star[0], star[1], star[2] + extra, cols, rows)
                _put(cells, cols, sy, sx, ch, hue if color else None, clear_bg=True)
        _stamp(cells, cols, "WARP", color)
        frames.append([_paint(cells, color=color)])
    return frames


def _flag_geom(rows, cols):
    """A full-height flag under a one-row title. The canton is seven thirteenths.

    Stripes share the rows as evenly as the height allows, so a one-row sine
    offset jags the boundary instead of swapping a whole stripe for its neighbour.
    """
    top = 1 if rows > 4 else 0
    height = max(1, rows - top)
    width = max(1, cols)
    canton_h = max(1, min(height, (height * 7) // 13))
    canton_w = max(1, min(width, (width * 2) // 5))
    stripe_h = max(1, height // 13)
    return top, 0, height, width, canton_h, canton_w, stripe_h


def _stripe_index(fy, height):
    if fy < 0 or fy >= height or height < 1:
        return None
    return min(12, (fy * 13) // height)


def _flag_phase(t, count, seed):
    count = max(1, int(count))
    return (t % count) / count + (abs(int(seed)) % 8) / 8.0


def _flag_amp(stripe_h):
    """One row on a short stripe, two once a stripe is thick enough to survive it."""
    return 1 if stripe_h < 3 else 2


def _flag_shift(col, t, rows, cols, *, seed=1, count=32):
    """Rows a column is dropped. Quantised to 4 columns so the runs stay long."""
    *_, stripe_h = _flag_geom(rows, cols)
    phase = _flag_phase(t, count, seed)
    band = max(0, col) // 4
    return int(round(_flag_amp(stripe_h) * _sin(band / 6.0 + phase)))


def _flag_crest(col, t, rows, cols, *, seed=1, count=32):
    """The lighter band travelling across the cloth."""
    phase = _flag_phase(t, count, seed)
    band = max(0, col) // 4
    return _sin(band / 5.0 + phase + 0.15) > 0.4


def _is_star(fx, fy, canton_w, canton_h):
    """A staggered star in the canton, with a one-cell margin."""
    if canton_w < 3 or canton_h < 3:
        return fx == canton_w // 2 and fy == canton_h // 2
    if not (1 <= fx < canton_w - 1 and 1 <= fy < canton_h - 1):
        return False
    if fy % 2 == 0:
        return False
    offset = 0 if (fy // 2) % 2 == 0 else 1
    return fx >= offset and (fx - offset) % 2 == 0


def _flag_cell(col, row, t, rows, cols, *, seed=1, count=32):
    """One cell of the flag: ``(kind, crest, mono_char)``.

    ``kind`` is ``sky``, ``red``, ``white``, ``blue``, or ``star``. The mono
    character is what a terminal with no extended colour draws.
    """
    top, left, height, width, canton_h, canton_w, _stripe_h = _flag_geom(rows, cols)
    # Row 0 is the title bar, so the wave cannot drag a stripe over the name.
    if rows > 4 and row == 0:
        return "sky", False, " "
    crest = _flag_crest(col, t, rows, cols, seed=seed, count=count)
    fx = col - left
    if fx < 0 or fx >= width:
        return "sky", False, " "
    shift = _flag_shift(col, t, rows, cols, seed=seed, count=count)
    fy = row - top - shift
    if fy < 0 or fy >= height:
        return "sky", crest, " "
    if fx < canton_w and fy < canton_h:
        if _is_star(fx, fy, canton_w, canton_h):
            return "star", crest, "*"
        return "blue", crest, "+"
    stripe = _stripe_index(fy, height)
    if stripe is None:
        return "sky", crest, " "
    if stripe % 2 == 0:
        return "red", crest, "#"
    return "white", crest, "="


_FLAG_BG = {
    "red": (Color.RED, Color.ORANGE),
    "white": (Color.WHITE, Color.TRUE_WHITE),
    "blue": (Color.DEEP_BLUE, Color.BLUE),
}


def _flag_items(rows, cols, count, *, color, seed, **_kw):
    """Thirteen stripes and a starred canton, rippling across the columns."""
    frames = []
    for t in range(count):
        cells = _blank(rows, cols, color=color, fg=Color.BLACK, bg=Color.DEEP_BLUE)
        if not color:
            cells = _blank(rows, cols, color=False)
        for y in range(rows):
            for x in range(0 if y else 1, cols):
                kind, crest, ch = _flag_cell(
                    x, y, t, rows, cols, seed=seed, count=count)
                if not color:
                    _put(cells, cols, y, x, ch)
                    continue
                if kind == "star":
                    _put(cells, cols, y, x, "*",
                         Color.TRUE_WHITE if crest else Color.WHITE, clear_bg=True)
                    continue
                if kind == "sky":
                    _put(cells, cols, y, x, " ", Color.BLACK, Color.DEEP_BLUE)
                    continue
                _put(cells, cols, y, x, " ", Color.BLACK, _FLAG_BG[kind][1 if crest else 0])
        _stamp(cells, cols, "FLAG", color)
        frames.append([_paint(cells, color=color)])
    return frames


_MESSAGES = (
    "   THE SCREEN IS RESTING     THE HOST IS NOT     ",
    "   FLYING TOASTERS ON A 3270     FISH IN THE BUFFER     ",
    "   THIRTEEN STRIPES AND A CANTON OF STARS     ",
    "   GREETINGS FROM THE GLASS     PF3 WAKES THE GALLERY     ",
)


def _message_items(rows, cols, count, *, color, seed, **_kw):
    """Four coloured lines of the effects marquee, each at its own speed."""
    hues = (Color.YELLOW, Color.TURQUOISE, Color.PINK, Color.PALE_GREEN)
    width = max(1, cols - 4)
    cycles = []
    gap = max(2, (rows - 3) // len(_MESSAGES))
    for i, text in enumerate(_MESSAGES):
        row = 2 + i * gap
        if row >= rows - 1:
            break
        cycles.append(marquee(
            row, 1, width, text,
            color=_hue(color, hues[i % len(hues)]),
            intensity=DisplayIntensity.HIGH))
    if not cycles:
        cycles.append(marquee(
            0, 1, width, _MESSAGES[0],
            color=_hue(color, Color.YELLOW),
            intensity=DisplayIntensity.HIGH))
    frames = []
    for t in range(count):
        items = [Text(
            0, 1, "MESSAGES", DisplayIntensity.HIGH,
            color=_hue(color, Color.WHITE))]
        for i, cycle in enumerate(cycles):
            items.append(cycle[(t * (i + 1) + seed) % len(cycle)])
        frames.append(items)
    return frames


def _greet(rows, cols, alt, *, color):
    """A WINDOW=YES greetings card, framed by ``frame_window``."""
    screen = Screen(width=cols, depth=rows, alternate=alt)
    screen.window = True
    screen.window_title = "GREETINGS FROM THE 3270"
    lines = (
        ("PUSHED EVERY ORDER TO ITS LIMIT", Color.WHITE, DisplayIntensity.HIGH),
        ("16 COLOURS   GE BOXES   MODIFY FIELD", Color.YELLOW, DisplayIntensity.NORMAL),
        ("PLASMA   FIRE   STARS   SCROLLER", Color.TURQUOISE, DisplayIntensity.NORMAL),
        ("BUSHIDOCODES / 3270-SERVER", Color.PALE_GREEN, DisplayIntensity.HIGH),
    )
    for i, (text, hue, intensity) in enumerate(lines):
        screen.add(Text(i, 0, text, intensity, color=_hue(color, hue)))
    frame_window(screen, rows=rows, cols=cols)
    screen.alternate = alt
    title = next(
        (item for item in screen.items
         if isinstance(item, Text) and item.text.startswith("PUSHED")),
        None)
    return screen, title


def _boot(rows, cols, alt, model, *, color, bgcolor, session, seed):
    """A fake IPL that types itself, then wipes into the greetings window."""
    screen = Screen(width=cols, depth=rows, alternate=alt)
    room = max(1, rows - 4)
    lines = _BOOT_LINES[:room]
    bar_w = max(4, cols - 6)
    frames = []
    for i, line in enumerate(lines):
        items = [Text(
            i + 1, 1, line,
            DisplayIntensity.HIGH if i == len(lines) - 1 else DisplayIntensity.NORMAL,
            color=_hue(color, Color.YELLOW if i == len(lines) - 1 else Color.GREEN))]
        if i == 0:
            items.insert(0, _label("BOOT", color))
        # Blank the previous meter (it is one cell wider while partial) and
        # draw the one that matches how far the IPL has got.
        items.append(Text(rows - 2, 1, " " * (bar_w + 1)))
        filled = max(1, int(bar_w * (i + 1) / len(lines)))
        items.extend(bar(
            rows - 2, 1, bar_w, filled, fill="#", track=".",
            color=_hue(color, Color.GREEN),
            background=_hue(color, Color.GREEN),
            track_color=_hue(color, Color.BLUE)))
        frames.append(_emit(
            screen, items, erase=(i == 0), color=color, bgcolor=bgcolor,
            session=session))
    greet, title = _greet(rows, cols, alt, color=color)
    src = Screen(width=cols, depth=rows, alternate=alt)
    frames.extend(wipe(
        src, greet, steps=4, direction="up", color=color, session=session,
        bgcolor=bgcolor))
    if title is not None:
        frames.extend(attention_frames(
            greet, title, alarm=True, color=color, session=session,
            bgcolor=bgcolor, partial=True, pulse=bool(color), steps=2))
    # Hold the card so a loop (and a recording) can actually be read.
    if frames:
        frames.extend(_hold(frames[-1], 12))
    return frames


def _hold(record, n):
    return [record] * n


def _clip(rows, cols, alt, items, *, color, bgcolor, session):
    """Partials for every frame after the first. The first is a transition's dest."""
    screen = Screen(width=cols, depth=rows, alternate=alt)
    return [
        _emit(screen, frame, erase=False, color=color, bgcolor=bgcolor,
              session=session)
        for frame in items[1:]
    ]


def _credits(rows, cols, alt, *, color):
    """Two GE panes in the one partition: the name, and the intro list."""
    screen = Screen(width=cols, depth=rows, alternate=alt)
    height = max(8, rows - 3)
    width = max(22, cols - 3)
    left, right = split_view(
        1, 1, width, height, axis="vertical", gap=1,
        color=_hue(color, Color.BLUE))
    screen.items = list(left.frame) + list(right.frame)
    screen.items.extend(pane_text(
        left,
        ["3270", "DEMOSCENE", "", "SIXTEEN COLOURS", "GE BOXES", "MODIFY FIELD"],
        color=_hue(color, Color.YELLOW), intensity=DisplayIntensity.HIGH))
    screen.items.extend(pane_text(
        right,
        ["COPPER", "PLASMA", "STARFIELD", "SCROLLER", "FIRE", "BOOT"],
        color=_hue(color, Color.TURQUOISE)))
    footer = Text(
        rows - 1, 1, "PF3 EXITS", DisplayIntensity.HIGH,
        color=_hue(color, Color.WHITE))
    screen.add(footer)
    return screen, right, footer


def _finale(rows, cols, alt, model, *, color, bgcolor, session, seed):
    """Short clips of each intro, joined by wipe / dissolve / scroll / page flip."""
    banner = Screen(width=cols, depth=rows, alternate=alt)
    word = _big_strip("FINALE")
    glyph_w = min(max(1, cols - 4), len(word[0]))
    base = max(0, (rows - 6) // 2)
    left = max(1, (cols - glyph_w - 2) // 2)
    banner.items = [
        GraphicText(base + i, left, word[i][:glyph_w],
                    intensity=DisplayIntensity.HIGH,
                    color=_hue(color, Color.YELLOW))
        for i in range(4)
    ]
    banner.add(Text(
        min(rows - 1, base + 5), max(1, (cols - 22) // 2),
        "THE 3270 DEMOSCENE", DisplayIntensity.HIGH,
        color=_hue(color, Color.TURQUOISE)))
    frames = _hold(page_flip(
        banner, model, color=color, session=session, bgcolor=bgcolor), 6)

    clips = (
        ("wipe", _copper_items, 18),
        ("dissolve", _plasma_items, 16),
        ("scroll", _star_items, 16),
        ("wipe", _scroll_items, 18),
        ("dissolve", _fire_items, 16),
    )
    src = Screen(width=cols, depth=rows, alternate=alt)
    for kind, builder, n in clips:
        items = builder(rows, cols, n, color=color, seed=seed)
        dest = Screen(width=cols, depth=rows, alternate=alt)
        dest.items = list(items[0])
        if kind == "wipe":
            frames.extend(wipe(
                src, dest, steps=3, color=color, session=session, bgcolor=bgcolor))
        elif kind == "dissolve":
            frames.extend(dissolve(
                src, dest, passes=3, color=color, session=session, bgcolor=bgcolor))
        else:
            frames.extend(scroll(
                src, dest, steps=3, direction="up", color=color, session=session,
                bgcolor=bgcolor))
        frames.extend(_clip(
            rows, cols, alt, items, color=color, bgcolor=bgcolor, session=session))

    greet, title = _greet(rows, cols, alt, color=color)
    frames.extend(wipe(
        src, greet, steps=4, direction="down", color=color, session=session,
        bgcolor=bgcolor))
    if title is not None:
        frames.extend(attention_frames(
            greet, title, alarm=True, color=color, session=session,
            bgcolor=bgcolor, partial=True, pulse=bool(color), steps=2))

    credits, right, footer = _credits(rows, cols, alt, color=color)
    frames.append(page_flip(
        credits, model, color=color, session=session, bgcolor=bgcolor))
    pages = (
        ["COPPER", "PLASMA", "STARFIELD", "SCROLLER", "FIRE", "BOOT"],
        ["16 COLOURS", "BACKGROUND", "MODIFY FIELD", "GE BOXES", "PAGE FLIP", "WINDOW"],
        ["BUSHIDOCODES", "3270-SERVER", "", "PF3", "EXITS", "THE GALLERY"],
    )
    for lines in pages:
        frames.append(render_pane(
            credits, right,
            pane_text(right, lines, color=_hue(color, Color.TURQUOISE),
                      intensity=DisplayIntensity.HIGH),
            color=color, session=session, bgcolor=bgcolor, keyboard_restore=False))
    frames.extend(attention_frames(
        credits, footer, alarm=False, color=color, session=session,
        bgcolor=bgcolor, partial=True, pulse=False))
    return frames
