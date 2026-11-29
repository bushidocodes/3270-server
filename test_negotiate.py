"""Regression test for issue #27: negotiate() must drain all Telnet option
replies so the first screen arrives with no leftover negotiation bytes ahead of
the 3270 data stream.

Boots the real server in-process on an ephemeral port and drives a connection
through the shared negotiation helper, asserting the logon panel begins exactly
at the ERASE_WRITE order (0xF5) — not at a stray IAC negotiation triplet.
"""
import socket
import threading

import pytest

import server
from test_concurrent import recv_until_eor, build_aid
from tn3270_harness import negotiate

IAC = 0xFF


def _accept_loop(srv):
    """Accept on a socket this process already bound and serve each client.

    Same per-connection path as ``run_tn3270_server``, but the caller owns the
    listening socket so it can bind port 0 and read the ephemeral port back.
    """
    while True:
        try:
            conn, addr = srv.accept()
        except OSError:
            return
        threading.Thread(
            target=server._client_thread, args=(conn, addr), daemon=True,
        ).start()


@pytest.fixture(scope="module")
def running_server():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(socket.SOMAXCONN)
    port = srv.getsockname()[1]
    threading.Thread(target=_accept_loop, args=(srv,), daemon=True).start()
    yield port
    srv.close()


def _connect(port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(8)
    sock.connect(("127.0.0.1", port))
    return sock


def test_logon_stream_has_no_negotiation_prefix(running_server):
    sock = _connect(running_server)
    try:
        leftover = negotiate(sock)
        data = recv_until_eor(sock, leftover)
    finally:
        sock.close()

    assert data[0] == 0xF5, f"stream should start at ERASE_WRITE, got {data[:8].hex()}"
    assert data[1] != IAC  # not a negotiation triplet
    assert "z/OS V2R5.0 TSO/E LOGON" in data.decode("cp037", errors="replace")


def test_login_round_trip_after_clean_negotiation(running_server):
    sock = _connect(running_server)
    try:
        leftover = negotiate(sock)
        recv_until_eor(sock, leftover)  # logon panel
        sock.sendall(build_aid("IBMUSER", "SYS1"))
        menu = recv_until_eor(sock)
    finally:
        sock.close()

    # The AID was parsed correctly (no leftover client-side option replies
    # polluting the server's read), so we land on the ISPF menu.
    assert menu[0] == 0xF5
    assert "ISPF Primary Option Menu" in menu.decode("cp037", errors="replace")


def test_negotiation_succeeds_while_port_2396_is_taken(running_server):
    """The in-process server must not require fixed port 2396 (#379).

    Occupying 2396 has to leave the suite able to negotiate a logon panel.
    The fixture yields the port it actually bound; that port must not be 2396,
    and the first screen must still begin at ERASE_WRITE.
    """
    held = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    held.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    held.bind(("127.0.0.1", 2396))
    held.listen(1)
    try:
        assert isinstance(running_server, int)
        assert running_server != 2396
        sock = _connect(running_server)
        try:
            leftover = negotiate(sock)
            data = recv_until_eor(sock, leftover)
        finally:
            sock.close()
    finally:
        held.close()

    assert data[0] == 0xF5, f"stream should start at ERASE_WRITE, got {data[:8].hex()}"
    assert "z/OS V2R5.0 TSO/E LOGON" in data.decode("cp037", errors="replace")
