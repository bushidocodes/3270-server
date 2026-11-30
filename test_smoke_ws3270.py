"""Real-emulator smoke test: drive the server with an actual ws3270/s3270.

Every other test uses a synthetic in-process client, which — as the Read
Partition Query hang fixed in #87 showed — can pass while the server is in fact
broken against a real terminal. This test boots the real server and connects an
actual x3270-family emulator (``ws3270``/``s3270``, the scriptable builds) to it,
exercising the full TN3270E negotiation, header framing, and session loop
end-to-end.

It is skipped automatically when no emulator is installed, so it never blocks a
machine (or CI) that doesn't have one. Where an emulator *is* present it guards
against the "works synthetically, breaks on a real terminal" class of bug — a
regression of the #87 hang, for instance, would keep the logon panel from
appearing in time and fail the assertions below.
"""
import os
import shutil
import socket
import subprocess
import tempfile
import threading

import pytest

import server


def _find_emulator():
    """Locate a scriptable x3270-family emulator (ws3270/s3270), or None."""
    for name in ("ws3270", "s3270"):
        found = shutil.which(name)
        if found:
            return found
    # Common Windows install locations for wc3270 (not usually on PATH).
    for base in (r"C:\Program Files\wc3270", r"C:\Program Files (x86)\wc3270"):
        cand = os.path.join(base, "ws3270.exe")
        if os.path.isfile(cand):
            return cand
    return None


EMULATOR = _find_emulator()


def _require_emulator():
    """The emulator path, or skip/fail. Normally a missing emulator skips the
    test; setting ``REQUIRE_EMULATOR=1`` (CI does) turns it into a failure
    instead, so a broken install is caught loudly rather than passing silently."""
    if EMULATOR:
        return EMULATOR
    if os.environ.get("REQUIRE_EMULATOR") == "1":
        pytest.fail("REQUIRE_EMULATOR=1 but no ws3270/s3270 emulator was found on PATH")
    pytest.skip("no ws3270/s3270 emulator installed")


def _serve_one_client(tls_context=None, starttls=False):
    """Listen on an ephemeral port and serve exactly one client through the real
    :func:`server.handle_client` in a background thread. Returns the port. When
    ``tls_context`` is given, the connection is served through
    :func:`server._client_thread`, which does the server-side TLS handshake
    (implicit TLS, or a negotiated START-TLS upgrade when ``starttls`` is set)."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def serve():
        try:
            conn, addr = srv.accept()
            if tls_context is not None:
                server._client_thread(conn, addr, tls_context=tls_context,
                                      starttls=starttls)
            else:
                server.handle_client(conn, addr)
        except Exception:
            pass
        finally:
            srv.close()

    threading.Thread(target=serve, daemon=True).start()
    return port


def _host_arg(port, tls=False, basic=False):
    """The emulator's host argument. ``tls`` prepends the ``L:`` prefix (implicit
    TLS); ``basic`` prepends ``N:`` (no TN3270E) to force the basic-TN3270 path.
    x3270-family emulators answer a Read Partition Query in both modes; under
    TN3270E the session must be bound first (RFC 2355)."""
    prefix = ("L:" if tls else "") + ("N:" if basic else "")
    return f"{prefix}127.0.0.1:{port}"


def _drive(port, actions, model="2", tls=False, noverify=False):
    """Run the emulator (as the given ``model``) against 127.0.0.1:port with a
    list of action commands, returning its combined output. A 60s hang (the #87
    bug) can't wedge the run: the per-action Wait() timeouts bound it, and
    subprocess timeout is the backstop. ``tls`` connects via ``L:`` (implicit TLS)
    and accepts the self-signed test cert; ``noverify`` accepts the cert without
    the ``L:`` prefix — a plaintext connect that upgrades via negotiated START-TLS."""
    script = "\n".join(actions) + "\n"
    cmd = [EMULATOR, "-model", model]
    if tls or noverify:
        cmd.append("-noverifycert")
    cmd.append(_host_arg(port, tls))
    try:
        proc = subprocess.run(
            cmd, input=script, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
    except subprocess.TimeoutExpired as exc:
        pytest.fail(f"emulator did not finish in time (possible session hang): "
                    f"{(exc.output or '')[:500]}")
    return proc.stdout + proc.stderr


def _drive_traced(port, actions, model="2", basic=False, charset=None, extra=None,
                  wait="inputfield"):
    """Like :func:`_drive`, but also captures the emulator's protocol trace and
    returns ``(output, trace_text)``. The trace records exactly what the emulator
    SENT and RCVD on the wire, so assertions on it are deterministic — unlike
    ``Ascii()`` screen dumps, which race the emulator's own screen rendering.
    ``basic`` forces the basic-TN3270 (``N:``) path; ``charset`` sets the host code
    page (``-charset``, e.g. ``"german"`` → the terminal reports CPGID 273).

    ``wait`` is the startup sync. ``inputfield`` (the default) puts the hostname
    on the command line, and s3270 runs ``Wait(InputField)`` before the script.
    ``output`` connects from the script instead: ``Connect`` returns when the
    first 3270 Write arrives, which is the screen under test. A screen with no
    unprotected field never satisfies the input-field wait, so that wait ends
    only when the server's recv timeout closes the socket."""
    if wait not in ("inputfield", "output"):
        raise ValueError(f"unknown s3270 wait mode {wait!r}")
    host = _host_arg(port, basic=basic)
    if wait == "output":
        actions = [f"Connect({host})", *actions]
    with tempfile.NamedTemporaryFile(
            prefix="ws3270-", suffix=".trace", delete=False) as tf:
        trace_path = tf.name
    try:
        script = "\n".join(actions) + "\n"
        cmd = [EMULATOR, "-model", model, "-trace", "-tracefile", trace_path]
        if charset:
            cmd += ["-charset", charset]
        if extra:
            cmd += list(extra)
        if wait == "inputfield":
            cmd.append(host)
        try:
            proc = subprocess.run(
                cmd, input=script, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=60,
            )
        except subprocess.TimeoutExpired as exc:
            pytest.fail(f"emulator did not finish in time (possible session hang): "
                        f"{(exc.output or '')[:500]}")
        with open(trace_path, encoding="utf-8", errors="replace") as fh:
            trace = fh.read()
        return proc.stdout + proc.stderr, trace
    finally:
        os.unlink(trace_path)


def test_ws3270_logs_in_and_navigates():
    """A real emulator negotiates, logs in, and drives the ISPF panels."""
    _require_emulator()
    port = _serve_one_client()
    out = _drive(port, [
        "Wait(20,InputField)",
        "Ascii()",              # the TSO/E logon panel
        "String(IBMUSER)",
        "Tab()",
        "String(SYS1)",
        "Enter()",
        "Wait(20,Output)",
        "Ascii()",              # the ISPF Primary Option Menu
        "String(7)",            # option 7 → Dialog Test
        "Enter()",
        "Wait(10,Output)",
        "Ascii()",              # Dialog Test, which shows ZTERM
        "PF(3)",                # back to the menu
        "Wait(5,Output)",
        "PF(3)",                # exit ISPF → back to the logon panel
        "Quit()",
    ])

    # The real emulator negotiated and rendered our real panels...
    assert "z/OS V2R5.0 TSO/E LOGON" in out, out[:800]
    assert "ISPF Primary Option Menu" in out, out[:800]
    # ...and Dialog Test shows ZTERM = the device type the emulator negotiated,
    # proving the TN3270E DEVICE-TYPE (or TERMINAL-TYPE) flowed through the model.
    assert "Dialog Test" in out
    assert "ZTERM" in out


def test_ws3270_table_input_reads_rows_back():
    """A real emulator types into an input ``<lstfld>`` table and the server reads
    the modified cells back *per model row* (Screen.read_table_rows, #249): the
    Dialog Test Table Input panel (PF5) echoes the row it read as
    "Read 1 row(s): ABC=XYZ", proving the table-input read-back path works
    end-to-end against a real terminal — not just synthetically."""
    _require_emulator()
    port = _serve_one_client()
    out = _drive(port, [
        "Wait(20,InputField)",
        "String(IBMUSER)", "Tab()", "String(SYS1)", "Enter()",
        "Wait(20,Output)",       # ISPF menu
        "String(7)", "Enter()",  # option 7 → Dialog Test (variables)
        "Wait(10,Output)",
        "PF(5)",                 # → Table Input scratch panel
        "Wait(10,InputField)",   # cursor lands on the first table cell
        "String(ABC)",           # first row's Key
        "Tab()",
        "String(XYZ)",           # first row's Value
        "Enter()",               # submit → server reads the table back
        "Wait(10,Output)",
        "Ascii()",
        "PF(3)", "Wait(5,Output)",   # back to Dialog Test
        "PF(3)", "Wait(5,Output)",   # back to the menu
        "Quit()",
    ])

    assert "Dialog Test - Table Input" in out, out[-1500:]
    # The server read exactly the row the emulator typed, distinguished by row.
    assert "Read 1 row(s): ABC=XYZ" in out, out[-1500:]


def test_ws3270_table_input_caps_column_folds_to_uppercase():
    """A real emulator types *lowercase* into the Table Input Key column, which is
    a CAPS=ON <lstcol>: the server folds it to uppercase on read-back
    (Screen.read_table_rows), so the echo shows the key uppercased while the plain
    Value column keeps its case — proving CAPS=ON end-to-end (#238)."""
    _require_emulator()
    port = _serve_one_client()
    out = _drive(port, [
        "Wait(20,InputField)",
        "String(IBMUSER)", "Tab()", "String(SYS1)", "Enter()",
        "Wait(20,Output)",       # ISPF menu
        "String(7)", "Enter()",  # option 7 → Dialog Test
        "Wait(10,Output)",
        "PF(5)",                 # → Table Input scratch panel
        "Wait(10,InputField)",
        "String(abc)",           # lowercase into the CAPS=ON Key column
        "Tab()",
        "String(xyz)",           # lowercase into the plain Value column
        "Enter()",
        "Wait(10,Output)",
        "Ascii()",
        "PF(3)", "Wait(5,Output)",
        "PF(3)", "Wait(5,Output)",
        "Quit()",
    ])

    # Key folded to uppercase (CAPS=ON), Value left as typed (CAPS off).
    assert "Read 1 row(s): ABC=xyz" in out, out[-1500:]


