# Go transport sidecar: can a helper process reproduce the app's fingerprint?

**Date:** 2026-12-12
**Scope:** local only. Loopback capture via the existing `docs/re/transport-probes` harness, local Go builds. No app launch, no proxy, no external API calls.
**Labels:** `[OBS]` measured on this machine, command given; `[INF]` inferred; `[UNK]` no evidence.

Prototype: `sidecar/` (Go stdlib only). Measurement: `cd sidecar && python3 measure.py --order-runs 20` (writes `sidecar/measurement.log`; evidence files land in `transport-probes/output/` under new names only).

## 0. Reference still reproduces

`[OBS]` Re-ran `capture.py --name ref-go-plain --cmd client_go_plain {port}` before touching anything: 1531 bytes, normalized `d051f60c82512f8f3089c3cfd4e707e35014eb9bb2217dc61b566c6eea57a388`, identical to the value in `transport.md`. The reference was stable, so the comparison below is against a live capture, not a stale file.

## 1. Measurement

TLS, from `capture.py` (normalizer in `transport-probes/compare.py`: zeroes random, session id, key-share payloads):

| capture | len | normalized ClientHello sha256 | vs sidecar |
|---|---|---|---|
| sidecar, Go 1.27.1 | 1531 | `d051f60c82512f8f3089c3cfd4e707e35014eb9bb2217dc61b566c6eea57a388` | — |
| Go reference (`client_go_plain`) | 1531 | `d051f60c82512f8f3089c3cfd4e707e35014eb9bb2217dc61b566c6eea57a388` | **identical** |
| httpx / OpenSSL 3.6.4 (ALPN h2) | 1532 | `504bafcebed0a52b703049373e5328053fea6851171efb67fc93449b41d32223` | differs |

`[OBS]` Sidecar vs Go reference: **1531 bytes each, 0 differing bytes after normalization**. Byte-for-byte equality, not just hash equality. The two captures differ only in the fields the normalizer deliberately blanks (32-byte client random, 32-byte session id, MLKEM and x25519 key-share payloads), which are random per connection in every client.

`[OBS]` One thing that changes the bytes: a URL with an IP literal. `https://127.0.0.1:...` sends no SNI, so Go omits the `server_name` extension and the ClientHello shrinks to 1513 bytes / `4bbb0680...`. The measured run uses `https://localhost:...` so SNI is present, like any real request to a hostname. The Python caller passes a real hostname, so this is a property of the caller's URL, not of the sidecar.

HTTP/2 header order, from `h2_probe.py`:

| field | Go reference | sidecar (1.27.1) | httpx |
|---|---|---|---|
| pseudo-header order | `:authority, :method, :path, :scheme` | `:authority, :method, :path, :scheme` | `:method, :authority, :scheme, :path` |
| regular header order (one run) | Go-dependent permutation of the caller's 4 headers, then `content-length`, `accept-encoding` | same, its own permutation | `accept-encoding` first, then the 4, then `content-length` |
| `accept-encoding` value | `gzip` | `gzip` | `gzip, deflate, zstd` |
| `accept-encoding` position | last | last | first |

`[OBS]` Pseudo-header order matches exactly and is deterministic in Go (`:authority,:method,:path,:scheme`, every run). httpx's is a different fixed order: detectable.

