"""Animation frames: partial Writes on a timer, keyboard locked until the last.

The session is otherwise send-a-screen-then-wait-for-an-AID. ``play_frames``
sends a sequence of plain Writes (SBA + RA/GE patches) without reading an AID
between them. Intermediate frames leave the keyboard locked and, under TN3270E
CONTENTION-RESOLUTION, withhold SEND-DATA. The last frame restores the keyboard
and grants the send turn. RESPONSE acks that arrive between frames are drained
and are not delivered as input (#404).
"""
import session
from screen import (
    GE, RA, SBA, WRITE, GraphicText, Screen, Text, with_keyboard_restore,
)
from server import E_RQF_SEND_DATA, SocketTransport, TN3270EStream

ENTER = 0x7D
IAC, EOR = 0xFF, 0xEF
E_DT_RESPONSE = 0x02
E_RSF_ALWAYS_RESPONSE = 0x02


class _ClockTransport:
    """Records sends and would raise if the scheduler read an AID."""

    def __init__(self):
        self.sent = []
        self.drains = 0
        self.reads = 0

    def send(self, data, send_data=True):
        self.sent.append((bytes(data), send_data))

    def drain_responses(self):
        self.drains += 1

    def read_input(self):
        self.reads += 1
        return (ENTER, {}, 0)


class _LegacyTransport:
    """A transport from before ``send_data`` existed: ``send`` takes one argument."""

    def __init__(self):
        self.sent = []

    def send(self, data):
        self.sent.append(bytes(data))


def _frames():
    """Three partial writes: a text+RA patch, a GE rule, and the closing text.

    Rendered with the default (keyboard restored). The scheduler, not the
    caller, is what locks every frame but the last.
    """
    scr = Screen()
    return [
        scr.render_partial([Text(1, 1, "ALPHA"), Text(3, 0, "-" * 10)]),
        scr.render_partial([GraphicText.rule(5, 0, 12)]),
        scr.render_partial([Text(1, 1, "CHARLIE")]),
    ]


def test_play_frames_locks_the_keyboard_until_the_last_and_does_not_read():
    sleeps = []
    transport = _ClockTransport()
    session.play_frames(transport, _frames(), fps=10, sleep=sleeps.append)

    assert transport.reads == 0                 # no AID between frames
    assert sleeps == [0.1, 0.1]                 # pause between frames, not after
    assert transport.drains == 2                # acks drained between frames only
    assert [flag for _, flag in transport.sent] == [False, False, True]

    records = [rec for rec, _ in transport.sent]
    assert [rec[0] for rec in records] == [WRITE, WRITE, WRITE]
    # WCC: reset bit on, keyboard-restore only on the last, MDT never reset.
    assert [rec[1] & 0x02 for rec in records] == [0, 0, 0x02]
    assert all(rec[1] & 0x40 and not (rec[1] & 0x01) for rec in records)
    assert SBA in records[0] and RA in records[0]
    assert GE in records[1] and RA in records[1]   # a GE'd repeat-to-address
    assert "CHARLIE".encode("cp037") in records[2]

    # The caller accepts one AID after the sequence, not before.
    assert transport.read_input()[0] == ENTER
    assert transport.reads == 1


def _no_sleep(_delay):
    raise AssertionError("play_frames slept")


def test_play_frames_back_to_back_when_fps_is_zero():
    transport = _ClockTransport()
    session.play_frames(transport, _frames(), fps=0, sleep=_no_sleep)
    assert len(transport.sent) == 3
    assert transport.drains == 2


def test_play_frames_one_frame_unlocks_and_does_not_sleep():
    transport = _ClockTransport()
    frame = Screen().render_partial([Text(0, 0, "ONLY")], keyboard_restore=False)
    session.play_frames(transport, [frame], fps=5, sleep=_no_sleep)
    rec, send_data = transport.sent[0]
    assert send_data is True
    assert rec[1] & 0x02                        # the only frame restores the keyboard
    assert transport.drains == 0


def test_play_frames_empty_is_a_no_op():
    transport = _ClockTransport()
    session.play_frames(transport, [], fps=10, sleep=_no_sleep)
    assert transport.sent == []
    assert transport.reads == 0


def test_play_frames_sends_through_a_transport_without_send_data():
    transport = _LegacyTransport()
    session.play_frames(transport, [Screen().render_partial([Text(0, 0, "Z")])], fps=0)
    assert transport.sent[0][0] == WRITE
    assert transport.sent[0][1] & 0x02


def test_keyboard_patch_does_not_disturb_an_escaped_ff():
    # U+009F encodes to EBCDIC 0xFF, doubled on the wire. Clearing the keyboard
    # bit must not unescape that byte or shift the record.
    raw = Screen().render_partial([Text(1, 1, "\x9f")])
    assert b"\xff\xff" in raw
    locked = with_keyboard_restore(raw, False)
    assert locked[0] == WRITE and not (locked[1] & 0x02)
    assert b"\xff\xff" in locked
    assert locked.endswith(bytes([IAC, EOR]))
    assert with_keyboard_restore(locked, False) is locked   # already clear: same object
    # A record with no WCC is left untouched.
    other = bytes([0xF3, 0x00, 0x40])
    assert with_keyboard_restore(other, True) is other


