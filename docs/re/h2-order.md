# Can httpx/httpcore emit Go's exact HTTP/2 header order?

**Date:** 2026-12-12
**Scope:** loopback only (`127.0.0.1`), local Go 1.27.1 build, local cert from this directory. No app launch, no external network.
**Versions measured:** CPython 3.9.6, httpx 0.28.1, httpcore 1.0.9, h2 4.3.0, hpack 4.x, Go 1.27.1 darwin/arm64.
**Labels:** `[OBS]` measured by the probes here; `[INF]` inferred; `[UNK]` no evidence.

---

## Answer

`[OBS]` **Yes. Order is fully controllable from Python, and a ~40-line monkeypatch reproduces Go's pseudo-header order exactly.**

After the patch, the HEADERS frame on the wire decodes to the same ordered list Go produces, same length (169 bytes), and the only byte differences are HPACK coding choices and the port digits:

| | pseudo order | regular order | HEADERS frame |
|---|---|---|---|
| Go | `:authority,:method,:path,:scheme` | `content-type,accept,user-agent,x-goog-api-client,content-length,accept-encoding` | 169 B |
| httpx (stock) | `:method,:authority,:scheme,:path` | `accept-encoding,content-type,accept,user-agent,x-goog-api-client,content-length` | 181 B |
| httpx (patched) | `:authority,:method,:path,:scheme` | `content-type,accept,user-agent,x-goog-api-client,content-length,accept-encoding` | 169 B |

But: **Go's own regular-header order is not stable across runs**, so matching it exactly is not a well-defined target, and no server can be depending on it. Details in §5.

---

## 1. Where the order is set

`[OBS]` The pseudo-header list is a hardcoded literal in httpcore, not anything the caller passes:

`httpcore/_sync/http2.py:222-249`, function `HTTP2Connection._send_request_headers`, list literal at **lines 234-238**:

```python
    def _send_request_headers(self, request: Request, stream_id: int) -> None:
        ...
        authority = [v for k, v in request.headers if k.lower() == b"host"][0]

        headers = [
            (b":method", request.method),
            (b":authority", authority),
            (b":scheme", request.url.scheme),
            (b":path", request.url.target),
        ] + [
            (k.lower(), v)
            for k, v in request.headers
            if k.lower()
            not in (
                b"host",
                b"transfer-encoding",
            )
        ]

        self._h2_state.send_headers(stream_id, headers, end_stream=end_stream)
```

`httpcore/_async/http2.py:222-249` is byte-identical in this block. This is the only place either order is decided; `httpx` never sees the pseudo-headers, it only supplies the HTTP/1.1-shaped header list.

`[OBS]` The h2 library does **not** rewrite the order. `h2/utilities.py:630-645` (`normalize_outbound_headers`) is a chain of generators that lowercase names, strip whitespace, drop connection headers, and mark sensitive fields never-indexed. There is no sort and no pseudo-header regrouping. Confirmed empirically: the wire order equals the httpcore list exactly, and the h2 server accepted `:method` first (stock httpx), `:authority` first (Go), and `:authority` first (patched), so nothing normalizes it in either direction.

So: **order is hardcoded in httpcore but replaceable by the caller** at that one method. Regular-header order is inherited from `request.headers` (httpx insertion order), with `accept-encoding` injected first because httpx puts it in its client defaults.

---

## 2. The patch

`docs/re/transport-probes/go_order_http2.py` — new, self-contained, no fork.

- `go_header_block(request, accept_encoding=b"gzip")` is a pure function returning `:authority, :method, :path, :scheme` followed by the caller's headers in order with `accept-encoding` removed and re-appended last, value defaulting to `gzip` (Go's http2 transport sends `gzip` only).
- `install()` swaps `HTTP2Connection._send_request_headers` for a version that calls it; returns an undo callable.
- **FRAGILE:** it patches a private httpcore method. Verified against **httpcore 1.0.9 / httpx 0.28.1 / h2 4.3.0**. Guard: `install()` reads `inspect.getsource` of the original and raises `RuntimeError` unless both `b":method", request.method` and `b":authority", authority` are still present. Tested — feeding it a stub function raises instead of silently reverting.
- Only the sync connection is patched (what `httpx.Client` + `HTTPTransport` uses). `httpx.AsyncClient` goes through `httpcore/_async/http2.py`; the same one-method swap applies there, not wired in.
- `python3 go_order_http2.py --selftest` asserts the offline order without a socket. Passes.

