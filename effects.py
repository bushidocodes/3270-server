"""Small screen effects on top of the 3270 orders this server already emits.

``box`` draws a rectangle with Graphic Escape line glyphs. ``bar`` paints a
progress or health meter: a repeated character, compacted to RA, with a
background colour that falls back to reverse video when the terminal has no
background support. ``marquee`` shifts a line of text through a fixed window,
one frame per step, colouring it with SA when a colour is set. ``sprite``
erases the cells a figure occupied and draws it at a new buffer address.

``demo_frames`` is the short sequence the session plays on the effects panel.
The primitives return screen items. They do not add DTL tags.

``wipe``, ``scroll``, and ``dissolve`` return a few partial-Write frames (row
fills, compacted to RA) and then the destination screen, for
:func:`session.play_frames`. ``page_flip`` is an instant cut: Erase/Write
Alternate on a model 3/4/5 alternate size, or a normal Erase/Write on model 2.
:func:`addressable_canvas` is that size for a panel whose WIDTH/DEPTH is FIT:
the Query usable area when it fits in 12-bit addressing, otherwise the
type-string geometry (#348). Bundled panels stay on the 24x80 default space.

``frame_window`` centers a ``WINDOW=YES`` panel in a :func:`box` and puts
``WINTITLE`` on the top edge, so the session can paint it with one partial
Write over the screen already up (#410).

``attention_frames`` paints a message with the WCC alarm bit and a blink or
reverse highlight. On a colour terminal it can append a two- or three-frame
Modify Field pulse that changes the highlight and colour and does not rewrite
the text (#412). With the pulse off, the alarm record stands alone.

``split_view`` draws two of those boxes in the one implicit partition and
returns each pane's inner rectangle (#413). ``render_pane`` is a partial
Write of one pane, so the other pane's cells stay as they are. The path
does not emit Create, Activate, or Destroy Partition.
"""
import dataclasses
import logging

from ds3270 import MAX_ADDRESSABLE_CELLS
from screen import (
    Color,
    DisplayIntensity,
    GraphicText,
    Highlight,
    Line,
    Text,
)

logger = logging.getLogger(__name__)

# Type-string alternate sizes (server._MODEL_DIMENSIONS). Used when a reported
# usable area is past the 12-bit cap, so the session keeps a geometry it can
# address instead of the rejected report.
_TYPE_GEOMETRY = {
    2: (24, 80),
    3: (32, 80),
    4: (43, 80),
    5: (27, 132),
}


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


def _bands(depth, steps, direction):
    """Split ``depth`` rows into ``steps`` contiguous bands, top to bottom.

    ``direction`` ``up`` reverses the order so the bottom band is first. A
    step count past the row count is one band per row.
    """
    if depth < 1:
        raise ValueError("transition needs a screen with rows")
    if steps < 1:
        raise ValueError("transition needs at least one step")
    if direction not in ("down", "up"):
        raise ValueError("direction must be 'down' or 'up'")
    steps = min(int(steps), depth)
    base, extra = divmod(depth, steps)
    bands, row = [], 0
    for i in range(steps):
        count = base + (1 if i < extra else 0)
        bands.append(range(row, row + count))
        row += count
    if direction == "up":
        bands.reverse()
    return bands


def _row_fill(rows, cols, char):
    """One protected field per row, filling every cell after the attribute.

    A run of five or more of ``char`` compacts to RA when the field is rendered.
    """
    if cols < 2:
        raise ValueError("transition needs a screen at least 2 columns wide")
    return [Text(row, 0, char * (cols - 1)) for row in rows]


def _transition(screen, dest, groups, *, color, session, bgcolor):
    """One locked partial Write per group, then ``dest`` as a full screen.

    The last record is ``dest.render()``: Erase/Write, or Erase/Write Alternate
    when ``dest.alternate`` is set. Its WCC restores the keyboard.
    :func:`session.play_frames` keeps that bit on the last frame and clears it
    on every earlier one.
    """
    frames = [
        screen.render_partial(
            items, color=color, session=session, bgcolor=bgcolor,
            keyboard_restore=False)
        for items in groups if items
    ]
    frames.append(dest.render(color=color, session=session, bgcolor=bgcolor))
    return frames


