"""Fake split view: two GE panes in the one implicit partition (#413).

x3270 accepts Create Partition only for partition 0 and does not implement
Activate or Destroy, so a list+detail layout cannot be a real split. The
helper draws two Graphic Escape boxes and a partial Write updates one
pane. The other pane's cells are not in that Write, and the records are
plain 3270 writes — no partition structured field.
"""
import pytest

from ds3270 import decode_buffer_addr, to_ebcdic
from effects import box, pane_text, render_pane, split_view
from screen import (
    GE, RA, SBA, SF, WRITE, ERASE_WRITE, Color, Line, Screen, Text,
)
from structured_fields import (
    WSF,
    activate_partition,
    create_partition,
    destroy_partition,
)

COLS, ROWS = 80, 24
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


def _footprint(pane):
    """Cells the box occupies: the attribute column through the last glyph."""
    return {
        (r, c)
        for r in range(pane.row, pane.row + pane.height)
        for c in range(pane.col, pane.col + pane.width + 1)
    }


def _inner_cells(pane):
    row, col, rows, cols = pane.inner
    return {(r, c) for r in range(row, row + rows) for c in range(col, col + cols)}


def _paint(grid, body, cols):
    """Apply one unescaped Write or Erase/Write to ``grid`` (a flat list)."""
    n = len(grid)
    pos = 0
    i = 2

    def put(value):
        nonlocal pos
        grid[pos] = value
        pos = (pos + 1) % n

    while i < len(body):
        b = body[i]
        if b == SBA:
            pos = decode_buffer_addr(body[i + 1], body[i + 2])
            i += 3
        elif b == SF:
            put(("fa", body[i + 1]))
            i += 2
        elif b == GE:
            put(("ge", body[i + 1]))
            i += 2
        elif b == RA:
            stop = decode_buffer_addr(body[i + 1], body[i + 2])
            i += 3
            if body[i] == GE:
                value = ("ge", body[i + 1])
                i += 2
            else:
                value = ("ch", body[i])
                i += 1
            guard = 0
            while pos != stop:
                put(value)
                guard += 1
                if guard > n:
                    raise AssertionError("RA did not terminate")
        else:
            put(("ch", b))
            i += 1


def _scene():
    """Two side-by-side panes. The left holds ALPHA / LIST, the right DETAIL."""
    screen = Screen(width=COLS, depth=ROWS)
    left, right = split_view(1, 1, 70, 10, gap=1)
    screen.items.extend(left.frame)
    screen.items.extend(right.frame)
    screen.items.extend(pane_text(left, ["ALPHA", "LIST"]))
    screen.items.extend(pane_text(right, ["DETAIL"]))
    return screen, left, right


# ── geometry: two boxes, disjoint, interiors inside ──────────────────────────

def test_vertical_split_places_two_ge_boxes_and_returns_the_interiors():
    left, right = split_view(2, 1, 40, 10, gap=1, role="rule")
    assert left.row == right.row == 2
    assert left.height == right.height == 10
    assert left.col == 1
    # The right attribute sits one gap-column past the left box's last glyph.
    assert right.col == left.col + left.width + 1 + 1
    assert right.col + right.width == 1 + 40
    assert left.width + right.width + 1 + 1 == 40
    # An odd leftover column goes to the right pane.
    odd_l, odd_r = split_view(2, 1, 41, 10, gap=1)
    assert odd_r.width == odd_l.width + 1
    assert _footprint(left).isdisjoint(_footprint(right))

    for pane in (left, right):
        assert pane.frame == tuple(box(
            pane.row, pane.col, pane.width, pane.height, role="rule"))
        assert pane.frame[0].codes[:1] == bytes([Line.TOP_LEFT.value])
        assert pane.frame[0].role == "rule"
        inner = _inner_cells(pane)
        assert inner and inner <= _footprint(pane)
        # The border glyphs are not part of the content rectangle.
        assert (pane.row, pane.col + 1) not in inner
        assert (pane.row + 1, pane.col + pane.width) not in inner
        row, col, rows, cols = pane.inner
        assert rows == pane.height - 2 and cols == pane.width - 3
        assert (row, col) == (pane.row + 1, pane.col + 2)


def test_horizontal_split_stacks_the_panes_and_the_odd_row_goes_to_the_bottom():
    top, bot = split_view(1, 2, 30, 16, axis="horizontal", gap=1)
    assert top.col == bot.col == 2
    assert top.width == bot.width == 30
    assert bot.row == top.row + top.height + 1
    assert bot.row + bot.height == 1 + 16
    # 16 rows minus the gap is 15, so the bottom pane gets the extra row.
    assert bot.height == top.height + 1
    assert _footprint(top).isdisjoint(_footprint(bot))
    assert top.frame == tuple(box(top.row, top.col, top.width, top.height))
    assert bot.frame[0].codes[:1] == bytes([Line.TOP_LEFT.value])
    assert bot.frame[-1].codes[:1] == bytes([Line.BOTTOM_LEFT.value])