def test_ws3270_table_input_required_column_validates():
    """A real emulator modifies a table row but leaves its REQUIRED Key cell blank:
    the server surfaces the column MSG (KEYREQ) and redisplays without committing
    (Screen.table_required_errors, #236). Filling the Key on the redisplay then
    succeeds — proving REQUIRED=YES/MSG end-to-end."""
    _require_emulator()
    port = _serve_one_client()
    out = _drive(port, [
        "Wait(20,InputField)",
        "String(IBMUSER)", "Tab()", "String(SYS1)", "Enter()",
        "Wait(20,Output)",       # ISPF menu
        "String(7)", "Enter()",  # option 7 → Dialog Test
        "Wait(10,Output)",
        "PF(5)",                 # → Table Input scratch panel
        "Wait(10,InputField)",   # cursor on the Key cell
        "Tab()",                 # skip Key (leave the required cell blank)
        "String(justval)",       # type into Value → the row is modified
        "Enter()",               # submit → required Key is blank
        "Wait(10,Output)",
        "Ascii()",               # KEYREQ message shown, nothing committed
        "String(MYKEY)",         # cursor is back on Key; fill it in
        "Enter()",               # submit again → valid
        "Wait(10,Output)",
        "Ascii()",               # the read-back echo
        "PF(3)", "Wait(5,Output)",
        "PF(3)", "Wait(5,Output)",
        "Quit()",
    ])

    # Blank required Key surfaced the column MSG...
    assert "KEYREQ" in out, out[-1800:]
    # ...and once filled, the row read back (Value preserved across the redisplay).
    assert "Read 1 row(s): MYKEY=justval" in out, out[-1800:]


def test_ws3270_table_input_cleared_cell_stays_blank():
    """A real emulator *clears* a previously entered table cell with Erase EOF:
    the blanked cell must stay blank on the next read-back, and blanking the
    REQUIRED Key cell must surface KEYREQ (#346). Before the fix,
    _parse_3270_reply dropped a field whose text stripped to "", so the cleared
    cell was indistinguishable from an untouched one — read_table_rows
    resurrected the old value and the required error could never fire on a cell
    the user actually blanked."""
    _require_emulator()
    port = _serve_one_client()
    out = _drive(port, [
        "Wait(20,InputField)",
        "String(IBMUSER)", "Tab()", "String(SYS1)", "Enter()",
        "Wait(20,Output)",       # ISPF menu
        "String(7)", "Enter()",  # option 7 → Dialog Test
        "Wait(10,Output)",
        "PF(5)",                 # → Table Input scratch panel
        "Wait(10,InputField)",   # cursor on the first Key cell
        "String(ABC)", "Tab()", "String(XYZ)", "Enter()",
        "Wait(10,Output)",
        "Ascii()",               # echo: Read 1 row(s): ABC=XYZ
        "Tab()",                 # cursor re-landed on Key; Tab to the Value cell
        "EraseEOF()",            # blank the Value the previous pass committed
        "Enter()",
        "Wait(10,Output)",
        "Ascii()",               # echo: Read 1 row(s): ABC=   (XYZ stays gone)
        "EraseEOF()",            # cursor back on Key; blank the REQUIRED cell
        "Enter()",
        "Wait(10,Output)",
        "Ascii()",               # KEYREQ on the row whose Key was just blanked
        "PF(3)", "Wait(5,Output)",
        "PF(3)", "Wait(5,Output)",
        "Quit()",
    ])

    # First pass committed the row...
    assert "Read 1 row(s): ABC=XYZ" in out, out[-1800:]
    # ...then the blanked Value stayed blank: the last read-back echo carries no
    # XYZ (pre-#346 the dropped blank field resurrected it as ABC=XYZ again).
    last_echo = out[out.rindex("Read 1 row(s):"):].splitlines()[0]
    assert last_echo.strip() == "Read 1 row(s): ABC=", last_echo
    # ...and clearing the REQUIRED Key fired the column MSG on that row.
    assert "KEYREQ: enter a Key on row 1" in out, out[-1800:]


def test_ws3270_member_list_pages_with_correct_scroll_status():
    """A real emulator pages the member list (Utilities → Library) with PF8: the
    panel's "ROW x TO y OF z" scroll status reflects the true window over the full
    set and "BOTTOM OF DATA" appears only on the last page (#281)."""
    _require_emulator()
    n = len(server._library_members())
    if n <= 17:
        pytest.skip("member list fits on one model-2 page; nothing to page")
    port = _serve_one_client()
    out = _drive(port, [
        "Wait(20,InputField)",
        "String(IBMUSER)", "Tab()", "String(SYS1)", "Enter()",
        "Wait(20,Output)",           # ISPF menu
        "String(3)", "Enter()",      # option 3 → Utilities
        "Wait(10,Output)",
        "String(1)", "Enter()",      # option 1 → Library member list (page 1)
        "Wait(10,Output)",
        "Ascii()",                   # page 1: ROW 1 TO 17 OF n, no BOTTOM
        "PF(8)",                     # page down
        "Wait(10,Output)",
        "Ascii()",                   # last page: ROW 18 TO n OF n + BOTTOM OF DATA
        "PF(3)", "Wait(5,Output)",
        "PF(3)", "Wait(5,Output)",
        "PF(3)", "Wait(5,Output)",
        "Quit()",
    ])

    assert "ROW 1 TO 17 OF %d" % n in out, out[-2000:]
    assert "ROW 18 TO %d OF %d" % (n, n) in out, out[-2000:]
    assert "BOTTOM OF DATA" in out, out[-2000:]


def test_ws3270_help_tutorial_pages_with_pf8():
    """A real emulator opens the Primary Option Menu help (PF1) — a tutorial taller
    than 24 rows — and pages it with PF8: the title stays fixed, a "More:" scroll
    indicator shows, and page 2 reveals text not on page 1 (#281)."""
    _require_emulator()
    port = _serve_one_client()
    out = _drive(port, [
        "Wait(20,InputField)",
        "String(IBMUSER)", "Tab()", "String(SYS1)", "Enter()",
        "Wait(20,Output)",           # ISPF menu
        "PF(1)",                     # HELP → the (multi-page) tutorial
        "Wait(10,Output)",
        "Ascii()",                   # page 1
        "PF(8)",                     # page down
        "Wait(10,Output)",
        "Ascii()",                   # page 2
        "PF(3)", "Wait(5,Output)",   # leave help
        "PF(3)", "Wait(5,Output)",   # exit ISPF
        "Quit()",
    ])

    assert "Primary Option Menu - HELP" in out, out[-2000:]
    assert "More:" in out, out[-2000:]
    # page 2 shows the closing paragraph, which is off the bottom of page 1
    assert "Press PF3 at any time" in out, out[-2000:]


def test_ws3270_model_3_browse_uses_the_alternate_screen():
    """A model-3 emulator (32 rows) browsing a member sees more lines per page —
    proving ERASE/WRITE ALTERNATE and the larger geometry work on a real
    terminal, not just synthetically."""
    _require_emulator()
    port = _serve_one_client()
    out = _drive(port, [
        "Wait(20,InputField)",
        "String(IBMUSER)", "Tab()", "String(SYS1)", "Enter()",
        "Wait(20,Output)",       # ISPF menu
        "String(1)", "Enter()",  # option 1 → View
        "Wait(10,Output)",       # View entry panel
        "String(ISPF)", "Enter()",   # browse the ISPF menu's own source
        "Wait(10,Output)",       # the Browse screen
        "Ascii()",
        "Quit()",
    ], model="3")

    # 32-row screen → 30 lines per page (row 0 header, last row footer). A model-2
    # (24-row) screen would show "Lines 1-22 of".
    assert "Lines 1-30 of" in out, out[-1200:]


def test_ws3270_sysreq_enters_the_host_session():
    """A real emulator's SysReq() sends Telnet AO; the server drops into the
    SSCP-LU host session and sends our unformatted prompt, which the emulator
    receives as SSCP-LU-DATA (it switches to SSCP mode).

    Asserted on the emulator's protocol trace, which is deterministic. We only
    assert the emulator-agnostic half of the round trip here — that SysReq maps
    to AO and the server enters the SSCP session. The rest of the SSCP behaviour
    (resume on a second SYSREQ, LOGOFF→UNBIND, COMMAND UNRECOGNIZED) is driven by
    what the *server* does and is covered deterministically by the in-process
    unit tests in test_tn3270e.py; scripting those steps through a real emulator
    depends on its SSCP-mode input timing, which differs across ws3270/s3270."""
    _require_emulator()
    port = _serve_one_client()
    _, trace = _drive_traced(port, [
        "Wait(20,InputField)",
        "String(IBMUSER)", "Tab()", "String(SYS1)", "Enter()",
        "Wait(20,Unlock)",       # login fully processed, ISPF menu drawn
        "SysReq()",              # press SYSREQ → Telnet AO → SSCP-LU session
        # A guaranteed settle (Wait(Output) can return early on a stale flag): the
        # emulator keeps pumping the socket during a timed wait, so it receives
        # and processes our SSCP-LU-DATA before Quit().
        "Wait(2,Seconds)",
        "Quit()",
    ])

    # The real emulator sent SYSREQ as Telnet AO...
    assert "SENT AO" in trace, trace[-2000:]
    # ...and received our SSCP-LU-DATA prompt (the server entered the host session).
    assert "RCVD TN3270E(SSCP-LU-DATA" in trace, trace[-2000:]


def test_ws3270_bind_image_binds_and_enables_attn():
    """With BIND-IMAGE negotiated the server sends an SNA BIND, which the real
    emulator accepts (`RCVD TN3270E(BIND-IMAGE…)`, parsed without error). Being
    bound is what lets the emulator's ATTN key reach us: `Attn()` then sends
    Telnet IP, where before binding ws3270 would only lock its keyboard. Both are
    asserted on the deterministic protocol trace."""
    _require_emulator()
    port = _serve_one_client()
    _, trace = _drive_traced(port, [
        "Wait(20,InputField)",
        "String(IBMUSER)", "Tab()", "String(SYS1)", "Enter()",
        "Wait(20,Unlock)",       # login fully processed, ISPF menu drawn
        "Attn()",                # only sends IP once the session is bound
        "Wait(5,Output)",        # the server redisplays in response
        "Quit()",
    ])

    # The emulator received and accepted our BIND (no "invalid" in the parse)...
    assert "RCVD TN3270E(BIND-IMAGE" in trace, trace[-2000:]
    assert "< BIND " in trace and "invalid" not in trace.split("< BIND", 1)[1][:120]
    # ...and, now bound, sent ATTN as Telnet IP.
    assert "SENT IP" in trace, trace[-2000:]


