"""Server diagnostics go through the logging module, with levels (#382).

Record hex dumps are DEBUG, so a normal run can silence them. Connection
lifecycle is INFO. A client that blows the buffer cap, or a TN3270E record
that is still failing after the retransmit cap, is a WARNING. ``--verbose``
(and ``TN3270_VERBOSE``) selects DEBUG.
"""
import logging
from unittest.mock import MagicMock

import pytest

import server
from server import (
    E_DT_RESPONSE,
    MAX_BUFFER_SIZE,
    QR_REPLY_MODES,
    TN3270EStream,
    TerminalModel,
    _RESPONSE_MAX_RETRIES,
    read_record,
    request_reply_mode,
)

LOGGER = "tn3270.server"


@pytest.fixture(autouse=True)
def _restore_server_logger():
    log = logging.getLogger(LOGGER)
    saved = (log.level, log.propagate, list(log.handlers))
    yield
    log.setLevel(saved[0])
    log.propagate = saved[1]
    log.handlers[:] = saved[2]


def _colour_model():
    return TerminalModel(
        "IBM-3279-2-E", 2, 24, 80,
        extended=True, color=True,
        query_caps=frozenset({QR_REPLY_MODES}),
    )


def test_record_hex_dump_is_debug_and_silent_at_info(caplog, capsys):
    """An outbound record's hex dump is DEBUG, and never written with print()."""
    sock = MagicMock()
    model = _colour_model()

    caplog.set_level(logging.INFO, logger=LOGGER)
    request_reply_mode(sock, model)
    assert sock.sendall.called
    assert not any("TX:" in r.getMessage() for r in caplog.records)
    captured = capsys.readouterr()
    assert "TX:" not in captured.out
    assert "TX:" not in captured.err

    caplog.clear()
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    request_reply_mode(sock, model)
    dumps = [r for r in caplog.records if r.getMessage().startswith("TX:")]
    assert dumps
    assert all(r.levelno == logging.DEBUG for r in dumps)
    captured = capsys.readouterr()
    assert "TX:" not in captured.out


def test_buffer_overrun_is_a_warning(caplog, capsys):
    """Blowing the receive cap closes the connection and logs a WARNING."""
    sock = MagicMock()
    sock.recv.return_value = b"x" * (MAX_BUFFER_SIZE + 1)
    caplog.set_level(logging.INFO, logger=LOGGER)
    assert read_record(sock) is None
    warnings = [r for r in caplog.records if "buffer exceeded" in r.getMessage()]
    assert warnings
    assert all(r.levelno == logging.WARNING for r in warnings)
    captured = capsys.readouterr()
    assert "buffer exceeded" not in captured.out


def test_retransmit_give_up_is_warning_attempt_is_info(caplog):
    """A NAK retransmit is INFO; giving up after the cap is a WARNING."""
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    stream = TN3270EStream(MagicMock(), responses=True)
    stream.sendall(b"SCREEN")

    def nak(seq):
        stream.on_response(bytes([
            E_DT_RESPONSE, 0x00, 0x01,
            (seq >> 8) & 0xFF, seq & 0xFF, 0x08,
        ]))

    for seq in range(1, _RESPONSE_MAX_RETRIES + 2):
        nak(seq)

    giveups = [r for r in caplog.records if "giving up" in r.getMessage()]
    assert giveups
    assert all(r.levelno == logging.WARNING for r in giveups)
    retransmits = [r for r in caplog.records if "retransmitting" in r.getMessage()]
    assert retransmits
    assert all(r.levelno == logging.INFO for r in retransmits)
    acks = [r for r in caplog.records if "response for seq" in r.getMessage()]
    assert acks
    assert all(r.levelno == logging.DEBUG for r in acks)


def test_listen_message_is_info(caplog, monkeypatch):
    """The 'server listening' line is connection lifecycle, at INFO."""
    class _Stop(Exception):
        pass

    class _Sock:
        def setsockopt(self, *args):
            pass

        def bind(self, addr):
            pass

        def listen(self, backlog):
            pass

        def accept(self):
            raise _Stop

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(server.socket, "socket", lambda *a, **k: _Sock())
    caplog.set_level(logging.INFO, logger=LOGGER)
    with pytest.raises(_Stop):
        server.run_tn3270_server()
    listening = [r for r in caplog.records if "listening on" in r.getMessage()]
    assert listening
    assert all(r.levelno == logging.INFO for r in listening)


def test_verbose_flag_and_env_select_debug(monkeypatch):
    """Default level is INFO; --verbose and TN3270_VERBOSE select DEBUG."""
    monkeypatch.setattr(server, "run_tn3270_server", lambda **kwargs: None)
    monkeypatch.delenv("TN3270_VERBOSE", raising=False)

    server.main([])
    assert logging.getLogger(LOGGER).getEffectiveLevel() == logging.INFO

    server.main(["--verbose"])
    assert logging.getLogger(LOGGER).getEffectiveLevel() == logging.DEBUG

    monkeypatch.setenv("TN3270_VERBOSE", "1")
    server.main([])
    assert logging.getLogger(LOGGER).getEffectiveLevel() == logging.DEBUG

    monkeypatch.delenv("TN3270_VERBOSE", raising=False)
    server.main([])
    assert logging.getLogger(LOGGER).getEffectiveLevel() == logging.INFO