def wipe(screen, dest, *, steps=4, fill=" ", direction="down",
         color=False, session=None, bgcolor=None):
    """Blank ``screen`` in bands of RA fills, then show ``dest``.

    Each band is one plain Write. ``down`` covers rows from the top; ``up``
    from the bottom. The last record is the destination screen.
    """
    if len(fill) != 1:
        raise ValueError("wipe fill must be a single character")
    groups = [_row_fill(band, screen.width, fill)
              for band in _bands(screen.depth, steps, direction)]
    return _transition(screen, dest, groups, color=color, session=session,
                       bgcolor=bgcolor)


def _scroll_band(dest, rows, cols):
    """Destination items on ``rows``, with a space fill on rows that have none."""
    wanted = set(rows)
    found = set()
    items = []
    for item in dest.items:
        row = getattr(item, "row", None)
        if row in wanted:
            items.append(item)
            found.add(row)
    blanks = [row for row in rows if row not in found]
    return _row_fill(blanks, cols, " ") + items


def scroll(screen, dest, *, steps=4, direction="up",
           color=False, session=None, bgcolor=None):
    """Reveal ``dest`` one band of rows at a time, then show it whole.

    ``up`` brings the bottom rows in first; ``down`` the top. A row the
    destination leaves empty is an RA space fill, so each band is a Write
    even when that slice of ``dest`` has no items. The last record is the
    full destination screen.
    """
    groups = [_scroll_band(dest, band, screen.width)
              for band in _bands(screen.depth, steps, direction)]
    return _transition(screen, dest, groups, color=color, session=session,
                       bgcolor=bgcolor)


def dissolve(screen, dest, *, passes=2, fill=" ",
             color=False, session=None, bgcolor=None):
    """Blank interleaved rows with RA fills, then show ``dest``.

    Pass 0 fills rows 0, ``passes``, …; pass 1 fills the next residue, and so
    on. The last record is the destination screen.
    """
    if passes < 1:
        raise ValueError("dissolve needs at least one pass")
    if len(fill) != 1:
        raise ValueError("dissolve fill must be a single character")
    depth = screen.depth
    if depth < 1:
        raise ValueError("transition needs a screen with rows")
    passes = min(int(passes), depth)
    groups = [_row_fill(range(p, depth, passes), screen.width, fill)
              for p in range(passes)]
    return _transition(screen, dest, groups, color=color, session=session,
                       bgcolor=bgcolor)


def addressable_canvas(model):
    """``(rows, cols)`` this terminal can actually address (#409).

    ``alt_rows`` / ``alt_cols`` are the type-string alternate size, or the
    Query usable area once ``query_terminal`` has folded a reply in. That fold
    already refuses a product past :data:`MAX_ADDRESSABLE_CELLS` (#348). A
    model that still carries a larger report is refused here too: the
    type-string geometry is kept and a warning is logged, so a render cannot
    raise or encode a raw ``0xFF`` address. ``None`` is the 24x80 default.
    """
    if model is None:
        return 24, 80
    rows, cols = model.alt_rows, model.alt_cols
    if rows >= 1 and cols >= 1 and rows * cols <= MAX_ADDRESSABLE_CELLS:
        return rows, cols
    known = _TYPE_GEOMETRY.get(getattr(model, "model", 2), (24, 80))
    if rows >= 1 and cols >= 1 and rows * cols > MAX_ADDRESSABLE_CELLS:
        logger.warning(
            "usable area %sx%s exceeds 12-bit addressing (%s > %s cells) "
            "— keeping %sx%s",
            cols, rows, rows * cols, MAX_ADDRESSABLE_CELLS, known[1], known[0],
        )
    return known


def _flip_geometry(model):
    """``(rows, cols, alternate)`` for an instant cut.

    The size is :func:`addressable_canvas`: models 3/4/5 (and a Query usable
    area inside the 12-bit cap) select Erase/Write Alternate. Model 2's
    alternate equals the 24x80 default, so the cut stays a normal Erase/Write.
    ``None`` is model 2. An oversize report keeps the type-string geometry.
    """
    if model is None:
        return 24, 80, False
    rows, cols = addressable_canvas(model)
    if rows > model.default_rows or cols > model.default_cols:
        return rows, cols, True
    return model.default_rows, model.default_cols, False


