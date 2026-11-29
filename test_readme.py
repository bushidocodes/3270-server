"""README claims that drifted from the tree (#378).

``screens.py`` was retired, the session loop lives in ``session.py``, the View
sample must quote the real ``panels/ispf.dtl`` header, and the DTL conformance
figure must match ``RENDER_BASELINE``.
"""
import os
import re

from test_dtl_examples import EXAMPLE_FILES, RENDER_BASELINE

_ROOT = os.path.dirname(os.path.abspath(__file__))

# session._show_browse on the 24x80 default space: row 0 is the status line,
# the last row is the footer, and each content line is clipped to cols - 1.
_BROWSE_ROWS, _BROWSE_COLS = 24, 80


def _readme():
    with open(os.path.join(_ROOT, "README.md"), encoding="utf-8") as fh:
        return fh.read()


def _project_structure(readme):
    match = re.search(r"## Project structure\n+```\n(.*?)```", readme, re.S)
    assert match, "project structure block missing"
    return match.group(1)


def _structure_names(block):
    names = []
    for line in block.splitlines():
        # Continuation lines of a wrapped entry, and the indented panels/ files.
        if not line.strip() or line[0] == " ":
            continue
        names.append(line.split("—", 1)[0].strip())
    return names


def test_project_structure_lists_session_not_retired_screens():
    """The listing names the module that owns the session loop, not screens.py."""
    block = _project_structure(_readme())
    names = _structure_names(block)
    assert "screens.py" not in names
    assert "session.py" in names
    entry = next(line for line in block.splitlines() if line.startswith("session.py"))
    assert "send_tso_logon" in entry
    assert "send_ispf_menu" in entry


def test_readme_does_not_cite_retired_screen_builders():
    """No remaining claim that screens.py still builds the panels."""
    text = _readme()
    assert "screens.py" not in text
    assert "build_ispf_menu" not in text


def _browse_sample(readme):
    match = re.search(
        r"```\n(BROWSE    ISPF\.ISPPLIB\(ISPF\).*?)\n```",
        readme,
        re.S,
    )
    assert match, "View/Browse sample missing"
    return match.group(1).splitlines()


def _ispf_source_lines():
    path = os.path.join(_ROOT, "panels", "ispf.dtl")
    with open(path, encoding="utf-8") as fh:
        return fh.read().splitlines()


def test_browse_sample_quotes_ispf_header_and_real_length():
    """The View sample's source lines are the real panels/ispf.dtl header."""
    lines = _browse_sample(_readme())
    source = _ispf_source_lines()
    # Status line, quoted source (with a visual skip), footer.
    quoted = [ln for ln in lines[1:-1] if ln != "  ..."]
    assert quoted == source[: len(quoted)]
    assert quoted[0] == source[0]
    assert any(ln.startswith("<!--") for ln in quoted)

    line_width = _BROWSE_COLS - 1
    title = (
        "BROWSE    ISPF.ISPPLIB(ISPF)".ljust(_BROWSE_COLS - 25) + "Line 00000001"
    )[:line_width]
    shown_end = min(_BROWSE_ROWS - 2, len(source))
    foot = (
        f"Lines 1-{shown_end} of {len(source)}     PF7=Up  PF8=Down  PF3=Exit"
    )[:line_width]
    assert lines[0] == title
    assert lines[-1] == foot


def test_conformance_figure_matches_render_baseline():
    """The corpus count in the README is the live baseline, not a stale fraction."""
    readme = _readme()
    section = readme.split("### Conformance corpus", 1)[1].split("###", 1)[0]
    assert "RENDER_BASELINE" in section
    match = re.search(r"\*\*(\d+)\*\* of (\d+)", section)
    assert match, "conformance section does not state a renderable/total count"
    assert int(match.group(1)) == RENDER_BASELINE
    assert int(match.group(2)) == len(EXAMPLE_FILES)