def test_a_touching_gap_does_not_overlap_and_a_bad_size_is_rejected():
    left, right = split_view(0, 0, 20, 6, gap=0)
    assert right.col == left.col + left.width + 1
    assert _footprint(left).isdisjoint(_footprint(right))
    for bad in (
        dict(row=0, col=0, width=10, height=6),          # no room for two interiors
        dict(row=0, col=0, width=40, height=4, axis="horizontal"),
        dict(row=0, col=0, width=40, height=10, gap=-1),
        dict(row=0, col=0, width=40, height=10, axis="diagonal"),
    ):
        with pytest.raises(ValueError):
            split_view(**bad)


# ── one partial Write updates one pane and leaves the other alone ────────────

def test_partial_write_updates_one_pane_and_leaves_the_other_bytes_alone():
    screen, left, right = _scene()
    initial = screen.render()
    # Only the first left-hand line. LIST and the right pane are not rewritten.
    update = render_pane(screen, left, pane_text(left, ["BETA"]))

    assert initial[0] == ERASE_WRITE and update[0] == WRITE
    # A partition split is a Write Structured Field (command 0xF3). Both
    # records are ordinary 3270 writes. EBCDIC '3' is also 0xF3, so the
    # check is the command and the framed SF prefixes, not a bare 0xF3.
    assert initial[0] != WSF and update[0] != WSF
    blob = initial + update
    assert activate_partition(0) not in blob
    assert destroy_partition(0) not in blob
    assert create_partition(0, 24, 80)[:4] not in blob

    full = _unescape(initial)
    part = _unescape(update)
    assert bytes([GE, Line.TOP_LEFT.value]) in full
    assert bytes([GE, Line.VERTICAL.value]) in full
    assert to_ebcdic("ALPHA") in full and to_ebcdic("DETAIL") in full
    assert to_ebcdic("BETA") in part
    assert to_ebcdic("ALPHA") not in part
    assert to_ebcdic("LIST") not in part
    assert to_ebcdic("DETAIL") not in part
    assert GE not in part                          # neither frame is redrawn

    sbas = []
    i = 0
    while i < len(part):
        if part[i] == SBA:
            addr = decode_buffer_addr(part[i + 1], part[i + 2])
            sbas.append((addr // COLS, addr % COLS))
            i += 3
        else:
            i += 1
    assert sbas
    inner = _inner_cells(left)
    other = _footprint(right) | _inner_cells(right)
    assert all(pos in inner for pos in sbas)
    assert not any(pos in other for pos in sbas)

    grid = [None] * (COLS * ROWS)
    _paint(grid, full, COLS)
    before = list(grid)
    _paint(grid, part, COLS)
    for pos in range(COLS * ROWS):
        cell = (pos // COLS, pos % COLS)
        if cell not in inner:
            assert grid[pos] == before[pos]
    assert to_ebcdic("BETA")[0] in bytes(
        cell[1] for cell in grid if cell and cell[0] == "ch")
    # The right-hand word and the second left-hand line survived the Write.
    flat = bytes(cell[1] for cell in grid if cell and cell[0] == "ch")
    assert to_ebcdic("DETAIL") in flat and to_ebcdic("LIST") in flat
    assert to_ebcdic("ALPHA") not in flat


def test_a_pane_update_rejects_an_item_that_would_touch_the_other_pane():
    screen, left, right = _scene()
    row, col, _rows, _cols = right.inner
    with pytest.raises(ValueError):
        render_pane(screen, left, [Text(row, col, "NO")])
    _irow, icol, _irows, icols = left.inner
    with pytest.raises(ValueError):
        render_pane(screen, left, [Text(left.inner[0], icol, "X" * icols)])


def test_pane_text_fills_the_interior_and_colour_stays_inside_the_pane():
    left, right = split_view(1, 1, 40, 8, color=Color.BLUE)
    assert all(item.color is Color.BLUE for item in left.frame + right.frame)
    lines = pane_text(left, "HELLO\nTHERE", color=Color.GREEN)
    assert len(lines) == 2
    _row, _col, rows, cols = left.inner
    assert len(lines) <= rows
    assert all(len(item.text) == cols - 1 for item in lines)
    assert lines[0].text.startswith("HELLO") and lines[0].color is Color.GREEN
    # A third line does not exist: the interior of a height-8 box is 6 rows,
    # but a short string is only the lines it contains. A long list is cut.
    assert len(pane_text(left, ["A"] * 20)) == rows

    screen = Screen(width=COLS, depth=ROWS)
    body = _unescape(render_pane(screen, left, lines, color=True))
    assert body[0] == WRITE
    assert to_ebcdic("HELLO") in body and to_ebcdic("THERE") in body
    assert bytes([GE, Line.TOP_LEFT.value]) not in body