def test_ws3270_logs_in_over_tls(tls_cert):
    """A real emulator connects with the ``L:`` (implicit TLS) prefix to a
    TLS-wrapped server, accepts the self-signed cert (-noverifycert), and runs
    the whole negotiate/login/navigate flow over the encrypted socket — proving
    TLS end-to-end against a real terminal, not just an in-process client."""
    _require_emulator()
    certfile, keyfile = tls_cert
    port = _serve_one_client(tls_context=server.make_tls_context(certfile, keyfile))
    out = _drive(port, [
        "Wait(20,InputField)",
        "Ascii()",              # the TSO/E logon panel (over TLS)
        "String(IBMUSER)", "Tab()", "String(SYS1)", "Enter()",
        "Wait(20,Output)",
        "Ascii()",              # the ISPF Primary Option Menu (over TLS)
        "Quit()",
    ], tls=True)

    assert "z/OS V2R5.0 TSO/E LOGON" in out, out[:800]
    assert "ISPF Primary Option Menu" in out, out[:800]


def test_ws3270_invalid_option_keeps_typed_input():
    """Typing an invalid option on the ISPF menu redisplays the message *in
    place* with a plain Write, so the typed option survives — real ISPF
    behaviour. Verified two ways: the emulator's screen still shows the typed
    "ZZ" next to the message, and its trace shows the redisplay was a `Write`
    (not an `EraseWrite`, which would have repainted and cleared the field)."""
    _require_emulator()
    port = _serve_one_client()
    out, trace = _drive_traced(port, [
        "Wait(20,InputField)",
        "String(IBMUSER)", "Tab()", "String(SYS1)", "Enter()",
        "Wait(20,Unlock)",           # ISPF menu
        "String(ZZ)", "Enter()",     # an invalid option
        "Wait(20,Unlock)",           # the in-place message redisplay
        "Ascii()",
        "Quit()",
    ])

    # The typed option is still on the command line, beside the error message.
    assert "ZZ" in out and "INVALID OPTION: ZZ" in out, out[-1500:]
    # The redisplay reached the emulator as a plain Write, not an EraseWrite.
    assert "< Write(" in trace, trace[-2000:]


def test_ws3270_contention_resolution_negotiated_and_send_data_granted():
    """CONTENTION-RESOLUTION is always offered now, so a real emulator negotiates
    it on every session. The server grants the keyboard send turn (the SEND-DATA
    request flag) on every screen, so the client never has to BID and input flows
    normally: login plus a second exchange reaches Dialog Test with the keyboard
    never left locked, and no BID is ever sent.

    (The byte-level SEND-DATA flag is asserted deterministically in
    test_tn3270e.py. The emulator's *trace wording* for that flag varies by
    version — s3270 v4.4 prints "3270-DATA SEND-DATA", v4.1 does not — so here we
    assert on version-robust facts: the session flows and nobody bids.)"""
    _require_emulator()
    port = _serve_one_client()
    out, trace = _drive_traced(port, [
        "Wait(20,InputField)",
        "String(IBMUSER)", "Tab()", "String(SYS1)", "Enter()",
        "Wait(20,Unlock)",           # ISPF menu (first exchange in)
        "String(7)", "Enter()",      # option 7 → Dialog Test (second exchange)
        "Wait(20,Unlock)",
        "Ascii()",
        "Quit()",
    ])

    # The second exchange reached Dialog Test — input flowed with the function
    # active, so the keyboard was never left locked...
    assert "Dialog Test" in out, out[-1500:]
    # ...and the client never had to send a BID (we granted the send turn).
    assert "BID" not in trace, trace[-2000:]


def test_ws3270_basic_mode_answers_read_partition_query():
    """In basic TN3270 mode (the ``N:`` prefix) a real emulator answers the Read
    Partition Query List, so the server discovers the terminal's capabilities.
    This exercises the IAC-escaping fix: the query's 0xFF partition byte must be
    doubled or the emulator rejects the structured field (a "WriteStructuredField
    error") and never replies. Asserted on the emulator trace plus a full login."""
    _require_emulator()
    port = _serve_one_client()
    out, trace = _drive_traced(port, [
        "Wait(20,InputField)",
        "String(IBMUSER)", "Tab()", "String(SYS1)", "Enter()",
        "Wait(20,Unlock)",       # the ISPF menu (query didn't derail the session)
        "Ascii()",
        "Quit()",
    ], basic=True)

    # The emulator received and processed our (correctly IAC-escaped) query...
    assert "ReadPartition" in trace, trace[-2000:]
    assert "WriteStructuredField error" not in trace, trace[-2000:]
    # ...and the session still reached the ISPF menu over the basic-TN3270 path.
    assert "ISPF Primary Option Menu" in out, out[-1500:]


def test_ws3270_accepts_erase_reset_structured_field():
    """A real emulator accepts an Erase/Reset Write Structured Field (#102).

    We prepend an Erase/Reset SF (id 0x03, ALTERNATE flag) to a screen and serve
    both to a basic-TN3270 model-3 emulator. ws3270 parses the SF — its trace
    shows ``WriteStructuredField EraseReset Alternate`` — resets to an implicit
    partition of the alternate size, and then renders the screen we sent. As with
    Set Reply Mode (#112), the headless acceptance (parsed, no
    ``WriteStructuredField error``, session not dropped) is the verification: the
    partition-size effect isn't separately observable in a headless Ascii() dump.
    """
    _require_emulator()
    from screen import Screen, Text

    scr = Screen().add(Text(1, 1, "ERASE RESET OK"))
    # Frame the Erase/Reset SF exactly like the production query path: IAC-escape
    # (a no-op here — no body byte is 0xFF) and IAC-EOR-terminate, then the screen.
    record = (server._iac_escape(server.erase_reset(alternate=True))
              + bytes([0xFF, 0xEF]) + scr.render())
    port = _serve_one_screen(record)
    out, trace = _drive_traced(port, [
        "Wait(3,Output)",
        "Ascii()",
        "Wait(1,Seconds)",
        "Quit()",
    ], model="3", basic=True)

    # Deterministic: the emulator parsed and accepted our Erase/Reset SF...
    assert "EraseReset" in trace, trace[-2000:]
    assert "WriteStructuredField error" not in trace, trace[-2000:]
    # ...and still rendered the screen that followed it (session not derailed).
    assert "ERASE RESET OK" in out, out[-1500:]


def test_ws3270_accepts_create_partition_structured_field():
    """A real emulator accepts a Create Partition Write Structured Field (#307).

    x3270/ws3270 implements Create Partition for partition 0 (the implicit
    partition). We prepend a Create Partition SF (id 0x0C, model-2 sized) to a
    screen; the trace shows ``WriteStructuredField CreatePartition(pid=0x00,…)``
    with no ``WriteStructuredField error``, and the screen still renders — the
    headless acceptance is the verification (the viewport geometry isn't separately
    observable in an Ascii() dump), exactly as for Erase/Reset (#102)."""
    _require_emulator()
    from screen import Screen, Text

    scr = Screen().add(Text(1, 1, "CREATE PART OK"))
    record = (server._iac_escape(server.create_partition(pid=0, rows=24, cols=80))
              + bytes([0xFF, 0xEF]) + scr.render())
    port = _serve_one_screen(record)
    out, trace = _drive_traced(port, [
        "Wait(3,Output)", "Ascii()", "Wait(1,Seconds)", "Quit()",
    ], model="2", basic=True)

    assert "CreatePartition" in trace, trace[-2000:]
    assert "WriteStructuredField error" not in trace, trace[-2000:]
    assert "CREATE PART OK" in out, out[-1500:]


def test_ws3270_accepts_outbound_3270ds_structured_field():
    """A real emulator accepts an Outbound 3270DS Write Structured Field (#307).

    Outbound 3270DS (id 0x40) wraps a normal 3270 write targeted at a partition.
    We wrap an Erase/Write of a screen (the record minus its own command byte,
    since the SF supplies the SNA command in byte 4) for partition 0 and serve it;
    the trace shows ``OutboundDS(0x00) EraseWrite`` with no error, and the wrapped
    screen renders — proving the emulator unwraps and paints the inner write."""
    _require_emulator()
    from screen import Screen, Text

    scr = Screen().add(Text(1, 1, "OUTBOUND DS OK"))
    inner = scr.render()                       # [command, WCC, orders…]
    record = server._iac_escape(
        server.outbound_3270ds(0x00, inner[1:], command=server.ODS_ERASE_WRITE)
    ) + bytes([0xFF, 0xEF])
    port = _serve_one_screen(record)
    out, trace = _drive_traced(port, [
        "Wait(3,Output)", "Ascii()", "Wait(1,Seconds)", "Quit()",
    ], model="2", basic=True)

    assert "OutboundDS" in trace, trace[-2000:]
    assert "WriteStructuredField error" not in trace, trace[-2000:]
    assert "OUTBOUND DS OK" in out, out[-1500:]