```
$ python3 go_order_http2.py --selftest
selftest ok
```

---

## 3. Captured frames, before / after / Go

Probe: `h2_probe_frames.py` (new; `h2_probe.py` plus raw byte and frame capture). Artifacts:
`output/h2-httpx-before.{bin,txt,json}`, `output/h2-httpx-after.{bin,txt,json}`, `output/h2-go-before.{bin,txt,json}`.

Frame sequences received from each client `[OBS]`:

| client | frames |
|---|---|
| httpx stock | `SETTINGS/36, WINDOW_UPDATE/4, HEADERS/181, WINDOW_UPDATE/4, DATA/14, DATA/0` |
| httpx patched | `SETTINGS/36, WINDOW_UPDATE/4, HEADERS/169, WINDOW_UPDATE/4, DATA/14, DATA/0` |
| Go | `SETTINGS/24, WINDOW_UPDATE/4, HEADERS/169, DATA/14` |

Decoded HEADERS, stock httpx (`output/h2-httpx-before.json`):

```
:method POST | :authority 127.0.0.1:52576 | :scheme https | :path /v1internal:streamGenerateContent?alt=sse
accept-encoding gzip, deflate, zstd | content-type application/json | accept application/json, text/event-stream
user-agent antigravity/hub/2.40.0 (…; arch=arm64) | x-goog-api-client gl-go/1.27.1 | content-length 14
```

HEADERS payload, stock httpx, 181 B:

```
83418b089d5c0b8170dc6c4dbae787449d63b84d524b6543a2e21361474e22d45b0692de3d492d49ff074260420b508f9bd9abfa5242cb40d25fa53da1327f5f8b1d75d0620d263d4c7441ea53991d75d0620d263d4c7441eafa5125f2960bdcb5256426c28e9f7ab01d4934d60fb993e989ed8d812ed017029fd0cd217bc44a0c5a93f6a1d1127d5658241d9e0d57da83b093c03b2971afef408cf2b4c73ccb0eb32c4a0c5a93899a85a63b015c4eae1f5c820b5f
```

HEADERS payload, patched httpx, 169 B (`output/h2-httpx-after.json`) and Go, 169 B (`output/h2-go-before.json`) side by side:

```
patched  418b089d5c0b8170dc6c4dbaf783449d63b84d524b6543a2e21361474e22d45b0692de3d492d49ff074260420b875f8b1d75d0620d263d4c7441ea53991d75d0620d263d4c7441eafa5125f2960bdcb5256426c28e9f7ab01d4934d60fb993e989ed8d812ed017029fd0cd217bc44a0c5a93f6a1d1127d5658241d9e0d57da83b093c03b2971afef408cf2b4c73ccb0eb32c4a0c5a93899a85a63b015c4eae1f5c820b5f50839bd9ab
go       418b089d5c0b8170dc6c4dbc1f83459d63b84d524b6543a2e21361474e22d45b0692de3d492d49ff074260420b875f8b1d75d0620d263d4c7441ea53991d75d0620d263d4c7441eafa5125f2960bdcb5256426c28e9f7ab01d4934d60fb993e989ed8d812ed017029fd0cd217bc44a0c5a93f6a1d1127d5658241d9e0d57da83b093c03b2971afef408cf2b4c73ccb0eb32c4a0c5a93899a85a63b015c4eae1f5c02313450839bd9ab
```

`[OBS]` Byte diff: **6 offsets**, all measured with `hpack.Decoder(...).decode(raw=True)` on both frames returning the *same ordered list of names and values* (ports aside):

| offset | patched | Go | cause |
|---|---|---|---|
| 11, 12, 14 | `ba f7 44` | `bc 1f 45` | `:authority` port digits differ per run |
| 161-163 | `82 0b 5f` | `02 31 34` | httpx Huffman-codes `"14"`; Go sends it raw |

So the order is identical and the decoded header block is identical. HPACK encoding choices (Huffman on/off) remain different and are not observable to any HTTP/2 application — it decodes to the same list.

