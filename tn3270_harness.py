"""Shared basic-TN3270 Telnet negotiation for the in-process tests.

The client-side state machine used to be copied in ``test_concurrent``,
``test_integration``, and ``test_query`` (the last of those had grown a
``term`` parameter). One helper keeps the option-40 refusal and the
"drain until the 3270 stream" stop condition in a single place.

``test_tn3270e`` keeps its own negotiator: that path accepts TN3270E instead
of refusing it.
"""
import time

IAC, DO, DONT, WILL, WONT, SB, SE = 0xFF, 0xFD, 0xFE, 0xFB, 0xFC, 0xFA, 0xF0
BINARY, TERMINAL_TYPE, EOR_OPT = 0, 24, 25
TN3270E = 40


def negotiate(sock, term=b"IBM-3278-2", timeout=10, initiate=False):
    """Answer the server's Telnet negotiation and return any screen bytes that
    arrived in the same recv() past the end of negotiation.

    ``term`` is the TERMINAL-TYPE reported in the IS reply. ``initiate`` sends
    the client's opening WILL/DO burst before reading; the concurrent-load
    client does this, and the in-process session tests only reply. Replies are
    sent only until BINARY, EOR, and TERMINAL-TYPE are agreed, so trailing
    confirmations are drained and never echoed back into the server's input.
    TN3270E (option 40) is refused so the session stays on the basic TN3270 path.

        data = recv_until_eor(sock, negotiate(sock))
    """
    if initiate:
        sock.sendall(bytes([
            IAC, WILL, BINARY,
            IAC, DO, BINARY,
            IAC, WILL, EOR_OPT,
            IAC, DO, EOR_OPT,
            IAC, DO, TERMINAL_TYPE,
        ]))

    buf = bytearray()
    got_binary = got_eor = got_term = False
    deadline = time.time() + timeout

    while True:
        # Consume every complete Telnet command at the front of the buffer.
        while buf and buf[0] == IAC:
            if len(buf) < 2:
                break  # partial command; need more bytes
            cmd = buf[1]
            if cmd in (DO, DONT, WILL, WONT):
                if len(buf) < 3:
                    break
                opt = buf[2]
                if not (got_binary and got_eor and got_term):
                    reply = {DO: WILL, DONT: WONT, WILL: DO, WONT: DONT}[cmd]
                    if opt == TN3270E:  # refuse TN3270E → basic TN3270 path
                        reply = {DO: WONT, WILL: DONT}.get(cmd, reply)
                    sock.sendall(bytes([IAC, reply, opt]))
                if opt == BINARY and cmd in (DO, WILL):
                    got_binary = True
                if opt == EOR_OPT and cmd in (DO, WILL):
                    got_eor = True
                del buf[:3]
            elif cmd == SB:
                se = buf.find(bytes([IAC, SE]), 2)
                if se == -1:
                    break  # incomplete subnegotiation
                if len(buf) >= 4 and buf[2] == TERMINAL_TYPE and buf[3] == 1:
                    # SEND request → reply with our terminal type (IS)
                    sock.sendall(
                        bytes([IAC, SB, TERMINAL_TYPE, 0]) + term + bytes([IAC, SE])
                    )
                    got_term = True
                del buf[:se + 2]
            else:
                del buf[:2]  # other two-byte command

        # A non-IAC byte at the front means we've reached the 3270 data stream.
        # Returning on an empty buffer would leave trailing negotiation triplets
        # to pollute the next record.
        if buf and buf[0] != IAC:
            return bytes(buf)

        if time.time() > deadline:
            raise TimeoutError("Negotiation timed out")
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("Closed during negotiation")
        buf.extend(chunk)
