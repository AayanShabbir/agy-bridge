#!/usr/bin/env python3
"""Minimal loopback HTTP/2 server that records request header order.

Binds 127.0.0.1, serves TLS with ALPN h2, spawns a client, records the
received HEADERS frame as an ordered [name, value] list, writes JSON, replies 200.

Usage: h2_probe.py --name go --cmd "/path/client_h2_go {port}" --outdir output
"""
import argparse, json, os, socket, ssl, subprocess, sys

import h2.config
import h2.connection
import h2.events

HERE = os.path.dirname(os.path.abspath(__file__))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", required=True)
    ap.add_argument("--cmd", required=True)
    ap.add_argument("--outdir", default=os.path.join(HERE, "output"))
    ap.add_argument("--cert", default=os.path.join(HERE, "cert.pem"))
    ap.add_argument("--key", default=os.path.join(HERE, "key.pem"))
    args = ap.parse_args()
    os.makedirs(args.outdir, exist_ok=True)

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(args.cert, args.key)
    ctx.set_alpn_protocols(["h2"])

    ls = socket.socket()
    ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ls.bind(("127.0.0.1", 0))
    ls.listen(1)
    ls.settimeout(15)
    port = ls.getsockname()[1]
    cmd = args.cmd.format(port=port)
    proc = subprocess.Popen(cmd, shell=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)

    raw, _ = ls.accept()
    conn = ctx.wrap_socket(raw, server_side=True)
    alpn = conn.selected_alpn_protocol()
    h2c = h2.connection.H2Connection(config=h2.config.H2Configuration(client_side=False))
    h2c.initiate_connection()
    conn.sendall(h2c.data_to_send())

    headers = []
    body = b""
    done = False
    conn.settimeout(10)
    while not done:
        try:
            data = conn.recv(65535)
        except socket.timeout:
            break
        if not data:
            break
        for ev in h2c.receive_data(data):
            if isinstance(ev, h2.events.RequestReceived):
                headers = [[k.decode() if isinstance(k, bytes) else k,
                            v.decode("latin1") if isinstance(v, bytes) else v]
                           for k, v in ev.headers]
                h2c.send_headers(ev.stream_id, [(":status", "200"),
                                                ("content-type", "text/plain")])
            elif isinstance(ev, h2.events.DataReceived):
                body += ev.data
                h2c.acknowledge_received_data(ev.flow_controlled_length, ev.stream_id)
            elif isinstance(ev, h2.events.StreamEnded):
                h2c.send_data(ev.stream_id, b"ok", end_stream=True)
                done = True
        conn.sendall(h2c.data_to_send())
    try:
        conn.close()
    except Exception:
        pass
    ls.close()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()

    rec = {"name": args.name, "alpn": alpn, "body_len": len(body),
           "headers": headers, "header_names": [h[0] for h in headers],
           "client_log": (proc.stdout.read() if proc.stdout else "")[:300]}
    out = os.path.join(args.outdir, f"h2-{args.name}.json")
    json.dump(rec, open(out, "w"), indent=2)
    print(json.dumps({"name": args.name, "alpn": alpn,
                      "order": rec["header_names"]}, indent=1))


if __name__ == "__main__":
    main()
