"""Small screen effects on top of the 3270 orders this server already emits.

``box`` draws a rectangle with Graphic Escape line glyphs. ``bar`` paints a
progress or health meter: a repeated character, compacted to RA, with a
background colour that falls back to reverse video when the terminal has no
background support. ``marquee`` shifts a line of text through a fixed window,
one frame per step, colouring it with SA when a colour is set. ``sprite``
erases the cells a figure occupied and draws it at a new buffer address.

``demo_frames`` is the short sequence the session plays on the effects panel.
The primitives return screen items. They do not add DTL tags.
"""
from screen import (
    Color,
    DisplayIntensity,
    GraphicText,
    Line,
    Text,
)


def box(row, col, width, height, **kw):
    """A GE rectangle ``width`` glyphs wide and ``height`` rows tall.

    The field-attribute byte sits at ``col``; the border occupies columns
    ``col + 1`` through ``col + width``, the same layout as
    :meth:`GraphicText.box_top`. ``height`` includes the top and bottom edges.
    A long edge compacts to a GE'd RA order. ``kw`` is passed to each
    :class:`GraphicText` (colour, intensity, …).
    """
    if width < 2 or height < 2:
        raise ValueError("box needs a width and height of at least 2")
    items = [GraphicText.box_top(row, col, width, **kw)]
    vertical = bytes([Line.VERTICAL.value])
    for r in range(row + 1, row + height - 1):
        items.append(GraphicText(r, col, vertical, **kw))
        items.append(GraphicText(r, col + width - 1, vertical, **kw))
    items.append(GraphicText.box_bottom(row + height - 1, col, width, **kw))
    return items


def bar(row, col, width, filled, *, fill="#", track=".",
        color=None, background=None, track_color=None,
        intensity=DisplayIntensity.NORMAL):
    """A meter ``width`` cells long, ``filled`` of them lit.

    The lit run is one field. Five or more of the same character compact to
    RA. ``background`` is the fill colour: XA 0x45 when the terminal supports
    it, otherwise reverse video of that colour. The unlit remainder is a
    second field of ``track``, so a partial meter costs one attribute cell
    between the two runs. ``filled`` is clamped to ``0 .. width``.
    """
    if width < 1:
        raise ValueError("bar width must be positive")
    if len(fill) != 1 or len(track) != 1:
        raise ValueError("bar fill and track must be a single character")
    filled = max(0, min(int(filled), width))
    items = []
    if filled:
        items.append(Text(row, col, fill * filled, intensity=intensity,
                          color=color, background=background))
    rest = width - filled
    if rest:
        # The track's attribute occupies the cell after the lit run, or
        # ``col`` when nothing is lit.
        tcol = col + filled + (1 if filled else 0)
        items.append(Text(row, tcol, track * rest, intensity=intensity,
                          color=track_color))
    return items


def _marquee_source(text, width, gap):
    source = text if text else " "
    if gap:
        source += " " * gap
    if len(source) < width:
        source = source.ljust(width)
    return source


def _line(row, col, text, *, color, highlight, background, intensity):
    """A protected line. A colour, highlight, or background is an SA run;
    with none set, the line is an ordinary :class:`Text`."""
    if color is None and highlight is None and background is None:
        return Text(row, col, text, intensity=intensity)
    return Text.rich(row, col, [(text, color, highlight, background)],
                     intensity=intensity)


def marquee(row, col, width, text, steps=None, *, gap=1, color=None,
            highlight=None, background=None,
            intensity=DisplayIntensity.NORMAL):
    """One :class:`Text` per step of ``text`` sliding through a window.

    The window is ``width`` cells. ``gap`` spaces are inserted after ``text``
    so the end does not crash into the start when it wraps. ``steps`` defaults
    to one full cycle. Step ``i`` is the slice starting ``i`` cells in.
    """
    if width < 1:
        raise ValueError("marquee width must be positive")
    source = _marquee_source(text, width, gap)
    count = len(source) if steps is None else steps
    if count < 1:
        raise ValueError("marquee needs at least one frame")
    frames = []
    for i in range(count):
        start = i % len(source)
        window = (source + source)[start:start + width]
        frames.append(_line(row, col, window, color=color, highlight=highlight,
                            background=background, intensity=intensity))
    return frames


