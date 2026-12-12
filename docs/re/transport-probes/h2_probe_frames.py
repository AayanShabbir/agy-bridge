#!/usr/bin/env python3
"""h2_probe.py plus raw frame capture.

Same loopback TLS+h2 server as h2_probe.py, but it also saves every byte the
client sent and a frame index, so the HEADERS frame on the wire can be shown
hexdumped next to the decoded header order.

Usage:
  h2_probe_frames.py --name patched --cmd "python3 go_order_http2.py {port}"
Writes: output/<name>.h2.bin, output/<name>.h2.txt, output/<name>.h2.json
"""
import argparse
import hashlib
import json
import os
import socket
import ssl
import subprocess

import h2.config
import h2.connection
import h2.events

HERE = os.path.dirname(os.path.abspath(__file__))
FRAME_TYPES = {0: "DATA", 1: "HEADERS", 2: "PRIORITY", 3: "RST_STREAM",
               4: "SETTINGS", 5: "PUSH_PROMISE", 6: "PING", 7: "GOAWAY",
               8: "WINDOW_UPDATE", 9: "CONTINUATION"}


def hexdump(data, width=16):
    out = []
    for off in range(0, len(data), width):
        chunk = data[off:off + width]
        hx = " ".join(f"{c:02x}" for c in chunk)
        asc = "".join(chr(c) if 32 <= c < 127 else "." for c in chunk)
        out.append(f"{off:08x}  {hx:<{width * 3}}  |{asc}|")
    return "\n".join(out)


def frame_index(data):
    preface = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"
    frames, i = [], (len(preface) if data.startswith(preface) else 0)
    while i + 9 <= len(data):
        length = (data[i] << 16) | (data[i + 1] << 8) | data[i + 2]
        ftype, flags = data[i + 3], data[i + 4]
        stream = int.from_bytes(data[i + 5:i + 9], "big") & 0x7FFFFFFF
        payload = data[i + 9:i + 9 + length]
        frames.append({"offset": i, "type": FRAME_TYPES.get(ftype, str(ftype)),
                       "flags": flags, "stream": stream, "length": length,
                       "payload_hex": payload.hex()})
        i += 9 + length
    return frames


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

    received = b""
    headers, body, done = [], b"", False
    conn.settimeout(10)
    while not done:
        try:
            data = conn.recv(65535)
        except socket.timeout:
            break
        if not data:
            break
        received += data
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

    base = os.path.join(args.outdir, f"h2-{args.name}")
    open(base + ".bin", "wb").write(received)
    frames = frame_index(received)
    with open(base + ".txt", "w") as f:
        f.write(f"# h2-{args.name}  bytes={len(received)}  "
                f"sha256={hashlib.sha256(received).hexdigest()}\n"
                f"# cmd: {cmd}\n# frames: "
                + ", ".join(f"{fr['type']}/{fr['length']}B/s{fr['stream']}" for fr in frames)
                + "\n" + hexdump(received) + "\n")
    rec = {"name": args.name, "alpn": alpn, "body_len": len(body),
           "headers": headers, "header_names": [h[0] for h in headers],
           "frames": frames,
           "client_log": (proc.stdout.read() if proc.stdout else "")[:300]}
    json.dump(rec, open(base + ".json", "w"), indent=2)
    print(json.dumps({"name": args.name, "alpn": alpn,
                      "order": rec["header_names"],
                      "frames": [f["type"] + "/" + str(f["length"]) for f in frames]}))


if __name__ == "__main__":
    main()
