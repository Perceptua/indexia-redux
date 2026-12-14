#!/usr/bin/env python3
"""Under --tailscale, a client that stalls mid-handshake must not stop the server for everyone else.

The regression: make_server wrapped the *listening* socket in TLS, which puts each handshake
inside accept() on the one serve_forever thread. A path-MTU black hole on the tailnet let a
browser's SYN through but never its certificate flight, the handshake hung, and every other
device then timed out against a server that looked healthy from the inside.
TLSThreadingHTTPServer moves the handshake into the per-connection worker thread.

Needs no database: the route under test is the static page, and the cert is a throwaway self-signed
one made with openssl in a temp directory.
"""
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time

import lib

sys.path.insert(0, os.path.join(lib.REPO, "scripts"))
import ui  # noqa: E402

check = lib.check

if not shutil.which("openssl"):
    lib.skip("TLS handshake isolation", "openssl is not installed to make a test cert")
    lib.report_and_exit()

tmp = tempfile.mkdtemp(prefix="indexia-tls-")
cert, key = os.path.join(tmp, "cert.pem"), os.path.join(tmp, "key.pem")
subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                "-subj", "/CN=localhost", "-keyout", key, "-out", cert],
               check=True, capture_output=True)

ui.TLS_HANDSHAKE_TIMEOUT = 2.0   # short, so the timeout check below finishes in seconds
httpd = ui.make_server(None, host="127.0.0.1", port=0, writable=False, tls=(cert, key))
port = httpd.server_address[1]
threading.Thread(target=httpd.serve_forever, daemon=True).start()

client_ctx = ssl.create_default_context()
client_ctx.check_hostname = False
client_ctx.verify_mode = ssl.CERT_NONE


def https_get(path="/", timeout=5):
    """Status line of one HTTPS GET, or the exception's name on failure."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as raw:
            with client_ctx.wrap_socket(raw, server_hostname="localhost") as s:
                s.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                          "Connection: close\r\n\r\n".encode())
                return s.recv(64).split(b"\r\n", 1)[0].decode()
    except Exception as e:  # noqa: BLE001 — the name is the diagnostic
        return type(e).__name__


try:
    check("serves HTTPS at all", https_get().endswith("200 OK"), https_get())

    # Open TCP connections and never send a ClientHello: the stalled-handshake client.
    stalled = [socket.create_connection(("127.0.0.1", port)) for _ in range(3)]
    time.sleep(0.2)   # let the server accept them, so they are not just sitting in the backlog
    t0 = time.monotonic()
    got = https_get(timeout=3)
    took = time.monotonic() - t0
    check("a stalled handshake does not block other clients", got.endswith("200 OK"),
          f"{got!r} in {took:.2f}s")
    check("…and the good client is answered promptly", took < 1.0, f"{took:.2f}s")

    # The server gives up on a stalled client after TLS_HANDSHAKE_TIMEOUT and closes it.
    stalled[0].settimeout(ui.TLS_HANDSHAKE_TIMEOUT + 3)
    try:
        closed = stalled[0].recv(1) == b""
    except (ConnectionResetError, socket.timeout) as e:
        closed = isinstance(e, ConnectionResetError)
    check("a stalled client is dropped after the handshake timeout", closed)
    for s in stalled:
        s.close()

    # Plain HTTP on the TLS port fails its handshake and must not take the server with it.
    with socket.create_connection(("127.0.0.1", port), timeout=3) as raw:
        raw.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        try:
            raw.recv(64)
        except OSError:
            pass
    check("plain HTTP on the TLS port leaves the server serving", https_get().endswith("200 OK"))

    # A bad cert still fails at startup, not on the first request.
    bad = os.path.join(tmp, "bad.pem")
    open(bad, "w").write("not a cert")
    try:
        ui.make_server(None, host="127.0.0.1", port=0, writable=False, tls=(bad, key))
        check("a bad cert fails in make_server", False, "no error raised")
    except (ssl.SSLError, OSError) as e:
        check("a bad cert fails in make_server", True, type(e).__name__)
finally:
    httpd.shutdown()
    httpd.server_close()
    shutil.rmtree(tmp, ignore_errors=True)

lib.report_and_exit()
