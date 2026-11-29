"""attention(): alarm, blink or reverse, and an optional Modify Field pulse.

An error that should alarm sets the WCC alarm bit and highlights the message.
A colour terminal then plays two or three Modify Field frames that change the
highlight and colour and do not rewrite the text; the last frame restores the
keyboard. With no colour (no Modify Field) or with the scheduler skipped, that
one alarm record is the whole thing. INFO and other non-alarm messages stay
quiet (#412).
"""
import pytest

import session
from ds3270 import SessionContext, to_ebcdic
from dtl import load_messages, load_panel
from effects import attention_frames
from screen import (
    XA_FOREGROUND, XA_HIGHLIGHT, MF, WRITE, Color, DisplayIntensity, Highlight,
    Screen, Text,
)
from test_session import ENTER, ERASE_WRITE, FakeTransport
from session import ISPF_OPTION_ADDR, LOGON_PASSWORD_ADDR, LOGON_USERID_ADDR


@pytest.fixture(autouse=True)
def _no_pulse_delay(monkeypatch):
    """The pulse is timed with time.sleep. Looked up at the call, so this
    stops the suite paying for the gap."""
    monkeypatch.setattr(session.time, "sleep", lambda _delay: None)


def _wcc(record):
    return record[1]


def test_alarm_sets_the_wcc_bit_and_blinks_the_message():
    screen = Screen()
    item = Text(3, 4, "BAD PASSWORD", color=Color.RED)
    screen.add(item)
    frames = attention_frames(screen, item, alarm=True, color=True, pulse=False)
    assert len(frames) == 1
    record = frames[0]
    assert record[0] == ERASE_WRITE
    assert _wcc(record) & 0x04                 # sound alarm
    assert _wcc(record) & 0x02                 # keyboard restored; nothing follows
    assert bytes([XA_HIGHLIGHT, Highlight.BLINK.value]) in record
    assert bytes([XA_FOREGROUND, Color.RED.value]) in record
    assert to_ebcdic("BAD PASSWORD") in record
    assert MF not in record
    assert item.highlight is Highlight.BLINK


def test_reverse_is_the_highlight_when_asked():
    screen = Screen()
    item = Text(1, 1, "LOOK")
    record = attention_frames(
        screen, item, alarm=True, highlight=Highlight.REVERSE,
        color=True, pulse=False)[0]
    assert bytes([XA_HIGHLIGHT, Highlight.REVERSE.value]) in record
    assert bytes([XA_HIGHLIGHT, Highlight.BLINK.value]) not in record
    assert _wcc(record) & 0x04


def test_info_message_does_not_sound_the_alarm_or_blink():
    # MessageCatalog.alarm: INFO does not beep, and alarm=no wins over CRITICAL.
    cat = load_messages(
        '<msgmbr name="M">'
        '<msg msgid="I" msgtype="INFO">all quiet</msg>'
        '<msg msgid="Q" msgtype="CRITICAL" alarm="no">no beep</msg>'
        '</msgmbr>'
    )
    assert not cat.alarm("I") and not cat.alarm("Q")
    transport = FakeTransport([])
    session.send_tso_logon(
        transport, cat.format("I"), alarm=cat.alarm("I"),
        ctx=SessionContext(color=True))
    assert len(transport.sent) == 1
    assert not (_wcc(transport.sent[0]) & 0x04)
    assert bytes([XA_HIGHLIGHT, Highlight.BLINK.value]) not in transport.sent[0]
    assert to_ebcdic("all quiet") in transport.sent[0]


def test_no_modify_field_is_one_alarming_record():
    """Mono has no extended highlight to pulse. The alarm still sounds."""
    screen = Screen()
    item = Text(2, 2, "NEED USERID")
    frames = attention_frames(screen, item, alarm=True, color=False, pulse=False)
    assert len(frames) == 1
    record = frames[0]
    assert _wcc(record) & 0x04
    assert _wcc(record) & 0x02
    assert MF not in record
    assert XA_HIGHLIGHT not in record           # mono drops the extended highlight
    assert to_ebcdic("NEED USERID") in record


