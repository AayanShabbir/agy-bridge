#!/usr/bin/env python3
"""Prove the sidecar forwards body bytes unbuffered: a loopback h2 server emits
three chunks 400 ms apart and we assert the first arrives before the last is sent."""
import json, os, socket, ssl, struct, subprocess, sys, threading, time

import h2.config, h2.connection, h2.events

HERE = os.path.dirname(os.path.abspath(__file__))
PROBES = os.path.normpath(os.path.join(HERE, "..", "docs", "re", "transport-probes"))


def serve(port_holder):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(os.path.join(PROBES, "cert.pem"), os.path.join(PROBES, "key.pem"))
    ctx.set_alpn_protocols(["h2"])
    ls = socket.socket(); ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ls.bind(("127.0.0.1", 0)); ls.listen(1)
    port_holder.append(ls.getsockname()[1])
    raw, _ = ls.accept()
    c = ctx.wrap_socket(raw, server_side=True)
    h2c = h2.connection.H2Connection(config=h2.config.H2Configuration(client_side=False))
    h2c.initiate_connection(); c.sendall(h2c.data_to_send())
    sid = None
    while sid is None:
        for ev in h2c.receive_data(c.recv(65535)):
            if isinstance(ev, h2.events.RequestReceived):
                sid = ev.stream_id
                h2c.send_headers(sid, [(":status", "200"), ("content-type", "text/event-stream")])
                c.sendall(h2c.data_to_send())
    for chunk in (b"data: one\n\n", b"data: two\n\n", b"data: three\n\n"):
        h2c.send_data(sid, chunk)
        c.sendall(h2c.data_to_send())
        time.sleep(0.4)


def main():
    holder = []
    t = threading.Thread(target=serve, args=(holder,), daemon=True); t.start()
    while not holder:
        time.sleep(0.01)
    p = subprocess.Popen([os.path.join(HERE, "sidecar"), "--insecure"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    spec = json.dumps({"id": 1, "url": f"https://localhost:{holder[0]}/sse",
                       "method": "GET", "headers": [], "timeout_ms": 8000}).encode()
    p.stdin.write(struct.pack(">I", len(spec)) + spec); p.stdin.flush()
    times, body = [], b""
    t0 = time.monotonic()
    while True:
        hdr = p.stdout.read(4)
        if len(hdr) < 4:
            break
        n = struct.unpack(">I", hdr)[0]
        if n == 0:
            break
        frame = p.stdout.read(n)
        if not frame.startswith(b"{"):
            times.append((round(time.monotonic() - t0, 2), frame)); body += frame
    p.stdin.close(); p.wait(timeout=5)
    print("data frames:", [t for t, _ in times], "body:", body)
    assert len(times) == 3, f"expected 3 data frames, got {len(times)}"
    assert times[0][0] < 0.35, f"first chunk arrived at {times[0][0]}s: response was buffered"
    print("PASS: first chunk at %.2fs, last at %.2fs (server spacing 0.4s)" % (times[0][0], times[-1][0]))


if __name__ == "__main__":
    main()