def _unescape(frame):
    """Collapse one IAC-escaped record, stopping at (and dropping) IAC EOR."""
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


def _ack(seq):
    header = bytes([E_DT_RESPONSE, 0x00, 0x00, (seq >> 8) & 0xFF, seq & 0xFF, 0x00])
    return header + bytes([IAC, EOR])


def _aid():
    # 3270-DATA header, AID Enter, cursor at (0, 0).
    body = bytes([0x00, 0x00, 0x00, 0x00, 0x00, ENTER, 0xC0, 0x40])
    return body + bytes([IAC, EOR])


class _AckSock:
    """A socket that answers ALWAYS-RESPONSE records with a positive ack.

    ``recv`` raises ``BlockingIOError`` when nothing is buffered and the timeout
    is 0, which is what ``drain_responses`` needs in order to return instead of
    treating a quiet socket as a disconnect.
    """

    def __init__(self, aid_after_seq=None):
        self.sent = []
        self._in = bytearray()
        self._timeout = None
        self.aid_after_seq = aid_after_seq

    def sendall(self, data):
        self.sent.append(bytes(data))
        rec = _unescape(data)
        if len(rec) >= 5 and rec[2] == E_RSF_ALWAYS_RESPONSE:
            seq = (rec[3] << 8) | rec[4]
            self._in.extend(_ack(seq))
            if seq == self.aid_after_seq:
                self._in.extend(_aid())

    def recv(self, n):
        if self._in:
            chunk = bytes(self._in[:n])
            del self._in[:n]
            return chunk
        if self._timeout == 0:
            raise BlockingIOError
        return b""

    def settimeout(self, t):
        self._timeout = t

    def gettimeout(self):
        return self._timeout

    def close(self):
        pass


def _played(sock):
    stream = TN3270EStream(sock, responses=True, contention=True)
    transport = SocketTransport(stream)
    sleeps = []
    session.play_frames(transport, _frames(), fps=4, sleep=sleeps.append)
    return stream, transport, sleeps


def test_contention_send_data_only_on_the_last_frame_and_acks_are_drained():
    sock = _AckSock()
    stream, transport, sleeps = _played(sock)

    recs = [_unescape(raw) for raw in sock.sent]
    assert [r[1] for r in recs] == [0x00, 0x00, E_RQF_SEND_DATA]
    assert [r[2] for r in recs] == [E_RSF_ALWAYS_RESPONSE] * 3
    assert [r[5] for r in recs] == [WRITE, WRITE, WRITE]
    assert [r[6] & 0x02 for r in recs] == [0, 0, 0x02]
    assert RA in recs[0] and GE in recs[1]
    # Frames 1 and 2 were acked between frames. Frame 3's ack is still queued
    # — the scheduler does not read past the last send.
    assert 1 not in stream._pending and 2 not in stream._pending
    assert 3 in stream._pending
    assert stream.last_response[0] == 2
    assert sleeps == [0.25, 0.25]

    sock._in.extend(_aid())
    aid, _fields, cursor = transport.read_input()
    assert aid == ENTER and cursor == 0
    assert stream._pending == {}               # the last ack was not an AID
    assert stream.last_response[0] == 3


def test_an_early_aid_is_kept_but_does_not_stop_the_sequence():
    # A 3270-DATA record that shows up between frames (it shouldn't, while the
    # keyboard is locked) must not be consumed as if the scheduler were waiting,
    # and must not be dropped. The remaining frames still go out.
    sock = _AckSock(aid_after_seq=1)
    stream, transport, _sleeps = _played(sock)

    assert len(sock.sent) == 3                 # did not stop to wait after frame 1
    aid, _fields, _cursor = transport.read_input()
    assert aid == ENTER
    # The ack that arrived with that record was handled, not parsed as the AID.
    assert stream.last_response[0] == 1


def test_retransmit_of_a_locked_frame_keeps_send_data_off():
    class _Count:
        def __init__(self):
            self.records = []

        def sendall(self, data):
            self.records.append(bytes(data))

    st = TN3270EStream(_Count(), responses=True, contention=True)
    payload = bytes([WRITE, 0x40]) + b"FRAME" + bytes([IAC, EOR])
    st.sendall(payload, send_data=False)
    seq = 1
    st.on_response(bytes([E_DT_RESPONSE, 0x00, 0x01,
                          (seq >> 8) & 0xFF, seq & 0xFF, 0x08]))
    recs = [_unescape(raw) for raw in st._sock.records]
    assert len(recs) == 2                      # original + one retransmit
    assert [r[1] for r in recs] == [0x00, 0x00]
    assert recs[0][5:] == recs[1][5:]