def page_flip(screen, model=None, *, color=False, session=None, bgcolor=None):
    """Render ``screen`` on the model's presentation space and return the record.

    A larger alternate size selects Erase/Write Alternate and sizes buffer
    addresses by that geometry (``screen.width`` / ``screen.depth`` /
    ``screen.alternate`` are updated to match). That size is the Query usable
    area when it fits in 12-bit addressing, otherwise the type-string geometry.
    Model 2 degrades to Erase/Write on the 24x80 default space. The WCC
    restores the keyboard: this is one screen, not an intermediate frame.
    """
    rows, cols, alternate = _flip_geometry(model)
    screen.width, screen.depth, screen.alternate = cols, rows, alternate
    return screen.render(color=color, session=session, bgcolor=bgcolor)


def _span(item):
    """``(row, first_col, last_col)`` occupied by ``item``, or None.

    ``first_col`` is the field-attribute column. ``last_col`` is the last
    cell the item paints: the last glyph, the last character, or a field's
    protected terminator.
    """
    row = getattr(item, "row", None)
    col = getattr(item, "col", None)
    if row is None or col is None:
        return None
    codes = getattr(item, "codes", None)
    if codes is not None:
        return row, col, col + len(codes)
    text = getattr(item, "text", None)
    if text is not None:
        extra = len(getattr(item, "designator", None) or "")
        return row, col, col + len(text) + extra
    length = getattr(item, "length", None)
    if length is not None:
        end = col + length
        if getattr(item, "terminator", False):
            end += 1
        return row, col, end
    return row, col, col


def _moved(item, drow, dcol, rows, cols):
    """The item shifted by ``(drow, dcol)``, or None if it leaves the canvas."""
    if getattr(item, "row", None) is None or getattr(item, "col", None) is None:
        return item
    row = item.row + drow
    col = item.col + dcol
    if not (0 <= row < rows and 0 <= col < cols):
        return None
    if drow == 0 and dcol == 0:
        return item
    try:
        return dataclasses.replace(item, row=row, col=col)
    except TypeError:
        return item


def _title_on_edge(row, box_col, box_w, title):
    """``WINTITLE`` centered on the top edge, between the two corners.

    The attribute byte is a gap in the rule; the label is a space, the
    title, and a space. None when the edge has no room for it.
    """
    title = " ".join((title or "").split())
    if not title:
        return None
    label = " " + title + " "
    # Glyph columns run box_col+1 .. box_col+box_w. The corners are the ends.
    avail_left = box_col + 2
    avail = box_w - 2
    need = 1 + len(label)
    if need > avail:
        room = avail - 1
        if room < 1:
            return None
        label = label[:room]
        need = 1 + len(label)
    start = avail_left + (avail - need) // 2
    return Text(row, start, label, DisplayIntensity.HIGH)


def _shift_maps(screen, drow, dcol):
    """Keep cursor and point-and-shoot maps on the shifted items."""
    if not drow and not dcol:
        return
    for choice in screen.action_bar:
        if "row" in choice:
            choice["row"] += drow
        if "col" in choice:
            choice["col"] += dcol
    if screen.selection_rows:
        screen.selection_rows = {
            row + drow: value for row, value in screen.selection_rows.items()
        }
    if screen.ps_rows:
        screen.ps_rows = {
            row + drow: value for row, value in screen.ps_rows.items()
        }
    if screen.cursor_at is not None:
        screen.cursor_at = (screen.cursor_at[0] + drow, screen.cursor_at[1] + dcol)