def test_no_scheduler_sends_only_the_alarm_record():
    """play=False skips the pulse. The alarm, the blink, and the keyboard
    restore are all on the one record that paints the text."""
    transport = FakeTransport([])
    screen = Screen()
    item = Text(4, 1, "STILL HERE", color=Color.RED)
    screen.add(item)
    session.attention(
        transport, screen, item, alarm=True, color=True, pulse=True, play=False)
    assert len(transport.sent) == 1
    record = transport.sent[0]
    assert _wcc(record) & 0x04
    assert _wcc(record) & 0x02
    assert bytes([XA_HIGHLIGHT, Highlight.BLINK.value]) in record
    assert to_ebcdic("STILL HERE") in record
    assert MF not in record


def test_pulse_changes_highlight_and_colour_without_rewriting_the_text():
    screen = Screen()
    item = Text(5, 2, "ATTENTION", color=Color.RED)
    screen.add(item)
    frames = attention_frames(screen, item, alarm=True, color=True, pulse=True, steps=2)
    assert len(frames) == 3                    # the text, then two Modify Field frames
    assert to_ebcdic("ATTENTION") in frames[0]
    assert _wcc(frames[0]) & 0x04
    assert bytes([XA_HIGHLIGHT, Highlight.BLINK.value]) in frames[0]
    for frame in frames[1:]:
        assert frame[0] == WRITE
        assert MF in frame
        assert to_ebcdic("ATTENTION") not in frame
        assert not (_wcc(frame) & 0x04)        # the alarm already sounded
        assert not (_wcc(frame) & 0x02)        # locked until play_frames' last frame
    # Reverse/yellow, then back to blink/red. The text is not in either.
    assert bytes([XA_HIGHLIGHT, Highlight.REVERSE.value]) in frames[1]
    assert bytes([XA_FOREGROUND, Color.YELLOW.value]) in frames[1]
    assert bytes([XA_HIGHLIGHT, Highlight.BLINK.value]) in frames[2]
    assert bytes([XA_FOREGROUND, Color.RED.value]) in frames[2]


def test_three_frame_pulse_uses_a_third_colour():
    screen = Screen()
    item = Text(0, 1, "PULSE", color=Color.RED)
    frames = attention_frames(screen, item, alarm=True, color=True, pulse=True, steps=3)
    assert len(frames) == 4
    assert bytes([XA_FOREGROUND, Color.YELLOW.value]) in frames[1]
    assert bytes([XA_FOREGROUND, Color.WHITE.value]) in frames[2]
    assert bytes([XA_HIGHLIGHT, Highlight.BLINK.value]) in frames[2]
    assert bytes([XA_FOREGROUND, Color.RED.value]) in frames[3]
    assert all(to_ebcdic("PULSE") not in frame for frame in frames[1:])
    with pytest.raises(ValueError):
        attention_frames(screen, item, alarm=True, color=True, pulse=True, steps=1)


def test_played_pulse_restores_the_keyboard_on_the_last_frame():
    transport = FakeTransport([])
    screen = Screen()
    item = Text(6, 1, "HEAR THIS", color=Color.RED)
    session.attention(transport, screen, item, alarm=True, color=True, pulse=True)
    records = transport.sent
    assert len(records) == 3
    assert [_wcc(rec) & 0x02 for rec in records] == [0, 0, 0x02]
    assert _wcc(records[0]) & 0x04
    assert to_ebcdic("HEAR THIS") in records[0]
    assert all(to_ebcdic("HEAR THIS") not in rec for rec in records[1:])
    assert all(MF in rec for rec in records[1:])


def test_colour_logon_error_blinks_and_alarms():
    transport = FakeTransport([])
    session.send_tso_logon(
        transport, "BAD PASSWORD", alarm=True, ctx=SessionContext(color=True))
    paint = transport.sent[0]
    assert paint[0] == ERASE_WRITE
    assert _wcc(paint) & 0x04
    assert not (_wcc(paint) & 0x02)            # locked until the pulse ends
    assert bytes([XA_HIGHLIGHT, Highlight.BLINK.value]) in paint
    assert bytes([XA_FOREGROUND, Color.RED.value]) in paint
    assert to_ebcdic("BAD PASSWORD") in paint
    assert len(transport.sent) == 3
    assert transport.sent[-1][1] & 0x02
    assert all(to_ebcdic("BAD PASSWORD") not in rec for rec in transport.sent[1:])