def _serve_one_screen(record_bytes):
    """Serve a single hand-built 3270 record to one basic-TN3270 client, then
    half-close: the emulator renders the buffered screen and sees EOF. (Holding
    the socket open instead makes ws3270 reset and hang.) Used to exercise a
    specific data-stream feature (here: SA) without the full session loop."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def serve():
        try:
            conn, _ = srv.accept()
            server.tn3270_negotiate(conn)          # client uses N: → basic mode
            conn.sendall(record_bytes)
            conn.shutdown(socket.SHUT_WR)          # FIN after the screen (data first)
        except OSError:
            pass
        finally:
            srv.close()

    threading.Thread(target=serve, daemon=True).start()
    return port


def test_ws3270_accepts_iac_escaped_data_ff():
    """A field byte of 0xFF is sent as IAC IAC and a real emulator recovers it.

    U+009F encodes to EBCDIC 0xFF. Left raw, s3270 treats that byte as Telnet
    IAC, eats the next order, and pulls the following field up onto the same
    row. Doubled, the 0xFF stays data and the next field keeps its own row
    (#402).
    """
    _require_emulator()
    from screen import Screen, Text

    scr = (Screen()
           .add(Text(1, 1, "BEFORE"))
           .add(Text(2, 1, "\x9f"))
           .add(Text(3, 1, "AFTER")))
    port = _serve_one_screen(scr.render())
    out, trace = _drive_traced(port, [
        "Wait(3,Output)",
        "Ascii()",
        "Wait(1,Seconds)",
        "Quit()",
    ], basic=True)

    rows = [ln.split(":", 1)[1].strip()
            for ln in out.splitlines() if ln.startswith("data:")]
    # Recovered as data, on its own row. A raw 0xFF is a Telnet command: s3270
    # eats the following SBA and paints AFTER on the 0xFF field's row instead.
    assert "BEFORE" in rows and "AFTER" in rows, rows[:6]
    assert rows.index("AFTER") == rows.index("BEFORE") + 2, rows[:6]
    # SF + protected attribute 0x60, then the data byte doubled (not one 0xFF).
    assert "1d60ffff" in trace.lower(), trace[-2000:]


def test_s3270_background_color_paints_a_fill():
    """A space fill with background colour (XA 0x45) is accepted by an emulator
    that advertises it. x3270 leaves the report off unless ``qrBgColor`` is set
    (older GDDM crashed on it), and builds before 4.5 have no background colour
    at all — both skip, the same way a missing emulator skips the other smoke
    tests. The reverse-video fallback covers them."""
    _require_emulator()
    port, result, thread = _query_one_terminal()
    _drive_traced(port, ["Wait(4,Output)", "Quit()"],
                  extra=["-set", "qrBgColor"])
    thread.join(5)
    model = result.get("model")
    if model is None or not model.background_color:
        pytest.skip("emulator Query Reply does not advertise background color")

    from screen import Screen, Text, Color
    scr = (Screen()
           .add(Text(1, 1, "BGOK"))
           .add(Text(2, 1, " " * 20, background=Color.BLUE)))
    port = _serve_one_screen(scr.render(color=True, bgcolor=True))
    out, trace = _drive_traced(port, [
        "Wait(3,Output)",
        "Ascii()",
        "Quit()",
    ], basic=True, extra=["-set", "qrBgColor"])
    assert "BGOK" in out, out[-1500:]
    # SFE background pair: XA 0x45, blue 0xF1. A terminal that rejected the
    # order would not paint BGOK on the following row either.
    assert "45f1" in trace.lower(), trace[-2000:]
    assert "Data stream error" not in trace


def test_s3270_modify_field_changes_attribute_and_keeps_text():
    """MF retints a field the emulator already has. The text is not rewritten.

    The first record paints STATUS with a plain field attribute. After Enter,
    a Write of SBA + MF sets reverse video and red. ReadBuffer before that
    write has the original characters and no highlight; the one after has the
    same characters plus the new attribute. Skipped when no emulator is
    installed, like the other smoke tests.
    """
    _require_emulator()
    from screen import Screen, Text, Field, Color, Highlight

    scr = Screen()
    scr.add(Text(2, 1, "STATUS"))
    scr.add(Field(4, 1, 4, name="x", cursor=True))
    modified = scr.render_modify(
        [(2, 1)], highlight=Highlight.REVERSE, color=Color.RED)
    port = _serve_field_then_erase(scr.render(), modified)
    out, trace = _drive_traced(port, [
        "Wait(20,Unlock)",
        "Ascii()",
        "ReadBuffer()",
        "Enter()",
        "Wait(20,Unlock)",
        "Ascii()",
        "ReadBuffer()",
        "Quit()",
    ], model="3279-2-E")

    # STATUS is EBCDIC E2 E3 C1 E3 E4 E2, which ReadBuffer(Ascii) prints as
    # the workstation bytes 53 54 41 54 55 53. Two dumps: before MF and after.
    lines = [ln.lower() for ln in out.splitlines() if "53 54 41 54 55 53" in ln.lower()]
    assert len(lines) >= 2, out[-3000:]
    assert "41=f2" not in lines[0], lines[0]
    assert "41=f2" in lines[-1] and "42=f2" in lines[-1], lines[-1]
    assert out.count("STATUS") >= 2, out[-2000:]
    assert "ModifyField" in trace, trace[-2000:]
    assert "Data stream error" not in trace


def test_ws3270_renders_character_level_set_attribute():
    """A field with mixed colour (an emphasised keyword in a line of text, via SA
    orders) renders on a real emulator: it processes our Set Attribute orders and
    shows the text. Proves the SA bytes are a valid data stream a real terminal
    accepts, not just an in-process assumption."""
    _require_emulator()
    from screen import Screen, Text, Color

    scr = Screen().add(Text.rich(
        1, 1,
        [("Press ", None), ("ENTER", Color.RED), (" to continue, ", None),
         ("PF3", Color.RED), (" to exit", None)],
        role="text"))                              # base role "text" → green
    port = _serve_one_screen(scr.render(color=True))
    out, trace = _drive_traced(port, [
        "Wait(3,Output)",
        "Ascii()",
        "Wait(1,Seconds)",
        "Quit()",
    ], basic=True)

    # The emulator processed our SA orders and rendered the line.
    assert "SetAttribute" in trace, trace[-2000:]
    assert "Press ENTER to continue, PF3 to exit" in out, out[-1500:]


def test_ws3270_renders_rule_lines_from_ra():
    """The bundled panels' rule lines / fills are emitted as RA (Repeat to
    Address) orders rather than literal character runs; the emulator processes
    them (`RepeatToAddress`) and renders the same panels — a normal login/menu
    still works, proving the compacted stream is equivalent."""
    _require_emulator()
    port = _serve_one_client()
    out, trace = _drive_traced(port, [
        "Wait(20,InputField)",
        "String(IBMUSER)", "Tab()", "String(SYS1)", "Enter()",
        "Wait(20,Unlock)",
        "Ascii()",
        "Quit()",
    ])

    assert "RepeatToAddress" in trace, trace[-2000:]      # RA on the wire
    assert "ISPF Primary Option Menu" in out, out[-1500:]  # ...and it renders


def _serve_field_then_erase(record, erase):
    """Serve one screen (``record``), read the client's reply, then send
    ``erase``; hold the socket briefly so the emulator renders both."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def serve():
        try:
            conn, _ = srv.accept()
            model, _ = server.tn3270_negotiate(conn)
            sock = conn
            if model.tn3270e:
                sock = server.TN3270EStream(
                    conn, responses=model.tn3270e_responses, sysreq=model.tn3270e_sysreq,
                    bind_image=model.tn3270e_bind_image, contention=model.tn3270e_contention)
                if model.tn3270e_bind_image:
                    sock.send_bind()
            sock.sendall(record)
            server.read_record(sock)              # the client's reply (typed text)
            sock.sendall(erase)
            sock.settimeout(6)
            try:
                sock.recv(1024)                   # hold open until the emulator quits
            except OSError:
                pass
        except Exception:
            pass
        finally:
            srv.close()

    threading.Thread(target=serve, daemon=True).start()
    return port


def test_ws3270_eua_clears_input_but_keeps_protected_text():
    """EUA (Erase Unprotected to Address) clears the entry field the user typed
    into while leaving the protected label on screen — verified on a real
    emulator via its rendered screen and the `EraseUnprotected` trace."""
    _require_emulator()
    from screen import Screen, Text, Field

    scr = Screen()
    scr.add(Text(2, 1, "NAME:"))
    scr.add(Field(2, 8, 10, name="nm", cursor=True))
    port = _serve_field_then_erase(scr.render(), scr.render_erase_input(cursor_at=(2, 8)))
    out, trace = _drive_traced(port, [
        "Wait(20,Unlock)",
        "String(HELLO)", "Snap()", "Snap(Ascii,2,0,80)", "Enter()",
        "Wait(20,Unlock)",
        "Ascii(2,0,80)",
        "Quit()",
    ])

    rows = [l.replace("data:", "").rstrip() for l in out.splitlines() if "NAME:" in l]
    assert rows, out[-1500:]
    assert "HELLO" in rows[0]                      # typed into the field…
    assert "HELLO" not in rows[-1]                 # …cleared after EUA
    assert "NAME:" in rows[-1]                      # …protected label kept
    assert "EraseUnprotected" in trace, trace[-2000:]


def test_ws3270_renders_graphic_escape_line_drawing():
    """A real emulator draws a Graphic-Escape line-drawing border.

    We send a box drawn from the 3270 line-drawing glyphs (GraphicText, which
    emits GE orders / a GE'd RA for the horizontal runs). The emulator's protocol
    trace records the `GraphicEscape` order for those glyphs — deterministic proof
    it parsed and accepted the GE data stream — and its rendered screen shows the
    box-drawing characters the GE code points map to (─ U+2500, │-corners …).
    """
    _require_emulator()
    from screen import Screen, Text, GraphicText

    scr = (Screen()
           .add(GraphicText.box_top(0, 0, 40))
           .add(Text(1, 1, "GRAPHIC ESCAPE BORDER"))
           .add(GraphicText.box_bottom(2, 0, 40)))
    port = _serve_one_screen(scr.render())
    out, trace = _drive_traced(port, [
        "Wait(3,Output)",
        "Ascii()",
        "Wait(1,Seconds)",
        "Quit()",
    ], basic=True)

    # Deterministic: the emulator parsed the GE order(s) off the wire.
    assert "GraphicEscape" in trace, trace[-2000:]
    # And it rendered the horizontal run into a border. Depending on font mode the
    # line-drawing glyph shows as Unicode U+2500 '─' or ws3270's ASCII fallback
    # '-' (apla2uc[]); a 20-long run of either is unmistakably our border, not the
    # "GRAPHIC ESCAPE BORDER" label between the edges.
    assert ("─" * 20 in out) or ("-" * 20 in out), out[-1500:]


