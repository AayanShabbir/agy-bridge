#!/usr/bin/env python3
"""Measure what the lane adds over calling CloudCode directly.

Sends the same small prompt twice per round: once to the local lane (OpenAI
surface) and once straight upstream with the same body the lane would build.
Prints time-to-first-byte and total, p50 over N rounds, and the delta.

usage: bench_lane.py [--n 5] [--model gemini-4-neon-medium]
"""
import argparse
import http.client
import json
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import agy_bridge as bridge  # noqa: E402
import identity  # noqa: E402

HOST = "daily-cloudcode-pa.googleapis.com"
PROMPT = "Reply with the single word: ok"


def _ttfb(conn, path, body, headers):
    t0 = time.perf_counter()
    conn.request("POST", path, body=body, headers=headers)
    resp = conn.getresponse()
    first = resp.read(1)
    ttfb = time.perf_counter() - t0
    while resp.read(4096):
        pass
    return ttfb, time.perf_counter() - t0, resp.status, bool(first)


def local_only(n, model):
    """Cost of what the bridge itself does per turn, with no network involved."""
    times = []
    for i in range(n):
        t0 = time.perf_counter()
        req = bridge.build_request(model, [{"role": "user", "content": PROMPT}],
                                   None, None, False, None, params={},
                                   project="aicode-consumers", conversation_id=f"bench-{i}")
        json.dumps(req, separators=(",", ":")).encode()
        times.append(time.perf_counter() - t0)
    times.sort()
    print(f"build_request p50 {statistics.median(times) * 1000:.2f} ms | "
          f"p90 {times[int(len(times) * 0.9)] * 1000:.2f} ms | "
          f"max {times[-1] * 1000:.2f} ms over {n} turns")


def run(n, model):
    key = open(os.path.join(bridge.CONFIG_DIR, "api_key")).read().strip()
    token = bridge.get_access_token()
    project = bridge.get_project()
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": PROMPT}],
        "stream": True, "max_tokens": 16,
    }).encode()
    req = bridge.build_request(model, [{"role": "user", "content": PROMPT}],
                               None, None, True, None, params={}, project=project)
    upstream_body = json.dumps(req, separators=(",", ":")).encode()
    lane, direct = [], []
    # Keep both connections open across rounds: we want steady-state overhead,
    # not a TLS handshake on every measurement.
    lane_conn = http.client.HTTPConnection("127.0.0.1", bridge.PORT, timeout=120)
    up_conn = http.client.HTTPSConnection(HOST, timeout=120)
    for i in range(n):
        lane.append(_ttfb(lane_conn, "/v1/chat/completions", body,
                          {"Content-Type": "application/json",
                           "Authorization": "Bearer " + key})[:2])
        direct.append(_ttfb(up_conn, "/v1internal:streamGenerateContent?alt=sse",
                            upstream_body, identity.headers(token, project, None))[:2])
        print(f"  round {i + 1}: lane {lane[-1][0] * 1000:.0f} ms | "
              f"direct {direct[-1][0] * 1000:.0f} ms")
    # Total is the fair metric: the lane's first byte is content-gated (it parses
    # SSE frames), while a raw upstream read sees the metadata frame immediately.
    for name, rows in (("lane", lane), ("direct", direct)):
        tot = sorted(r[1] for r in rows)
        ttf = sorted(r[0] for r in rows)
        print(f"{name:7} total p50 {statistics.median(tot) * 1000:7.0f} ms "
              f"(min {tot[0] * 1000:.0f} max {tot[-1] * 1000:.0f}) | "
              f"first byte p50 {statistics.median(ttf) * 1000:.0f} ms")
    delta = statistics.median([r[1] for r in lane]) - statistics.median([r[1] for r in direct])
    print(f"overhead p50 (total): {delta * 1000:+.0f} ms")
    lane_conn.close()
    up_conn.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=5)
    ap.add_argument("--model", default="gemini-4-neon-medium")
    ap.add_argument("--local-only", action="store_true",
                    help="time request construction only, no network")
    a = ap.parse_args()
    if a.local_only:
        local_only(200, a.model)
    else:
        run(a.n, a.model)