`[OBS]` Regular header order is **not deterministic in Go itself**. 20 sidecar runs produced 4 distinct orders, all cyclic rotations of the 4 caller-supplied headers (Go's map iteration order), with `content-length` and `accept-encoding` always appended last:

| count | order |
|---|---|
| 12 | `content-type > accept > user-agent > x-goog-api-client` |
| 4 | `user-agent > x-goog-api-client > content-type > accept` |
| 2 | `x-goog-api-client > content-type > accept > user-agent` |
| 2 | `accept > user-agent > x-goog-api-client > content-type` |

`[OBS]` The Go reference client shows the same behaviour (its capture in this run drew the `user-agent`-first rotation). So the app's own header order is a random rotation too; "reproduce the app's exact regular-header order" is not a reachable target for any client, and a captured order is one sample from that distribution. What the sidecar reproduces is the *policy*: caller's headers in a Go map order, `content-length` and `accept-encoding: gzip` last.

`[OBS]` `accept-encoding` value matches Go (`gzip`) and differs from httpx, whose installed version adds `zstd` on top of `deflate` (the `transport.md` note said `gzip, deflate`; current httpx is 0.28.1 and sends three). `agy_bridge.py` already forces `Accept-Encoding: gzip` for this reason; the sidecar needs no such correction because Go does it natively, and if the caller passes an explicit `accept-encoding` the sidecar sends the caller's value verbatim.

## 2. Version delta: can a 1.28-line toolchain be obtained here?

`[OBS]` Yes. The published download manifest (`https://go.dev/dl/?mode=json&include=all`) has **no 1.28 entry at all** (latest is go1.27.5), so there is no 1.28-RC tarball to fetch. `go install golang.org/dl/gotip@latest && gotip download` worked and built from source in 175s:

    go version go1.28-devel_8b66a5f5 Fri Dec 11 16:23:03 2026 -0800 darwin/arm64

`[OBS]` Building the same sidecar with it changes both fingerprints materially:

| build | TLS len | normalized hash | vs Go 1.27.1 ref |
|---|---|---|---|
| 1.27.1 | 1531 | `d051f60c...` | — |
| 1.28-devel (gotip) | 1590 | `d7ac762d1f7ff1261d2adb4bf9abc612f867507bdf7b4c1f4f8e06fd70500aba` | 77 differing bytes, +59 bytes |

`[OBS]` The 1.28 delta, field by field (parser output, `output/sidecar-gotip.json` vs `output/sidecar.json`):

- cipher list: identical (same 13 suites, same order)
- extension set and order: identical (12 extensions, same sequence)
- supported groups: reordered. 1.27 sends `X25519MLKEM768, 0x11eb, 0x11ed, x25519, secp256r1, secp384r1, secp521r1`; 1.28-devel sends `X25519MLKEM768, 0x11eb, 0x11ed, secp384r1, secp521r1, x25519, secp256r1`
- key share: second share changes from `x25519(32B)` to `secp384r1(97B)`, so the key_share extension grows 1258 -> 1323 bytes
- `signature_algorithms_cert` (0x32): 32 -> 26 bytes, i.e. three fewer algorithms
- net: +65 (key share) -6 (0x32) = +59 bytes, which matches the observed length change exactly

`[INF]` Risk of 1.27.1 vs 1.28-RC differing: **high, and already observed** between 1.27.1 and the 1.28 development branch. Group ordering and the second key share are exactly the fields JA3/JA4-style classifiers use. Whether 1.28-RC matches 1.28-devel for these fields is `[UNK]`: gotip tracks master, not the RC branch, and no RC tarball is published. Treat "built on 1.28" and "built on 1.27" as different fingerprints and pick the toolchain deliberately rather than assuming the delta is cosmetic.

`[OBS]` gotip's h2 side keeps the same pseudo-header order and the same non-deterministic regular order, and still sends `accept-encoding: gzip`.

## 3. Design note

**Lifecycle: long-lived, framed stdin/stdout.** One process, one `http.Client`, N requests. Reasons, in order: (a) TLS and h2 handshakes are the expensive part, and a spawn-per-request helper pays a full handshake, key share (MLKEM keygen is not free) and process exec per call; (b) h2 connection reuse only exists if the process survives the request, and the app's real behaviour on a stream is one connection with sequential requests; (c) one stdout stream carries all responses, so back-pressure is a pipe, not a socket to manage. Spawn-per-request still works unchanged because the process exits on stdin EOF, so the fallback path is `Popen(...).communicate(frame)` rather than a second code path. The sidecar is deliberately stateless across requests: it holds no header defaults, no ids, no retry state.

**Wire protocol.** `uint32` length prefix, JSON for control frames, raw bytes for body frames, zero-length frame as end-of-stream. JSON only where structure is needed (request spec, response head), raw bytes for payload, so SSE chunks cost 4 bytes of framing and no base64. Body frames are written as soon as `resp.Body.Read` returns, which `stream_check.py` asserts (first chunk arrives at 0.01s while the server holds the next for 0.4s).

**Failure modes.**

| failure | behaviour | caller sees |
|---|---|---|
| binary missing / not executable | Python seam raises at spawn | `FileNotFoundError`; seam falls back to the httpx path if configured to |
| crash before headers | EOF on stdout before a meta frame | zero-byte read; seam raises a transport error, must not treat as an empty 200 |
| crash mid-stream | EOF after some body frames | truncated body, no end frame; seam raises, caller must not commit partial output |
| per-request timeout | context deadline, `client.Do` or body read returns error | `error` meta frame (before headers) or `stream: ...` error frame + end frame |
| stdout pipe closed (Python died) | write error, process exits | nothing; no orphan accumulation |
| upstream 4xx/5xx | passed through as a normal `head` frame with that status | caller decides, as today |

No retries in the sidecar. The existing retry/fallback logic in `agy_bridge.py` stays where it is.

**Packaging.** Single static binary per platform: `CGO_ENABLED=0 go build` produces a 9.4MB darwin/arm64 binary (measured) with no runtime dependencies. Built locally by `sidecar/build.sh` into `sidecar/agy-sidecar`, which is gitignored: no binary is committed, and the Python package has no Go requirement. Do not ship a "build Go at install time" step, because the toolchain version determines the fingerprint. Resolution order for the Python seam: `AGY_BRIDGE_SIDECAR` env var, then `sidecar/agy-sidecar` next to the repo, then `agy-sidecar` on `PATH` (implemented as `_sidecar_path()` in `agy_bridge.py`).

**Python seam.** `agy_bridge.py` already has exactly one dispatch point. `_cloud_stream(...)` picks `_h2_stream(path, body_bytes, headers, timeout)` when the mode is h2, and that function returns an object with `status`, `headers`, `read1`, `read`, `close`, `__enter__`/`__exit__`. The sidecar slots in as one new function of the same shape:

    def _sidecar_stream(path, body_bytes, headers, timeout) -> _SidecarResponse  # read1/read/close

called from the existing h2 branch of `_cloud_stream`, with `_h2_stream` kept as the fallback. Nothing else moves: `_maybe_gzip`, `_cloud_post`, the SSE parser in `parse_sse_stream`, the token code and the retry logic all keep operating on the same file-like contract. Header dicts already exist at that point; converting `dict` to an ordered `[[k, v], ...]` list is the caller's job, which keeps the bridge the source of truth for every header and id, as required.

## 4. Recommendation

**Adopt behind a flag.** The sidecar reproduces the Go ClientHello exactly (1531 bytes, 0 differing bytes) and Go's h2 pseudo-header order with `accept-encoding: gzip`, which is the whole point, but it only matches an app whose Go minor version matches the toolchain it was built with, and 1.28 already differs measurably from 1.27.1; the tradeoff is that a shipped native binary per platform plus a toolchain-version pin buys fingerprint parity that no Python transport can reach, at the cost of a second runtime to build, ship and version.

## 5. What this does not prove

- Whether Google's edge treats the difference as meaningful. This measures bytes, not acceptance.
- h2 SETTINGS, WINDOW_UPDATE, priority and connection-level fingerprint. Only headers were captured.
- The app's actual ClientHello (still `[INF]` from its build tag).
- Behaviour under a real 1.28-RC toolchain; gotip is master, not the RC branch.