def _query_one_terminal():
    """Negotiate a real client and run the production `query_terminal` against it,
    capturing the resulting model — so a smoke test can assert what the server
    discovered from a real terminal's Query Reply. TN3270E sessions are framed
    with the 5-byte header and, when BIND-IMAGE was negotiated, bound *before*
    the Query — the same order as ``handle_client``. An x3270-family client
    ignores 3270-DATA until it has seen that BIND, so querying first never
    gets a reply. Returns (port, result, thread); result["model"] is filled
    once the client has been queried."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    result = {}

    def serve():
        conn = None
        try:
            conn, _ = srv.accept()
            model, _ = server.tn3270_negotiate(conn)
            sock = conn
            if model.tn3270e:
                sock = server.TN3270EStream(
                    conn, responses=model.tn3270e_responses, sysreq=model.tn3270e_sysreq,
                    bind_image=model.tn3270e_bind_image,
                    contention=model.tn3270e_contention)
                if model.tn3270e_bind_image:
                    sock.send_bind()
            result["model"] = server.query_terminal(sock, model)
        except Exception as exc:            # pragma: no cover - diagnostics only
            result["err"] = repr(exc)
        finally:
            if conn is not None:
                conn.close()
            srv.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    return port, result, t


def test_ws3270_tn3270e_answers_read_partition_query():
    """A TN3270E s3270/ws3270 answers Read Partition Query once the session is
    bound. Usable area, colour, highlighting, and character sets / Graphic
    Escape fold into the model from that reply."""
    _require_emulator()
    port, result, t = _query_one_terminal()
    _out, trace = _drive_traced(port, ["Wait(4,Output)", "Quit()"])
    t.join(5)

    model = result.get("model")
    assert model is not None, result
    assert model.tn3270e is True
    assert server.QR_USABLE_AREA in model.query_caps
    assert server.QR_COLOR in model.query_caps
    assert server.QR_HIGHLIGHT in model.query_caps
    assert server.QR_CHARSETS in model.query_caps
    assert model.color is True
    assert model.graphic_escape is True
    # Model 2's usable area is 24x80, inside the 12-bit addressing cap (#348).
    assert (model.alt_rows, model.alt_cols) == (24, 80)
    assert model.alt_rows * model.alt_cols <= server.MAX_ADDRESSABLE_CELLS
    assert model.base_cgcsgid is not None
    assert (model.base_cgcsgid & 0xFFFF) == 37
    assert any((cg & 0xFFFF) == 310 for (_s, _f, _l, cg) in model.char_sets), model.char_sets
    assert "ReadPartition" in trace, trace[-2000:]
    assert "QueryReply" in trace, trace[-2000:]
    assert "WriteStructuredField error" not in trace, trace[-2000:]


def test_ws3270_charset_discovery_reports_graphic_escape():
    """Querying a real ws3270 (basic-TN3270 -E) decodes its Character Sets reply:
    the server discovers Graphic Escape support and the base/APL CGCSGIDs from the
    actual 0x85 payload — proving the parser works against a real terminal, and
    that #136's GE emission has a real capability to gate on."""
    _require_emulator()
    port, result, t = _query_one_terminal()
    _drive_traced(port, ["Wait(4,Output)", "Quit()"], basic=True)
    t.join(5)

    model = result.get("model")
    assert model is not None, result
    assert model.graphic_escape is True                  # advertises the GE set
    assert model.base_cgcsgid is not None
    assert (model.base_cgcsgid & 0xFFFF) == 37           # base CPGID 37 = CP037
    # The APL / line-drawing graphic set (CP310) GE draws from.
    assert any((cg & 0xFFFF) == 310 for (_s, _f, _l, cg) in model.char_sets), model.char_sets


def test_ws3270_german_charset_selects_cp273():
    """A German-configured ws3270 reports base CPGID 273 in its Character Sets
    reply; the server resolves that to the cp273 code page for the session —
    real discovery driving real code-page selection (not a synthetic reply)."""
    _require_emulator()
    port, result, t = _query_one_terminal()
    _drive_traced(port, ["Wait(4,Output)", "Quit()"], basic=True, charset="german")
    t.join(5)

    model = result.get("model")
    assert model is not None, result
    assert (model.base_cgcsgid & 0xFFFF) == 273           # CPGID 273 (German)
    assert server.code_page_for_model(model) == "cp273"


def test_ws3270_german_terminal_reads_cp273_encoded_text():
    """End-to-end code-page agreement: text the server encodes in cp273 is what a
    German ws3270 displays. '@' is 0x7C in cp037 but 0xB5 in cp273 — so if the
    server used the wrong page the emulator would show 'Ä' instead of '@'."""
    _require_emulator()
    from screen import Screen, Text

    # Render the screen under the German session page, exactly as handle_client
    # would once it resolved cp273 from the terminal's Character Sets reply.
    server._session.code_page = "cp273"
    try:
        record = Screen().add(Text(1, 1, "AT=@ END")).render()
    finally:
        del server._session.code_page

    port = _serve_one_screen(record)
    out, _ = _drive_traced(port, [
        "Wait(3,Output)", "Ascii()", "Wait(1,Seconds)", "Quit()",
    ], basic=True, charset="german")

    assert "AT=@ END" in out, out[-1500:]     # '@' round-tripped, not mangled to 'Ä'


def test_ws3270_ispf_menu_emphasises_keywords_via_hp():
    """The ISPF menu's <hp>-authored instruction line ("Enter X or PF3 to
    terminate ISPF.") emphasises its action keywords with SA colour runs. A real
    ws3270 processes the SetAttribute orders and renders the line — proving that
    declarative <hp> reaches the wire as #110's character-level SA mechanism."""
    _require_emulator()
    from dtl import load_panel

    scr = load_panel("ispf", ZUSER="IBMUSER ", ZTIME="13:45")
    port = _serve_one_screen(scr.render(color=True))
    out, trace = _drive_traced(port, [
        "Wait(3,Output)", "Ascii()", "Wait(1,Seconds)", "Quit()",
    ], basic=True)

    assert "SetAttribute" in trace, trace[-2000:]                 # SA on the wire
    assert "Enter X or PF3 to terminate ISPF." in out, out[-1500:]  # line intact


def test_ws3270_starttls_upgrades_a_plaintext_connection(tls_cert):
    """A real ws3270 connecting in the clear accepts the negotiated START-TLS
    upgrade and runs the whole session over TLS — logging in and reaching the ISPF
    menu — proving the in-band upgrade interoperates with a real emulator (which
    enables START-TLS by default). Contrast test_tls.py's implicit-TLS `L:` path."""
    _require_emulator()
    certfile, keyfile = tls_cert
    ctx = server.make_tls_context(certfile, keyfile)
    port = _serve_one_client(tls_context=ctx, starttls=True)
    out = _drive(port, [
        "Wait(20,InputField)",
        "String(IBMUSER)", "Tab()", "String(SYS1)", "Enter()",
        "Wait(20,Output)",
        "Ascii()",
        "Quit()",
    ], noverify=True)     # plaintext connect (no L:), accept the self-signed cert

    assert "ISPF Primary Option Menu" in out, out[-1500:]


def test_ws3270_logon_error_sounds_the_alarm():
    """A bad logon (wrong password) shows the error AND sounds the terminal alarm
    — real TSO/ISPF beeps on a logon error. tsomsgs marks those messages
    msgtype=WARNING, which sets the WCC sound-alarm bit; the emulator's trace
    records it. A *successful* logon panel carries no alarm."""
    _require_emulator()
    port = _serve_one_client()
    out, trace = _drive_traced(port, [
        "Wait(20,InputField)",
        "String(IBMUSER)", "Tab()", "String(WRONGPW)", "Enter()",
        "Wait(20,Output)",
        "Ascii()",
        "Quit()",
    ])
    assert "PASSWORD NOT CORRECT" in out, out[-1200:]
    assert "alarm" in trace, trace[-2000:]     # WCC sound-alarm bit on the error write


def test_ws3270_field_level_help_on_the_size_field():
    """Context-sensitive HELP: with the cursor in the logon Size field, PF1 shows
    that field's own help (sizehelp), not the panel's general help (tsohelp) —
    <dtafld help="sizehelp">. The server resolves the inbound cursor address to the
    field."""
    _require_emulator()
    port = _serve_one_client()
    out = _drive(port, [
        "Wait(20,InputField)",
        "MoveCursor(7,16)",     # into the Size field (row 7, data col 16)
        "PF(1)",                # HELP
        "Wait(10,Output)",
        "Ascii()",              # the field-help panel
        "PF(3)",                # return to logon
        "Wait(5,Output)",
        "Quit()",
    ])
    assert "Size Field HELP" in out, out[-1500:]     # sizehelp, not tsohelp
    assert "region size" in out                       # its body text


def test_ws3270_settings_action_bar_underlines_mnemonics():
    """The Settings panel's action bar underlines each choice's mnemonic letter
    (authored with <M>) via an SA highlight — verified on a real ws3270: its trace
    shows the SetAttribute order and the labels render."""
    _require_emulator()
    from dtl import load_panel

    scr = load_panel("settings")
    port = _serve_one_screen(scr.render(color=True))
    out, trace = _drive_traced(port, [
        "Wait(3,Output)", "Ascii()", "Wait(1,Seconds)", "Quit()",
    ], basic=True)

    assert "SetAttribute" in trace, trace[-2000:]        # mnemonic underline on the wire
    assert "Log/List" in out and "Colors" in out, out[-1500:]


def test_ws3270_help_works_inside_the_settings_overlay():
    """PF1 inside an overlay panel (the Settings action-bar panel, ISPF option 0)
    now shows its help — overlays ignored HELP entirely before. Verified on a real
    emulator: HELP from Settings brings up the help panel (ispfhelp)."""
    _require_emulator()
    port = _serve_one_client()
    out = _drive(port, [
        "Wait(20,InputField)",
        "String(IBMUSER)", "Tab()", "String(SYS1)", "Enter()",
        "Wait(20,Output)",          # ISPF menu
        "String(0)", "Enter()",     # option 0 -> Settings overlay
        "Wait(10,Output)",          # Settings panel (action bar)
        "Ascii()",
        "PF(1)",                    # HELP
        "Wait(10,Output)",
        "Ascii()",                  # the help panel
        "Quit()",
    ])
    assert "ISPF Settings" in out, out[-1500:]      # reached the Settings overlay
    assert "Menu - HELP" in out, out[-1500:]         # HELP (ispfhelp) then shown


def test_ws3270_help_works_on_a_pulldown_item():
    """PF1 with the cursor on an open pull-down item shows that item's own help
    (DTL <pdc help=...>). Verified on a real emulator: from Settings, opening the
    Log/List pull-down and pressing HELP on "Log Data Set defaults" brings up the
    loglisthelp panel."""
    _require_emulator()
    port = _serve_one_client()
    out = _drive(port, [
        "Wait(20,InputField)",
        "String(IBMUSER)", "Tab()", "String(SYS1)", "Enter()",
        "Wait(20,Output)",              # ISPF menu
        "String(0)", "Enter()",         # option 0 -> Settings overlay
        "Wait(10,Output)",              # Settings panel (action bar)
        "MoveCursor(0,2)", "Enter()",   # cursor on "Log/List" choice -> open pull-down
        "Wait(10,Output)",
        "Ascii()",                      # the open pull-down
        "MoveCursor(2,2)", "PF(1)",     # HELP on the "Log Data Set defaults" item
        "Wait(10,Output)",
        "Ascii()",                      # the item help panel
        "Quit()",
    ])
    assert "Log Data Set defaults" in out, out[-1500:]        # pull-down opened
    assert "Log Data Set Defaults HELP" in out, out[-1500:]   # item help then shown


def _animation_frames():
    """Three partial Writes: a text + RA fill, a GE rule, then the closing text.

    Each later frame patches the buffer; nothing erases it. ALPHA and the dash
    run land first, the graphic rule second, and CHARLIE replaces ALPHA last.
    """
    from screen import GraphicText, Screen, Text

    scr = Screen()
    return [
        scr.render_partial([Text(1, 1, "ALPHA"), Text(3, 0, "-" * 10)]),
        scr.render_partial([GraphicText.box_top(5, 0, 22)]),
        scr.render_partial([Text(1, 1, "CHARLIE")]),
    ]