def frame_window(screen, rows=None, cols=None):
    """Center a ``WINDOW=YES`` panel in a GE box on a ``rows``×``cols`` space.

    The border is :func:`box` (Graphic Escape corners and rules, not field
    outlining). ``window_title`` is written on the top edge. Existing items
    are shifted so they sit inside the box, and the screen's width and depth
    become the presentation space so a partial Write addresses that buffer.
    A second call does not move the frame again.

    A screen that is not a window is returned untouched, so a bundled panel
    keeps the bytes it rendered before. ``rows`` and ``cols`` default to the
    screen's own size. Pass the space the pop-up covers — the menu's 24×80,
    or :func:`addressable_canvas` when that screen is already the alternate
    canvas. This does not erase: the caller sends ``screen.items`` with
    ``render_partial``, which leaves the surrounding panel on the glass.
    """
    if not getattr(screen, "window", False) or getattr(screen, "_window_framed", False):
        return screen
    rows = screen.depth if rows is None else rows
    cols = screen.width if cols is None else cols
    if rows < 2 or cols < 3:
        return screen

    spans = [span for span in (_span(item) for item in screen.items) if span]
    title = " ".join((getattr(screen, "window_title", None) or "").split())
    if spans:
        r0 = min(span[0] for span in spans)
        r1 = max(span[0] for span in spans)
        c0 = min(span[1] for span in spans)
        c1 = max(span[2] for span in spans)
        content_h = r1 - r0 + 1
        content_w = c1 - c0 + 1
    else:
        r0 = c0 = 0
        content_h, content_w = 1, 1

    # +3: left glyph, the content, and the right edge's attribute cell, which
    # must not land on the last content column. A title needs len+7, the
    # same minimum the group-box edge uses.
    box_w = max(content_w + 3, (len(title) + 7) if title else 0, 4)
    box_h = max(content_h + 2, 3)
    if box_w + 1 > cols:
        box_w = cols - 1
    if box_h > rows:
        box_h = rows
    if box_w < 2 or box_h < 2:
        return screen

    foot = box_w + 1
    box_col = max(0, (cols - foot) // 2)
    if box_col + foot > cols:
        box_col = max(0, cols - foot)
    box_row = max(0, (rows - box_h) // 2)
    if spans:
        drow = (box_row + 1) - r0
        dcol = (box_col + 2) - c0
    else:
        drow = dcol = 0

    shifted = []
    command = screen.command_field
    screen.command_field = None
    for item in screen.items:
        new = _moved(item, drow, dcol, rows, cols)
        if new is None:
            continue
        if command is item:
            screen.command_field = new
        shifted.append(new)
    _shift_maps(screen, drow, dcol)

    fills = []
    if box_h > 2 and box_w > 2:
        # Spaces under the interior. Painted before the border, so the
        # vertical rules replace the cells on the edge and the content
        # replaces the cells it occupies. The run stops before the right glyph.
        blank = " " * (box_w - 2)
        for row in range(box_row + 1, box_row + box_h - 1):
            fills.append(Text(row, box_col + 1, blank))
    border = box(box_row, box_col, box_w, box_h, role="rule")
    heading = _title_on_edge(box_row, box_col, box_w, title)
    screen.items = fills + border + shifted + ([heading] if heading else [])
    screen.width = cols
    screen.depth = rows
    screen._window_framed = True
    return screen


def attention_frames(screen, item, *, alarm=True, highlight=Highlight.BLINK,
                     color=False, session=None, bgcolor=None,
                     partial=False, cursor_at=None, pulse=None, steps=2):
    """Records that call attention to ``item``.

    The first record paints the message — the whole ``screen``, or just
    ``item`` when ``partial`` is set — and carries the WCC alarm bit when
    ``alarm`` is set. An alarm also sets ``item.highlight`` to ``highlight``
    (blink, or reverse). A quiet message is not highlighted and does not beep.

    ``pulse`` appends two or three Modify Field frames (#406). They change
    the highlight and, on a colour terminal, the colour, and they contain no
    field data, so the message text stays. ``pulse`` defaults to on when
    ``alarm`` and ``color`` are both set. Otherwise the result is that one
    record: the alarm and the highlight are still there, and its WCC restores
    the keyboard. :func:`session.play_frames` restores the keyboard on the
    last frame when the pulse is played.
    """
    if pulse is None:
        pulse = bool(alarm and color)
    else:
        pulse = bool(pulse) and bool(alarm)
    if alarm:
        screen.sound_alarm = True
        if highlight is not None:
            item.highlight = highlight
        # A colour pulse has to put the original colour back. A message with
        # none yet is painted red, the same as a logon error, so the last
        # frame has a colour to restore.
        if pulse and color and getattr(item, "color", None) is None:
            item.color = Color.RED
    else:
        screen.sound_alarm = False
    if not partial and item not in screen.items:
        screen.add(item)

    if partial:
        first = screen.render_partial(
            [item], cursor_at=cursor_at, color=color, session=session,
            bgcolor=bgcolor, sound_alarm=bool(alarm))
    else:
        first = screen.render(color=color, session=session, bgcolor=bgcolor)
    if not pulse:
        return [first]
    if steps not in (2, 3):
        raise ValueError("attention pulse is 2 or 3 frames")

    yellow = Color.YELLOW if color else None
    white = Color.WHITE if color else None
    rest = item.color if color else None
    resting = item.highlight or Highlight.BLINK
    phases = [(Highlight.REVERSE, yellow)]
    if steps == 3:
        phases.append((Highlight.BLINK, white))
    phases.append((resting, rest))
    frames = [first]
    for hl, fg in phases:
        frames.append(screen.render_modify(
            [item], highlight=hl, color=fg, keyboard_restore=False,
            sound_alarm=False, session=session, bgcolor=bgcolor))
    return frames


@dataclasses.dataclass(frozen=True)
class Pane:
    """One GE-framed region of a fake split (#413).

    ``row``, ``col``, ``width``, and ``height`` are the box, in the same
    units as :func:`box`. ``inner`` is ``(row, col, rows, cols)``: the cells
    inside the border, where a partial Write may paint. ``frame`` is the
    Graphic Escape items that draw the box.
    """

    row: int
    col: int
    width: int
    height: int
    inner: tuple
    frame: tuple


def _pane(row, col, width, height, kw):
    return Pane(
        row, col, width, height,
        (row + 1, col + 2, height - 2, width - 3),
        tuple(box(row, col, width, height, **kw)),
    )


def split_view(row, col, width, height, *, axis="vertical", gap=1, **kw):
    """Two GE boxes in the one implicit partition.

    Returns ``(first, second)``: side by side when ``axis`` is ``"vertical"``
    (the default), stacked when it is ``"horizontal"``. ``width`` and
    ``height`` are the outer rectangle in the same units as :func:`box`.
    ``gap`` is the blank cells between the boxes. Each box is :func:`box`
    (Graphic Escape corners and rules, the same path as a GRPBOX). ``kw`` is
    passed through to those items (colour, role, …).

    The right-hand or lower pane gets the extra row or column when the count
    is odd. Each interior is at least one row and two columns, so a field
    attribute and one character fit. The interiors are empty: fill one with
    :func:`pane_text` and send it with :func:`render_pane`. That Write
    addresses only that pane. Nothing on this path emits Create, Activate,
    or Destroy Partition — x3270 cannot show those as a split (#307).
    """
    if axis not in ("vertical", "horizontal"):
        raise ValueError("axis must be 'vertical' or 'horizontal'")
    if gap < 0:
        raise ValueError("split gap must be >= 0")
    if axis == "vertical":
        # The second attribute column sits in the outer glyph span, hence
        # the extra ``- 1``. A box of width 5 has one content character.
        usable = width - gap - 1
        if height < 3 or usable < 10:
            raise ValueError("split view is too small for two panes")
        first = usable // 2
        specs = (
            (row, col, first, height),
            (row, col + first + gap + 1, usable - first, height),
        )
    else:
        usable = height - gap
        if width < 5 or usable < 6:
            raise ValueError("split view is too small for two panes")
        first = usable // 2
        specs = (
            (row, col, width, first),
            (row + first + gap, col, width, usable - first),
        )
    return tuple(_pane(*spec, kw) for spec in specs)


def pane_text(pane, lines, **kw):
    """Protected lines that fill ``pane``'s interior, one field per row.

    ``lines`` is a string or a sequence of strings. The field attribute sits
    on the first inner column. Each line is padded or truncated to the
    remaining columns, so a later :func:`render_pane` of those rows replaces
    the previous characters instead of leaving a tail. Lines past the
    interior are dropped. ``kw`` is passed to each :class:`Text`.
    """
    if isinstance(lines, str):
        lines = lines.splitlines() or [""]
    irow, icol, irows, icols = pane.inner
    if irows < 1 or icols < 2:
        raise ValueError("pane interior has no room for text")
    width = icols - 1
    items = []
    for i, line in enumerate(lines):
        if i >= irows:
            break
        text = str(line)
        if len(text) > width:
            text = text[:width]
        else:
            text = text.ljust(width)
        items.append(Text(irow + i, icol, text, **kw))
    return items


def _pane_holds(pane, item):
    """True when ``item``'s attribute and data stay inside the interior."""
    span = _span(item)
    if span is None:
        return False
    row, first, last = span
    irow, icol, irows, icols = pane.inner
    return (irow <= row < irow + irows
            and icol <= first and last < icol + icols)


def render_pane(screen, pane, items, **kw):
    """A plain Write of ``items``, every one inside ``pane``.

    An item that would paint outside the inner rectangle is rejected, which
    keeps the other pane out of the record. The record is
    :meth:`screen.Screen.render_partial`: no erase, and no partition
    structured field. ``kw`` is passed through (``color``, ``session``,
    ``keyboard_restore``, …).
    """
    items = list(items)
    if any(not _pane_holds(pane, item) for item in items):
        raise ValueError("item falls outside the pane")
    return screen.render_partial(items, **kw)
