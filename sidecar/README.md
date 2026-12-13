# agy-direct transport sidecar

A small Go process that performs HTTP/2 requests on behalf of the Python bridge
so the wire fingerprint is Go's, not OpenSSL's. Standard library only, no
module dependencies.

## Build

    bash sidecar/build.sh          # CGO_ENABLED=0, prints the Go version, writes sidecar/agy-sidecar
    ./sidecar/agy-sidecar -version # prints the toolchain the binary was built with

The binary name is `agy-sidecar`; it is gitignored and never committed. The
Python bridge finds it via `AGY_BRIDGE_SIDECAR`, then `sidecar/agy-sidecar` next
to the repo, then `agy-sidecar` on `PATH`.

The app family is built with **Go 1.28**, and the ClientHello is
toolchain-dependent. A 1.28 toolchain (gotip) is closer to the app than the
1.27.1 on `PATH`, and the two already differ measurably:

| build | TLS len | normalized ClientHello sha256 |
|---|---|---|
| Go 1.27.1 (`/opt/homebrew/bin/go`) | 1531 | `d051f60c82512f8f3089c3cfd4e707e35014eb9bb2217dc61b566c6eea57a388` |
| Go 1.28-devel (gotip) | 1590 | `d7ac762d1f7ff1261d2adb4bf9abc612f867507bdf7b4c1f4f8e06fd70500aba` |

The sidecar offers only `http/1.1` in ALPN (the app's CloudCode path never
negotiates h2) and its ClientHello now matches the app's cipher and group lists
exactly; the two remaining extension differences are measured in
`docs/re/tls-parity.md`.

Both reproduce Go's h2 pseudo-header order. No 1.28 release tarball exists
(`go.dev/dl` stops at 1.27.x); gotip tracks master, not the 1.28-RC branch the
app was built from. Details: `docs/re/sidecar.md`.

## Protocol

Long-lived process. Frames on stdin/stdout: `uint32` big-endian length, then
that many bytes.

Request frame (JSON):

    {"id":1,"url":"https://host/path?q=1","method":"POST",
     "headers":[["content-type","application/json"],["accept","..."], ...],
     "body_b64":"...", "timeout_ms":180000}

Headers are an ordered list, but `net/http` emits its own canonical ordering on
the wire: pseudo-headers are fixed (`:authority,:method,:path,:scheme`) and
regular headers follow Go's own (non-deterministic) order. The sidecar does not
invent headers or ids; the caller supplies every header and its values.

Response frames:

1. one JSON meta frame: `{"id":1,"type":"head","status":200,"proto":"HTTP/2.0","headers":[["k","v"],...]}`
2. zero or more raw body frames, each written as soon as bytes are read (no
   buffering, so SSE passes through)
3. a zero-length frame meaning end of stream

On failure before headers, the meta frame is replaced by
`{"id":1,"type":"error","message":"..."}`. A mid-stream read error emits an
`error` frame then the zero-length end frame.

The process exits on stdin EOF, on a protocol error, or on a broken stdout. One
request timeout per request (`timeout_ms`, default `-timeout` flag = 300s). No
retries, ever: retry policy stays in Python.

`-insecure` skips TLS verification. Loopback capture probes only.

## Measuring

    python3 measure.py --order-runs 20   # TLS hash + h2 order table, writes measurement.log

Uses `../docs/re/transport-probes` as-is: `capture.py` for the ClientHello,
`h2_probe.py` for header order. Writes only new files into that dir's `output/`.

    python3 stream_check.py              # asserts SSE chunks arrive unbuffered