def _serve_animation(frames, fps):
    """Negotiate one client, unlock a starter screen, then play ``frames``.

    The starter screen restores the keyboard so the emulator can send one AID.
    That AID locks the keyboard; the scheduler then keeps it locked (and, under
    TN3270E CONTENTION-RESOLUTION, withholds SEND-DATA) until the last frame.
    Returns ``(port, thread, errors)``.
    """
    import session as app
    from screen import Field, Screen, Text

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    errors = []

    def serve():
        try:
            conn, _ = srv.accept()
            model, _ = server.tn3270_negotiate(conn)
            sock = conn
            if model.tn3270e:
                sock = server.TN3270EStream(
                    conn, responses=model.tn3270e_responses,
                    sysreq=model.tn3270e_sysreq,
                    bind_image=model.tn3270e_bind_image,
                    contention=model.tn3270e_contention)
                if model.tn3270e_bind_image:
                    sock.send_bind()
            transport = server.SocketTransport(sock)
            # One unlocked screen so the emulator can Enter. The AID locks the
            # keyboard; only the last animation frame may unlock it.
            ready = (Screen()
                     .add(Text(0, 1, "READY"))
                     .add(Field(0, 10, 8, cursor=True)))
            transport.send(ready.render())
            if server.read_client_input(sock) is None:
                errors.append(RuntimeError("client disconnected before the animation"))
                return
            app.play_frames(transport, frames, fps=fps)
            sock.settimeout(15)
            try:
                while sock.recv(4096):
                    pass
            except OSError:
                pass
        except Exception as exc:
            errors.append(exc)
        finally:
            srv.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return port, thread, errors


def _serve_built(build, query=False):
    """Negotiate one client and send ``build(model)`` as its only screen.

    The record is built from the terminal type the emulator just negotiated, so
    a page flip can choose Erase/Write or Erase/Write Alternate from the real
    model. ``query`` runs Read Partition Query first and passes the model the
    reply was folded into, the same order as ``handle_client``. The socket
    stays open until the client quits, same as an animation. Returns
    ``(port, thread, errors)``.
    """
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    errors = []

    def serve():
        try:
            conn, _ = srv.accept()
            model, _ = server.tn3270_negotiate(conn)
            sock = conn
            if model.tn3270e:
                sock = server.TN3270EStream(
                    conn, responses=model.tn3270e_responses,
                    sysreq=model.tn3270e_sysreq,
                    bind_image=model.tn3270e_bind_image,
                    contention=model.tn3270e_contention)
                if model.tn3270e_bind_image:
                    sock.send_bind()
            if query:
                model = server.query_terminal(sock, model)
            server.SocketTransport(sock).send(build(model))
            sock.settimeout(15)
            try:
                while sock.recv(4096):
                    pass
            except OSError:
                pass
        except Exception as exc:
            errors.append(exc)
        finally:
            srv.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return port, thread, errors


def _action_results(out):
    """``(data_text, status_line, outcome)`` for each s3270 action.

    ``outcome`` is ``ok`` or ``error``. Ascii() fills ``data_text``; a Wait
    leaves it empty and reports the keyboard on ``status_line`` (``U`` unlocked,
    ``L`` locked).
    """
    results, data, status = [], [], None
    for line in out.splitlines():
        if line.startswith("data:"):
            data.append(line.split(":", 1)[1])
        elif line.strip() in ("ok", "error"):
            results.append(("\n".join(data), status or "", line.strip()))
            data, status = [], None
        else:
            status = line
    return results


def test_s3270_animation_frames_render_and_unlock_on_the_last():
    """Partial Write frames play without an AID between them.

    Enter locks the keyboard and the action does not return until a later
    Write restores it — s3270 will not read the next command while
    OIA_LOCKED is set. The scheduler's intermediate frames leave that lock
    alone; the last frame clears it. The screen that follows is the three
    patches composed (the RA dashes, the GE rule, and CHARLIE), not a
    repaint. Skipped when no s3270/ws3270 is installed, same as the other
    smoke tests.
    """
    _require_emulator()
    port, thread, errors = _serve_animation(_animation_frames(), fps=1)
    out, trace = _drive_traced(port, [
        "Wait(15,InputField)",  # starter screen, keyboard restored
        "Enter()",              # the only AID; blocks until the last frame
        "Wait(2,Unlock)",       # keyboard is already restored
        "Ascii()",
        "Quit()",
    ])
    thread.join(5)
    assert not errors, errors
    assert "error" not in [ln.strip() for ln in out.splitlines()], out[-2000:]

    results = _action_results(out)
    screens = [text for text, _status, outcome in results if "CHARLIE" in text]
    assert screens, out[-2000:]
    screen = screens[-1]
    # Every frame's patch is still visible: dashes (RA), the box (GE), and
    # the last frame's text. READY is the starter screen, which a partial
    # Write does not erase.
    assert "CHARLIE" in screen and "ALPHA" not in screen, screen
    assert "READY" in screen and "----------" in screen, screen
    assert "┌" in screen or "─" in screen, screen
    # Wait(Unlock) after Enter succeeded: the status line is unlocked.
    unlock = [status for text, status, outcome in results
              if outcome == "ok" and not text and status.startswith("U ")]
    assert unlock, out[-1500:]

    # The three animation records, in order, with keyboard-restore only on
    # the last. Enter's lock is cleared by that restoring Write and not before.
    # The trace truncates long lines with " ...", so the closing quote on
    # CHARLIE is not always present.
    alpha = trace.find("'ALPHA'")
    graphic = trace.find("GraphicEscape")
    restore = trace.find("< Write(reset,restore)")
    charlie = trace.find("'CHARLIE")
    aid_lock = trace.find("Keyboard lock(key_AID)")
    assert -1 not in (alpha, graphic, restore, charlie, aid_lock), trace[-2500:]
    assert alpha < graphic < restore < charlie, trace[-2500:]
    assert trace.count("< Write(reset,restore)") == 1
    # The dash run and the box rule are RA orders (the box's is GE'd). The
    # trace truncates each Write onto one line, so count the order by name.
    assert trace.find("RepeatToAddress") != -1, trace[-2500:]
    unlock_at = trace.find("Keyboard unlock(do_reset)", aid_lock)
    assert restore < unlock_at, trace[-2500:]
    assert "Keyboard unlock(do_reset)" not in trace[aid_lock:restore]

    # Enter blocked for the whole sequence (a 1s gap before each of the last
    # two frames). An earlier restore would have let it return in well under
    # a second.
    elapsed = [float(status.split()[-1])
               for _text, status, outcome in results
               if outcome == "ok" and status.split()[-1][:1].isdigit()]
    assert elapsed and max(elapsed) >= 1.5, (elapsed, out[-800:])


def test_s3270_attention_pulse_keeps_the_message_and_unlocks():
    """A Modify Field pulse beeps, then retints the message without erasing it.

    Enter locks the keyboard. The alarm record paints the text; the next
    Writes are Modify Field only, and the last one unlocks. The starter
    screen is still there, so the pulse did not repaint the buffer. Back to
    back (``fps=0``): no timed gap. Skipped when no s3270/ws3270 is installed.
    """
    _require_emulator()
    from effects import attention_frames
    from screen import Color, Screen, Text

    screen = Screen()
    item = Text(2, 1, "LOOK HERE", color=Color.RED)
    screen.add(item)
    frames = attention_frames(
        screen, item, alarm=True, color=True, pulse=True, steps=2, partial=True)
    port, thread, errors = _serve_animation(frames, fps=0)
    out, trace = _drive_traced(port, [
        "Wait(10,InputField)",
        "Enter()",
        "Wait(2,Unlock)",
        "Ascii()",
        "Quit()",
    ], model="3279-2-E")
    thread.join(5)
    assert not errors, errors
    assert "error" not in [ln.strip() for ln in out.splitlines()], out[-2000:]
    assert "Data stream error" not in trace
    assert "LOOK HERE" in out, out[-1500:]
    assert "READY" in out, out[-1500:]
    assert "alarm" in trace, trace[-2500:]
    assert trace.count("ModifyField") >= 2, trace[-2500:]

    lock = trace.find("Keyboard lock(key_AID)")
    restore = trace.find("Keyboard unlock(do_reset)", lock)
    assert lock != -1 and restore != -1, trace[-2500:]
    assert trace.find("ModifyField", lock) < restore, trace[-2500:]
    assert "Keyboard unlock(do_reset)" not in trace[lock:trace.find("ModifyField", lock)]


def test_s3270_effects_demo_renders_and_unlocks():
    """The EFFECTS command plays the demo and the keyboard is unlocked at the end.

    Log on, type EFFECTS, and Enter. Enter locks the keyboard; the scheduler
    keeps it locked until the last frame, which is what lets the next action
    run. The screen then shows the box, the filled bar, the marquee, the
    sprite, and DONE. PF3 returns to the Primary Option Menu. Skipped when no
    s3270/ws3270 is installed, same as the other smoke tests.
    """
    _require_emulator()
    port = _serve_one_client()
    out, trace = _drive_traced(port, [
        "Wait(20,InputField)",
        "String(IBMUSER)", "Tab()", "String(SYS1)", "Enter()",
        "Wait(20,Output)",           # ISPF menu, cursor in the option field
        "String(EFFECTS)", "Enter()",
        "Wait(5,Unlock)",            # the last frame restored the keyboard
        "Ascii()",
        "PF(3)",
        "Wait(10,Output)",
        "Ascii()",
        "Quit()",
    ])
    assert "error" not in [ln.strip() for ln in out.splitlines()], out[-2000:]

    results = _action_results(out)
    screens = [text for text, _status, outcome in results if "DONE" in text]
    assert screens, out[-2000:]
    screen = screens[-1]
    assert "Effects" in screen, screen
    assert "DEMO" in screen, screen
    assert "<*>" in screen, screen
    assert "#" * 8 in screen, screen
    # GE line drawing: Unicode box glyphs, or the emulator's ASCII fallback.
    assert ("─" in screen) or ("-" * 8 in screen) or ("┌" in screen), screen
    assert out.find("DONE") < out.rfind("ISPF Primary Option Menu"), out[-1500:]

    unlock = [status for text, status, outcome in results
              if outcome == "ok" and not text and status.startswith("U ")]
    assert unlock, out[-1500:]

    # The Enter that started the demo locked the keyboard. Erase/Write of the
    # panel clears OIA_TWAIT (traced as Keyboard unlock(ctlr_write)) but leaves
    # OIA_LOCKED set; only the last frame's restoring Write clears that lock.
    done = trace.rfind("'DONE")
    assert done != -1, trace[-2500:]
    lock = trace.rfind("Keyboard lock(key_AID)", 0, done)
    assert lock != -1, trace[-2500:]
    assert "Keyboard unlock(do_reset)" not in trace[lock:done], trace[lock:done][-800:]
    assert trace[lock:done].count("Write(reset,restore)") == 1
    assert trace.find("Keyboard unlock(do_reset)", done) != -1, trace[done:done + 800]
    assert trace.rfind("GraphicEscape", lock, done) != -1, trace[-2500:]
    assert trace.rfind("RepeatToAddress", lock, done) != -1, trace[-2500:]


