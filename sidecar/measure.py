#!/usr/bin/env python3
"""Measure the sidecar's TLS + HTTP/2 fingerprint against the Go reference and httpx.

Rerunnable: builds nothing except the sidecar binary it expects at ./sidecar.
  cd sidecar && go build .
  python3 measure.py

--feed PORT is the internal mode used as capture.py/h2_probe.py --cmd: it
speaks the sidecar's framed protocol once and exits.
"""
import argparse, hashlib, json, os, struct, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))
PROBES = os.path.normpath(os.path.join(HERE, "..", "docs", "re", "transport-probes"))
OUT = os.path.join(PROBES, "output")
BIN = os.environ.get("AGY_SIDECAR_BIN", os.path.join(HERE, "sidecar"))
NAME = os.environ.get("AGY_SIDECAR_NAME", "sidecar")
sys.path.insert(0, PROBES)
from compare import normalize  # noqa: E402

HEADERS = [
    ("content-type", "application/json"),
    ("accept", "application/json, text/event-stream"),
    ("user-agent", "antigravity/hub/2.40.0 (aidev_client; os_type=darwin; arch=arm64)"),
    ("x-goog-api-client", "gl-go/1.27.1"),
]

def spec(port):
    return {
        "id": 1,
        # hostname, not 127.0.0.1: an IP URL sends no SNI, which would drop the
        # server_name extension and change the ClientHello shape.
        "url": f"https://localhost:{port}/v1internal:streamGenerateContent?alt=sse",
        "method": "POST",
        "headers": [list(h) for h in HEADERS],
        "body_b64": "eyJwcm9iZSI6dHJ1ZX0=",
        "timeout_ms": 8000,
    }

def feed(port):
    p = subprocess.Popen([BIN, "--insecure"], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    frame = json.dumps(spec(port)).encode()
    p.stdin.write(struct.pack(">I", len(frame)) + frame)
    p.stdin.flush()
    try:
        while True:
            hdr = p.stdout.read(4)
            if len(hdr) < 4:
                break
            n = struct.unpack(">I", hdr)[0]
            body = p.stdout.read(n) if n else b""
            if n == 0:
                break
    finally:
        p.stdin.close()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()

def probe(script, name, cmd):
    subprocess.run([sys.executable, os.path.join(PROBES, script), "--name", name,
                    "--cmd", cmd, "--outdir", OUT], check=True, stdout=subprocess.DEVNULL)


def run_probes():
    feed = f"{sys.executable} {os.path.abspath(__file__)} --feed {{port}}"
    probe("capture.py", NAME, feed)
    probe("capture.py", "goref", os.path.join(PROBES, "client_go_plain") + " {port}")
    probe("h2_probe.py", NAME, feed)
    probe("h2_probe.py", "goref", os.path.join(PROBES, "client_h2_go") + " {port}")
    probe("h2_probe.py", "httpx-ref",
          f"{sys.executable} {os.path.join(PROBES, 'client_h2_httpx.py')} {{port}}")

def norm(path):
    return hashlib.sha256(normalize(open(path, "rb").read())).hexdigest()

def h2(name):
    p = os.path.join(OUT, f"h2-{name}.json")
    return json.load(open(p)) if os.path.exists(p) else None

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--feed", type=int)
    ap.add_argument("--order-runs", type=int, default=0,
                    help="repeat the h2 probe N times and print the header-order distribution")
    a = ap.parse_args()
    if a.feed:
        feed(a.feed)
        return
    if not os.path.exists(BIN):
        sys.exit("build the sidecar first: cd sidecar && go build .")
    run_probes()

    rows = {NAME: norm(os.path.join(OUT, NAME + ".bin")),
            "go-ref": norm(os.path.join(OUT, "goref.bin")),
            "httpx/OpenSSL": norm(os.path.join(OUT, "python-ssl-h2.bin"))}
    print("| capture | normalized ClientHello sha256 |")
    print("|---|---|")
    for k, v in rows.items():
        print(f"| {k} | `{v}` |")
    print()
    ref = rows["go-ref"]
    print(f"{NAME} == go-ref:", rows[NAME] == ref)
    if rows[NAME] != ref:
        a_b = normalize(open(os.path.join(OUT, NAME + ".bin"), "rb").read())
        b_b = normalize(open(os.path.join(OUT, "goref.bin"), "rb").read())
        d = [i for i in range(min(len(a_b), len(b_b))) if a_b[i] != b_b[i]]
        print(f"differing bytes: {len(d)} of {len(a_b)}/{len(b_b)} at {d[:12]}")
    print()

    g, s, x = h2("goref"), h2(NAME), h2("httpx-ref")
    def order(r): return " > ".join(r["header_names"]) if r else "missing"
    def ae(r):
        for k, v in (r or {}).get("headers", []):
            if k == "accept-encoding":
                return v
        return "absent"
    def pseudo(r):
        return ", ".join([h for h in (r or {}).get("header_names", []) if h.startswith(":")])
    print(f"| field | Go ref | {NAME} | httpx |")
    print("|---|---|---|---|")
    print(f"| pseudo-header order | {pseudo(g)} | {pseudo(s)} | {pseudo(x)} |")
    print(f"| full header order | {order(g)} | {order(s)} | {order(x)} |")
    print(f"| accept-encoding | {ae(g)} | {ae(s)} | {ae(x)} |")
    print(f"| header order == Go (this run) | - | {order(g)==order(s)} | {order(g)==order(x)} |")
    if a.order_runs:
        import collections
        seen = collections.Counter()
        for i in range(a.order_runs):
            subprocess.run([sys.executable, os.path.join(PROBES, "h2_probe.py"),
                            "--name", f"{NAME}-r{i}", "--outdir", OUT, "--cmd",
                            f"{sys.executable} {os.path.abspath(__file__)} --feed {{port}}"],
                           check=True, stdout=subprocess.DEVNULL)
            seen[tuple(h2(f"{NAME}-r{i}")["header_names"][4:])] += 1
        print(f"\nregular-header order over {a.order_runs} runs: {len(seen)} distinct")
        for k, v in seen.most_common():
            print(f"- {v}x: {' > '.join(k)}")

if __name__ == "__main__":
    main()