Remaining differences that the patch does **not** address: SETTINGS payload size (36 vs 24 B), httpx's `WINDOW_UPDATE` on stream 0 plus a stream-level `WINDOW_UPDATE`, and the extra empty `DATA` frame with END_STREAM (httpx sends `DATA/14` then `DATA/0`; Go sets END_STREAM on the last DATA). Those are httpcore/h2 connection-management behaviours, separate from header order.

---

## 4. Reproduce

```
cd docs/re/transport-probes
python3 go_order_http2.py --selftest
python3 h2_probe_frames.py --name httpx-before --cmd "python3 ./client_h2_httpx.py {port}"
python3 h2_probe_frames.py --name httpx-after  --cmd "python3 ./go_order_http2.py {port}"
python3 h2_probe_frames.py --name go-before    --cmd "./client_h2_go {port}"
```

---

## 5. Does order even matter for the target server?

`[OBS]` **Go's regular-header order is nondeterministic run to run.** Five consecutive runs of the unmodified Go probe (`output/h2-go-order-runs.json`):

```
run  pseudo (stable across all 5)
1-5  :authority, :method, :path, :scheme
regular:
  run 0  accept, user-agent, x-goog-api-client, content-type, content-length, accept-encoding
  run 1  content-type, accept, user-agent, x-goog-api-client, content-length, accept-encoding
  run 2  content-type, accept, user-agent, x-goog-api-client, content-length, accept-encoding
  run 3  x-goog-api-client, content-type, accept, user-agent, content-length, accept-encoding
  run 4  content-type, accept, user-agent, x-goog-api-client, content-length, accept-encoding
```

Three distinct permutations in five runs; `accept-encoding` was last and `content-length` penultimate in all five. `[INF]` This is consistent with Go's h2 transport iterating the `req.Header` map (unordered) and appending `content-length`/`accept-encoding` afterwards. Consequence: **a server cannot treat Go's regular-header order as a fingerprint — the genuine client does not produce one.** Only the "accept-encoding last" position and the pseudo-header order are stable properties.

`[OBS]` Pseudo order is stable in Go (`:authority, :method, :path, :scheme`, 5/5 runs). But the h2 stack here accepted three different pseudo orders without complaint, and the repo contains no evidence that the upstream validates or normalizes it.

`[OBS]` **No evidence of server-side validation of order exists in this repo.** Grep of `docs/` finds only our own claims that the order "differs" (`docs/WIRE-DIFF-REPORT.md:92,133,157`, `docs/ANTIGRAVITY_CLIENT_VS_BRIDGE.md:449`). Nothing records the upstream rejecting, reordering, or measuring header order, and the app-level 403 in `docs/re/transport.md`/`WIRE-DIFF-REPORT.md` is a TOS/account block, not a transport rejection. **Impact of order on the target is unproven.**

---

## 6. Recommendation

1. **Do not ship this patch to close a fingerprint gap.** Order is provably controllable, but the target's dependence on it is unproven and the real client's regular order is nondeterministic, so there is nothing stable to match beyond pseudo order and `accept-encoding` placement.
2. If it is wanted anyway, the cheapest correct shape is **not** a monkeypatch in production: send it upstream as an httpcore request option (`Request(extensions={"http2_header_order": ...})` consulted in `_send_request_headers`), roughly 2-4 h including tests. That removes the private-internals fragility at the same call site the patch already touches.
3. A Go sidecar would buy nothing extra for header order (already matched in Python) and would only be justified by the TLS fingerprint, which is the genuinely unreachable layer — a different project, days of work, not hours.
4. If a production fix is insisted on today: monkeypatch behind a version assertion, `httpx`/`httpcore` pinned in `requirements.txt`, and a startup self-check that the emitted order still equals the expected list.

Effort estimates are `[INF]`, not measured.

---

## Files

New, all under `docs/re/transport-probes/` (no changes to `agy_bridge.py`, `identity.py`, `tests/`, or existing probe files):

- `go_order_http2.py` — patch module (`install()`, `go_header_block()`, `--selftest`, CLI).
- `h2_probe_frames.py` — `h2_probe.py` clone that also saves raw client bytes and a frame index.
- `output/h2-httpx-before.{bin,txt,json}`, `output/h2-httpx-after.{bin,txt,json}`, `output/h2-go-before.{bin,txt,json}`, `output/h2-go-order-runs.json`.
- `docs/re/h2-order.md` — this report.