def _drive_transition(frames):
    """Play ``frames`` after one Enter and return ``(output, trace, errors)``."""
    port, thread, errors = _serve_animation(frames, fps=10)
    out, trace = _drive_traced(port, [
        "Wait(15,InputField)",
        "Enter()",
        "Wait(3,Unlock)",
        "Ascii()",
        "Quit()",
    ])
    thread.join(5)
    return out, trace, errors


def _assert_transition_unlocked(out, trace, errors, marker):
    """The sequence was more than one Write and the destination restored the keyboard."""
    assert not errors, errors
    assert "error" not in [ln.strip() for ln in out.splitlines()], out[-2000:]
    assert "Data stream error" not in trace

    results = _action_results(out)
    screens = [text for text, _status, outcome in results if marker in text]
    assert screens, out[-2000:]
    assert "READY" not in screens[-1], screens[-1]

    lock = trace.find("Keyboard lock(key_AID)")
    restore = trace.find("< EraseWrite(reset,restore,resetMDT)", lock)
    assert lock != -1 and restore != -1, trace[-2500:]
    window = trace[lock:restore]
    # The curtain is plain Writes. The destination Erase/Write is what unlocks.
    assert window.count("< Write(reset)") >= 2, window[-1500:]
    assert "< Write(reset,restore)" not in window
    assert "Keyboard unlock(do_reset)" not in window
    assert trace.find("Keyboard unlock(do_reset)", restore) != -1, trace[restore:restore + 800]
    assert "RepeatToAddress" in window, window[-1500:]


def test_s3270_wipe_ends_on_the_destination_unlocked():
    """A wipe sends several Writes, then the destination, and unlocks the keyboard.

    Enter locks the keyboard. The row fills leave it locked; the destination
    Erase/Write restores it, and Ascii() is that screen. Skipped when no
    s3270/ws3270 is installed, same as the other smoke tests.
    """
    _require_emulator()
    from effects import wipe
    from screen import Screen, Text

    dest = Screen().add(Text(2, 1, "DESTINATION")).add(Text(4, 1, "ARRIVED"))
    out, trace, errors = _drive_transition(wipe(Screen(), dest, steps=4, fill="#"))
    _assert_transition_unlocked(out, trace, errors, "DESTINATION")
    assert "ARRIVED" in out, out[-1500:]


def test_s3270_scroll_ends_on_the_destination_unlocked():
    """A scroll is more than one Write and ends on the destination, unlocked.

    Same keyboard contract as a wipe: the revealed rows are plain Writes, and
    the last record is the destination Erase/Write. Skipped when no emulator
    is installed.
    """
    _require_emulator()
    from effects import scroll
    from screen import Screen, Text

    dest = Screen().add(Text(2, 1, "SCROLLED")).add(Text(20, 1, "TAIL"))
    out, trace, errors = _drive_transition(scroll(Screen(), dest, steps=4))
    _assert_transition_unlocked(out, trace, errors, "SCROLLED")
    assert "TAIL" in out, out[-1500:]


def _flip_scene(model):
    from effects import page_flip
    from screen import Screen, Text

    scene = Screen().add(Text(1, 1, "FLIPPED")).add(Text(30, 1, "ROW30"))
    return page_flip(scene, model)


def test_s3270_page_flip_uses_ewa_on_model_3():
    """A model-3 page flip is Erase/Write Alternate and shows a row past 24.

    Row 30 exists only on the 32-row alternate space. The trace command is
    EraseWriteAlternate, and Ascii() contains that row. Skipped when no
    emulator is installed.
    """
    _require_emulator()
    port, thread, errors = _serve_built(_flip_scene)
    out, trace = _drive_traced(port, [
        "Wait(5,Output)",
        "Ascii()",
        "Quit()",
    ], model="3", wait="output")
    thread.join(5)
    assert not errors, errors
    assert "Data stream error" not in trace
    assert "FLIPPED" in out and "ROW30" in out, out[-2000:]
    assert "< EraseWriteAlternate(reset,restore,resetMDT)" in trace, trace[-2000:]


def test_s3270_page_flip_on_model_2_is_erase_write():
    """Model 2 has no larger alternate, so the page flip is a normal Erase/Write.

    The row that only fits on a model-3 screen is not sent, and the trace has
    no EraseWriteAlternate. Skipped when no emulator is installed.
    """
    _require_emulator()
    port, thread, errors = _serve_built(_flip_scene)
    out, trace = _drive_traced(port, [
        "Wait(5,Output)",
        "Ascii()",
        "Quit()",
    ], model="2", wait="output")
    thread.join(5)
    assert not errors, errors
    assert "Data stream error" not in trace
    assert "FLIPPED" in out, out[-2000:]
    assert "ROW30" not in out
    assert "EraseWriteAlternate" not in trace
    assert "< EraseWrite(reset,restore,resetMDT)" in trace, trace[-2000:]


def _fit_scene(model):
    """A WIDTH/DEPTH FIT panel on the model's addressable canvas.

    Row 30 exists on model 4 (43x80) and not on model 2. Column 100 exists on
    model 5 (27x132). Row 55 exists only on a usable area this server refuses
    (#348), so a correct render never includes it.
    """
    from dtl import load_dtl
    from effects import addressable_canvas
    from screen import Text

    rows, cols = addressable_canvas(model)
    screen = load_dtl('<panel width="FIT" depth="FIT">Canvas</panel>',
                      fit_rows=rows, fit_cols=cols)
    screen.add(Text(1, 1, "FITTED"))
    if rows > 30:
        screen.add(Text(30, 1, "ROW30"))
    if cols > 100:
        screen.add(Text(5, 100, "COL100"))
    if rows > 55:
        screen.add(Text(55, 1, "ROW55"))
    return screen.render()


def _drive_fit(model, extra=None):
    """Query the emulator, then send the FIT panel built from that reply."""
    port, thread, errors = _serve_built(_fit_scene, query=True)
    out, trace = _drive_traced(port, [
        "Wait(5,Output)",
        "Ascii()",
        "Quit()",
    ], model=model, extra=extra, wait="output")
    thread.join(5)
    return out, trace, errors


def test_s3270_fit_panel_on_model_4_uses_the_43_row_canvas():
    """A model-4 FIT panel is Erase/Write Alternate and shows row 30.

    The server queries the terminal first, then sizes WIDTH/DEPTH FIT from
    the usable area. Skipped when no s3270/ws3270 is installed.
    """
    _require_emulator()
    out, trace, errors = _drive_fit("4")
    assert not errors, errors
    assert "Data stream error" not in trace
    assert "FITTED" in out and "ROW30" in out, out[-2000:]
    assert "ROW55" not in out
    assert "< EraseWriteAlternate(reset,restore,resetMDT)" in trace, trace[-2000:]


def test_s3270_fit_panel_on_model_5_uses_the_132_column_canvas():
    """A model-5 FIT panel is Erase/Write Alternate and shows column 100.

    Skipped when no s3270/ws3270 is installed.
    """
    _require_emulator()
    out, trace, errors = _drive_fit("5")
    assert not errors, errors
    assert "Data stream error" not in trace
    assert "FITTED" in out and "COL100" in out, out[-2000:]
    assert "< EraseWriteAlternate(reset,restore,resetMDT)" in trace, trace[-2000:]


def test_s3270_fit_panel_on_model_2_is_erase_write():
    """Model 2's canvas is the 24x80 default, so FIT is a normal Erase/Write.

    Skipped when no s3270/ws3270 is installed.
    """
    _require_emulator()
    out, trace, errors = _drive_fit("2")
    assert not errors, errors
    assert "Data stream error" not in trace
    assert "FITTED" in out, out[-2000:]
    assert "ROW30" not in out and "COL100" not in out
    assert "EraseWriteAlternate" not in trace
    assert "< EraseWrite(reset,restore,resetMDT)" in trace, trace[-2000:]


def test_s3270_popup_overlays_the_menu_and_pf3_dismisses():
    """POPUP paints a GE box and WINTITLE over the menu, the field takes
    input, and PF3 returns to the menu.

    The menu title is still on the glass beside the box: the pop-up is one
    Write, not an erase. Typing lands in the field. PF3 is the existing EXIT
    path, and the menu repaint removes the box. One round trip, no animation
    delay. Skipped when no s3270/ws3270 is installed.
    """
    _require_emulator()
    port = _serve_one_client()
    out, trace = _drive_traced(port, [
        "Wait(15,InputField)",
        "String(IBMUSER)", "Tab()", "String(SYS1)", "Enter()",
        "Wait(15,Output)",
        "String(POPUP)", "Enter()",
        "Wait(10,InputField)",
        "Ascii()",
        "String(HELLO)",
        "Ascii()",
        "PF(3)",
        "Wait(10,Output)",
        "Ascii()",
        "Quit()",
    ])
    assert "error" not in [ln.strip() for ln in out.splitlines()], out[-2000:]
    assert "Data stream error" not in trace

    results = _action_results(out)
    screens = [text for text, _status, outcome in results if text]
    overlay = next(text for text in screens if "Pop-Up" in text)
    assert "ISPF Primary Option Menu" in overlay, overlay
    assert "HELLO" in overlay or any("HELLO" in text for text in screens), screens
    assert ("┌" in overlay) or ("─" in overlay) or ("-" * 8 in overlay), overlay
    menu = screens[-1]
    assert "ISPF Primary Option Menu" in menu, menu
    assert "Pop-Up" not in menu

    # The GE rules belong to a plain Write, after the menu's Erase/Write.
    # That Write does not erase, which is why the menu title is still visible.
    graphic = trace.find("GraphicEscape")
    write_at = trace.rfind("< Write(", 0, graphic)
    erase_at = trace.rfind("< EraseWrite(", 0, graphic)
    assert graphic != -1 and write_at != -1 and write_at > erase_at, trace[-2000:]