def sprite(row, col, text, old=None, *, color=None, highlight=None,
           background=None, intensity=DisplayIntensity.HIGH):
    """Draw ``text`` at ``(row, col)``, erasing ``old`` first.

    ``old`` is ``(row, col)`` or ``(row, col, width)``. The erase is an SBA
    field of spaces covering that footprint (RA when the run is long enough);
    the draw is an SBA field at the new position. Erase is emitted first, so
    a move that overlaps itself leaves the new figure. With no ``old``, only
    the draw is returned.
    """
    if not text:
        raise ValueError("sprite needs text")
    items = []
    if old is not None:
        if len(old) not in (2, 3):
            raise ValueError("sprite old must be (row, col) or (row, col, width)")
        orow, ocol = old[0], old[1]
        width = old[2] if len(old) == 3 else len(text)
        if width < 1:
            raise ValueError("sprite erase width must be positive")
        items.append(Text(orow, ocol, " " * width))
    items.append(_line(row, col, text, color=color, highlight=highlight,
                       background=background, intensity=intensity))
    return items


def _emit(screen, frames, items, *, color, session, bgcolor):
    frames.append(screen.render_partial(
        items, color=color, session=session, bgcolor=bgcolor,
        keyboard_restore=False))


def demo_frames(screen, *, color=False, session=None, bgcolor=None):
    """Partial-Write frames for the effects panel.

    The panel itself is not included; the caller sends it (or prepends it)
    and plays the result with :func:`session.play_frames`. The keyboard-restore
    bit is left off on every frame so the scheduler can unlock on the last one.

    Order: a GE box, a bar filling in four steps (each step blanks the previous
    meter first), an optional Modify Field pulse of that bar when ``color`` is
    set, a six-step marquee, a sprite walking four columns, and a ``DONE`` line.
    """
    frames = []
    kw = {"color": color, "session": session, "bgcolor": bgcolor}
    paint = Color.BLUE if color else None

    _emit(screen, frames, box(4, 2, 34, 10, color=paint), **kw)

    bar_row, bar_col, bar_w = 6, 5, 16
    # A partial bar is one cell wider than a full one (the track's attribute).
    # Blank that footprint before each step so a shrinking track leaves nothing.
    blank = Text(bar_row, bar_col, " " * (bar_w + 1))
    for n in (4, 8, 12, 16):
        _emit(screen, frames,
              [blank] + bar(bar_row, bar_col, bar_w, n, fill="#", track=".",
                            color=Color.GREEN if color else None,
                            background=Color.GREEN if color else None),
              **kw)
    if color:
        # Retint the lit field in place, then put the colour back. The text
        # stays; only the attribute changes (#406).
        for fg, bg in ((Color.YELLOW, Color.RED), (Color.GREEN, Color.GREEN)):
            frames.append(screen.render_modify(
                [(bar_row, bar_col)], color=fg, background=bg,
                keyboard_restore=False, session=session, bgcolor=bgcolor))

    for item in marquee(8, 5, 10, "EFFECTS DEMO", steps=6,
                        color=Color.TURQUOISE if color else None):
        _emit(screen, frames, [item], **kw)

    figure = "<*>"
    prev = None
    for col in (5, 10, 15, 20):
        _emit(screen, frames,
              sprite(10, col, figure, old=prev,
                     color=Color.YELLOW if color else None),
              **kw)
        prev = (10, col, len(figure))

    _emit(screen, frames,
          [Text(16, 5, "DONE", DisplayIntensity.HIGH,
                color=Color.WHITE if color else None)],
          **kw)
    return frames