def test_mono_logon_error_is_one_alarm_and_keeps_the_plain_text():
    """A mono terminal cannot blink. The record matches the pre-attention
    shape: the message, the alarm bit, no Modify Field."""
    msg = session._messages().format("IKJ56425I", USERID="IBMUSER")
    transport = FakeTransport([])
    session.send_tso_logon(transport, msg, alarm=True)
    assert len(transport.sent) == 1
    expected = load_panel("logon")
    col = max(0, (80 - len(msg)) // 2)
    # HIGH intensity, no extended highlight — blink is not on the mono wire.
    expected.add(Text(19, col, msg, DisplayIntensity.HIGH))
    expected.sound_alarm = True
    assert transport.sent[0] == expected.render()
    assert MF not in transport.sent[0]


def test_menu_error_partial_pulses_without_rewriting_the_text():
    transport = FakeTransport([])
    screen = load_panel("ispf", ZUSER="IBMUSER ", ZTIME="12:00")
    session._update_menu_message(
        transport, screen, "INVALID OPTION: ZZ", ctx=SessionContext(color=True))
    paint = transport.sent[0]
    assert paint[0] == WRITE
    assert _wcc(paint) & 0x04
    assert not (_wcc(paint) & 0x02)
    assert bytes([XA_HIGHLIGHT, Highlight.BLINK.value]) in paint
    assert to_ebcdic("INVALID OPTION: ZZ") in paint
    assert len(transport.sent) == 3
    assert transport.sent[-1][1] & 0x02
    assert all(to_ebcdic("INVALID OPTION: ZZ") not in rec for rec in transport.sent[1:])
    assert all(rec[0] == WRITE for rec in transport.sent)


def test_mono_menu_error_stays_one_alarming_write():
    transport = FakeTransport([])
    screen = load_panel("ispf", ZUSER="IBMUSER ", ZTIME="12:00")
    session._update_menu_message(transport, screen, "INVALID OPTION: ZZ")
    assert len(transport.sent) == 1
    record = transport.sent[0]
    assert record[0] == WRITE
    assert _wcc(record) & 0x04
    assert _wcc(record) & 0x02
    assert not (_wcc(record) & 0x01)           # MDTs left alone
    assert to_ebcdic("INVALID OPTION: ZZ") in record
    assert MF not in record


def test_run_bad_password_still_alarms_and_a_colour_session_blinks(monkeypatch):
    monkeypatch.setattr(session.time, "sleep", lambda _delay: None)
    mono = FakeTransport([
        (ENTER, {LOGON_USERID_ADDR: "IBMUSER", LOGON_PASSWORD_ADDR: "WRONG"}, 0),
    ])
    session.run(mono)
    assert len(mono.sent) == 2                 # logon, then one alarm record
    assert _wcc(mono.sent[1]) & 0x04
    assert MF not in mono.sent[1]

    colour = FakeTransport([
        (ENTER, {LOGON_USERID_ADDR: "IBMUSER", LOGON_PASSWORD_ADDR: "WRONG"}, 0),
    ])
    session.run(colour, ctx=SessionContext(color=True))
    # logon, the blinking error, and two Modify Field frames.
    assert len(colour.sent) == 4
    assert _wcc(colour.sent[1]) & 0x04
    assert bytes([XA_HIGHLIGHT, Highlight.BLINK.value]) in colour.sent[1]
    msg = session._messages().format("IKJ56425I", USERID="IBMUSER")
    assert to_ebcdic(msg) in colour.sent[1]
    assert to_ebcdic(msg) not in colour.sent[2]
    assert to_ebcdic(msg) not in colour.sent[3]
    assert colour.sent[-1][1] & 0x02


def test_invalid_option_on_a_mono_menu_is_still_one_partial_write():
    transport = FakeTransport([
        (ENTER, {LOGON_USERID_ADDR: "IBMUSER", LOGON_PASSWORD_ADDR: "SYS1"}, 0),
        (ENTER, {ISPF_OPTION_ADDR: "ZZ"}, 0),
    ])
    session.run(transport)
    assert len(transport.sent) == 3
    patch = transport.sent[2]
    assert patch[0] == WRITE
    assert _wcc(patch) & 0x04
    assert to_ebcdic("INVALID OPTION: ZZ") in patch
    assert MF not in patch