def test_s3270_intensify_blink_and_charset_run():
    """Intensify, a blinking alarm line, and an APL character-set run.

    One screen, one basic connection, no AID and no pause: Output, Ascii,
    Quit. The trace must carry highlight 0xF8, highlight blink, and
    ``28 43 F1`` … ``28 43 00``. The text after the line-drawing run is still
    EBCDIC, so the APL set did not bleed. Skipped when no emulator is
    installed.
    """
    _require_emulator()
    from screen import Screen, Text, Color, Highlight, Line, charset_run

    bar = bytes([Line.HORIZONTAL.value]) * 4
    scr = (Screen()
           .add(Text(1, 1, "INTENSE", highlight=Highlight.INTENSIFY,
                     color=Color.YELLOW))
           .add(Text(2, 1, "ALARM", highlight=Highlight.BLINK, color=Color.RED))
           .add(Text.rich(3, 1, [charset_run(bar), (" AFTER", None)]))
           .add(Text(4, 1, "PLAIN")))
    port = _serve_one_screen(scr.render(color=True))
    out, trace = _drive_traced(port, [
        "Wait(3,Output)",
        "Ascii()",
        "Quit()",
    ], model="3279-2-E", basic=True)
    assert "Data stream error" not in trace
    flat = "".join(trace.lower().split())
    assert "41f8" in flat, trace[-2000:]
    assert "41f1" in flat, trace[-2000:]
    assert "2843f1" in flat and "284300" in flat, trace[-2000:]
    assert "INTENSE" in out and "ALARM" in out, out[-1500:]
    assert "AFTER" in out and "PLAIN" in out, out[-1500:]


def test_s3270_oversize_fit_panel_keeps_the_type_string_canvas():
    """An -oversize usable area past the cap does not crash the render.

    s3270 advertises 132x60 only in the Query Reply; the type string stays the
    24x80 default. The server logs that rejection and keeps the type-string
    geometry, so the FIT panel is a normal Erase/Write: FITTED is on screen
    and the rows that exist only past 24 are not. Skipped when no emulator
    is installed.
    """
    _require_emulator()
    out, trace, errors = _drive_fit("4", extra=["-oversize", "132x60"])
    assert not errors, errors
    assert "Data stream error" not in trace
    assert "FITTED" in out, out[-2000:]
    assert "ROW30" not in out and "ROW55" not in out
    assert "EraseWriteAlternate" not in trace
    assert "< EraseWrite(reset,restore,resetMDT)" in trace, trace[-2000:]


def _serve_two_records(first, second):
    """Negotiate one client, send ``first``, then ``second`` after one AID.

    No login and no timed frames. The socket stays open until the client
    quits. Returns ``(port, thread, errors)``.
    """
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    errors = []

    def serve():
        try:
            conn, _ = srv.accept()
            model, _ = server.tn3270_negotiate(conn)
            sock = conn
            if model.tn3270e:
                sock = server.TN3270EStream(
                    conn, responses=model.tn3270e_responses,
                    sysreq=model.tn3270e_sysreq,
                    bind_image=model.tn3270e_bind_image,
                    contention=model.tn3270e_contention)
                if model.tn3270e_bind_image:
                    sock.send_bind()
            transport = server.SocketTransport(sock)
            transport.send(first)
            if server.read_client_input(sock) is None:
                errors.append(RuntimeError("client disconnected before the pane update"))
                return
            transport.send(second)
            sock.settimeout(15)
            try:
                while sock.recv(4096):
                    pass
            except OSError:
                pass
        except Exception as exc:
            errors.append(exc)
        finally:
            srv.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return port, thread, errors


def test_s3270_split_view_updates_one_pane_and_leaves_the_other():
    """Two GE panes, then a partial Write that changes only the left one.

    The first screen shows ALPHA, LIST, and DETAIL inside the boxes. Enter
    is answered by one Write of the left pane's first line. BETA replaces
    ALPHA; LIST and DETAIL stay, which is the other pane (and the rest of
    the left pane) not being redrawn. The trace is Erase/Write then Write,
    with Graphic Escape and no Create/Activate/Destroy Partition. One basic
    connection, no login and no frame delay. Skipped when no emulator is
    installed.
    """
    _require_emulator()
    from effects import pane_text, render_pane, split_view
    from screen import Field, Screen

    # A field below the panes lets s3270's initial Wait(InputField) finish.
    # The partial Write does not address it, so it stays on the glass.
    screen = Screen()
    left, right = split_view(1, 1, 70, 10, gap=1)
    screen.items.extend(left.frame)
    screen.items.extend(right.frame)
    screen.items.extend(pane_text(left, ["ALPHA", "LIST"]))
    screen.items.extend(pane_text(right, ["DETAIL"]))
    screen.add(Field(22, 2, 4, default="OK", cursor=True))
    port, thread, errors = _serve_two_records(
        screen.render(),
        render_pane(screen, left, pane_text(left, ["BETA"])),
    )
    out, trace = _drive_traced(port, [
        "Wait(5,InputField)",
        "Ascii()",
        "Enter()",
        "Wait(3,Unlock)",
        "Ascii()",
        "Quit()",
    ], basic=True)
    thread.join(5)
    assert not errors, errors
    assert "error" not in [ln.strip() for ln in out.splitlines()], out[-2000:]
    assert "Data stream error" not in trace

    results = _action_results(out)
    screens = [text for text, _status, outcome in results if text]
    assert len(screens) >= 2, out[-2000:]
    before, after = screens[0], screens[-1]
    assert "ALPHA" in before and "LIST" in before and "DETAIL" in before, before
    assert "BETA" in after and "ALPHA" not in after, after
    assert "LIST" in after and "DETAIL" in after, after
    assert ("─" in before) or ("-" * 8 in before) or ("┌" in before), before
    assert ("─" in after) or ("-" * 8 in after) or ("┌" in after), after

    erase = trace.find("< EraseWrite(reset,restore,resetMDT)")
    write = trace.find("< Write(reset,restore)", erase + 1 if erase != -1 else 0)
    assert erase != -1 and write != -1 and erase < write, trace[-2500:]
    assert "GraphicEscape" in trace
    assert "CreatePartition" not in trace
    assert "ActivatePartition" not in trace
    assert "DestroyPartition" not in trace
    assert "WriteStructuredField" not in trace


def test_s3270_demo_gallery_loops_and_pf3_returns_to_zuser():
    """Option 13 then 5 opens the gallery, and copper is still moving later.

    Log on, open z/OS User Applications, open the gallery, and start copper.
    The keyboard unlocks on the first frame. After longer than one cycle the
    glass is still the intro, and a second snapshot differs from the first,
    so it looped instead of stopping on the gallery. PF3 returns to the
    gallery; PF3 again returns to z/OS User Applications. Skipped when no
    s3270/ws3270 is installed.
    """
    _require_emulator()
    from demo import TARGET_FPS, _FRAMES

    # Longer than one copper cycle, plus a little for the first frame that
    # Enter() already waited out.
    pause = int(_FRAMES["1"] / TARGET_FPS) + 2
    port = _serve_one_client()
    out, trace = _drive_traced(port, [
        "Wait(20,InputField)",
        "String(IBMUSER)", "Tab()", "String(SYS1)", "Enter()",
        "Wait(20,Output)",
        "String(13)", "Enter()",
        "Wait(10,Output)",
        "String(5)", "Enter()",
        "Wait(10,Output)",
        "Ascii()",                 # the gallery, before the intro
        "String(1)", "Enter()",    # returns when the first frame unlocks
        f"Wait({pause},Seconds)",
        "Ascii()",
        "Wait(1,Seconds)",
        "Ascii()",
        "PF(3)",
        "Wait(10,Output)",
        "Ascii()",                 # gallery again
        "PF(3)",
        "Wait(10,Output)",
        "Ascii()",                 # z/OS User Applications
        "Quit()",
    ])
    assert "error" not in [ln.strip() for ln in out.splitlines()], out[-2500:]
    assert "Data stream error" not in trace

    results = _action_results(out)
    screens = [text for text, _status, outcome in results if outcome == "ok" and text]
    gallery = next(s for s in screens if "DEMO Gallery" in s)
    assert "Demoscene" in gallery or "1" in gallery
    played = [s for s in screens if "COPPER" in s and "DEMO Gallery" not in s]
    assert len(played) >= 2, screens
    assert played[0] != played[1]
    assert "<*>" in played[0] or "<*>" in played[1]
    after = screens[screens.index(played[-1]) + 1:]
    assert any("DEMO Gallery" in s for s in after), after
    assert any("z/OS User Applications" in s for s in after), after


def _play_saver(option, label, marker):
    """Open 13.5, play one screensaver, and return the Ascii screens and trace."""
    from demo import TARGET_FPS, _FRAMES, resolve_intro

    pause = int(_FRAMES[resolve_intro(option)] / TARGET_FPS) + 2
    port = _serve_one_client()
    out, trace = _drive_traced(port, [
        "Wait(20,InputField)",
        "String(IBMUSER)", "Tab()", "String(SYS1)", "Enter()",
        "Wait(20,Output)",
        "String(13)", "Enter()",
        "Wait(10,Output)",
        "String(5)", "Enter()",
        "Wait(10,Output)",
        "Ascii()",
        f"String({option})", "Enter()",
        f"Wait({pause},Seconds)",
        "Ascii()",
        "Wait(1,Seconds)",
        "Ascii()",
        "PF(3)",
        "Wait(10,Output)",
        "Ascii()",
        "PF(3)",
        "Wait(10,Output)",
        "Ascii()",
        "Quit()",
    ])
    assert "error" not in [ln.strip() for ln in out.splitlines()], out[-2500:]
    assert "Data stream error" not in trace
    results = _action_results(out)
    screens = [text for text, _status, outcome in results if outcome == "ok" and text]
    gallery = next(s for s in screens if "DEMO Gallery" in s)
    assert "After Dark" in gallery
    assert label in gallery
    played = [s for s in screens if marker in s and "DEMO Gallery" not in s]
    assert len(played) >= 2, screens
    assert played[0] != played[1]
    after = screens[screens.index(played[-1]) + 1:]
    assert any("DEMO Gallery" in s for s in after), after
    assert any("z/OS User Applications" in s for s in after), after
    return played


def test_s3270_toasters_loop_until_pf3():
    """Option 8 keeps the toasters moving, and PF3 returns to the gallery.

    Skipped when no s3270/ws3270 is installed.
    """
    _require_emulator()
    _play_saver("8", "Toasters", "TOASTERS")


def test_s3270_flag_shows_stars_and_pf3_returns():
    """FLAG loops a starred canton until PF3. Skipped with no emulator."""
    _require_emulator()
    played = _play_saver("FLAG", "Flag", "FLAG")
    assert any("*" in screen for screen in played), played[0][:400]
