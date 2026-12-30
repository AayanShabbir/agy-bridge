# Official Antigravity request vs. agy-bridge request — exact difference report

**Date:** 2026-12-12
**Repo state:** `main` @ `723a125` (wire-parity branch merged, 106 tests passing)
**Bridge instance measured:** `AGY_BRIDGE_HOME=~/.config/agy-bridge-unified`, `AGY_BRIDGE_TOKEN_SOURCE=keychain`, `AGY_BRIDGE_PROJECT=example-project`, HTTP mode left at its code default (`auto` since 2026-12-12: h2 when httpx is installed, else 1.1).

Evidence labels: `[OBS]` observed live or executed; `[CODE]` read from app binary/Electron bundle or bridge source; `[INF]` inferred, not captured; `[UNK]` no evidence either way.

**There is still no packet capture of an official request.** The only unanswered questions below are the ones a capture would settle: per-request header values and the exact serialized body. Everything else is code-level fact on both sides.

---

> **Correction 2026-12-12 — the "13 missing headers" premise was wrong.**
> `docs/re/ccpa-headers.md` resolves the write sites. On the consumer CCPA path the app writes **6 fixed header
> names** plus one per-request passthrough map (`ccpahttp.(*Transport).newPostRequest` 0x101671240 and
> `(*CodeAssistClient).setHeaders` 0x101d38ef0). Most names this report listed as "missing" are not request
> headers on this path at all:
>
> - **response-only** (read from the response, never written): `X-Cloudaicompanion-Trace-Id`, `X-Goog-Sherlog-Link`
> - **inbound-only** (host → language_server gRPC metadata): `x-host-ide-version`, `x-host-browser-enabled`
> - **Vertex-only**: `X-Vertex-AI-Labels`, `X-Vertex-AI-LLM-Shared-Request-Type`, `X-Goog-Ext-525006001-bin`
> - **remote-control-only**: `X-Jetski-Via-Remote-Control`, `-Remote-Control-Transport`, `-Remote-Control-User-Agent`
> - **other legs only**: `X-Aicode-Trajectory-Id` (BAIC/AICode/Vertex converters), `X-Aicode-Prompt-Id` (BAIC);
>   `X-Aicode-Request-Id` is never originated here and appears only if the host put it in the turn metadata map
>
> The bridge now sends exactly those 6 names, 2 of them conditional (`X-Goog-User-Project`,
> `X-Goog-Request-Reason`). The six it used to add on every request (`Accept`, `x-host-ide-version`,
> `x-host-browser-enabled`, `X-Aicode-Trajectory-Id`, `X-Aicode-Request-Id`, `X-Cloudaicompanion-Trace-Id`) were
> forgery signals, not parity, and are gone from the default path. Rows 10, 13, 17 and 18 below are superseded by
> this note.

## 1. The two requests side by side

### 1.1 Bridge (exact, dumped from the running code)

`[STALE]` The header list below predates the 2026-12-12 correction: six of those names are no longer sent.
`[OBS]` Produced by calling `build_request()` + `identity.headers()` on `main` before the identifier fix. Current shapes: `X-Aicode-Request-Id` = `<convID>/<uuid4>`, `X-Aicode-Prompt-Id` = 32 lowercase hex, `X-Aicode-Trajectory-Id` = the conversation id verbatim, body `sessionId` = decimal FNV-1a-64 of that id, plus `X-Aicode-Account-Track: consumer`.

```http
POST /v1internal:streamGenerateContent?alt=sse HTTP/1.1
Host: daily-cloudcode-pa.googleapis.com
Authorization: Bearer <access_token>
User-Agent: antigravity/hub/2.40.0 (aidev_client; os_type=darwin; arch=arm64; cl=5902526466359296)
Content-Type: application/json
Accept: application/json, text/event-stream
X-Cloudaicompanion-Trace-Id: 0xf884e0dea0f757b3
x-host-ide-version: 2.40.0
x-host-browser-enabled: true
X-Aicode-Request-Id: req_vrtx_G4KkuxAfqeDMF27FfaHkJTuA
X-Aicode-Prompt-Id: p-c5f5d11a5a5a77adbec31799
X-Aicode-Trajectory-Id: sess-aec9d882a00d615a71b2
Connection: keep-alive
Content-Length: <n>
```

Body (657 bytes for the sample turn):

```json
{
  "project": "example-project",
  "requestId": "req_vrtx_G4KkuxAfqeDMF27FfaHkJTuA",
  "request": {
    "contents": [{"role": "user", "parts": [{"text": "List the files in the repo root."}]}],
    "systemInstruction": {"role": "user", "parts": [{"text": "You are a coding agent. Be terse."}]},
    "tools": [{"functionDeclarations": [{"name": "list_files", "description": "...", "parameters": {...}}]}],
    "generationConfig": {"thinkingConfig": {"includeThoughts": true, "thinkingLevel": "HIGH"}},
    "sessionId": "sess-aec9d882a00d615a71b2"
  },
  "model": "gemini-3.8-flash-high",
  "userAgent": "antigravity",
  "requestType": "agent",
  "userPromptId": "p-c5f5d11a5a5a77adbec31799"
}
```

Bodies ≥1024 bytes also get `Content-Encoding: gzip`; every request sends `Accept-Encoding: gzip`, matching Go's net/http default.

### 1.2 Official app (best reconstruction)

`[CODE]` Header names present in the Go `language_server`; the model-call set is a superset of what the bridge sends:

```http
POST /v1internal:streamGenerateContent?alt=sse HTTP/2
Host: daily-cloudcode-pa.googleapis.com
Authorization: Bearer <app access token>
User-Agent: antigravity/hub/2.40.0 (aidev_client; os_type=darwin; arch=arm64; cl=5902526466359296)   [INF] exact punctuation
Content-Type: application/json
Accept: application/json, text/event-stream                                              [INF]
X-Aicode-Request-Id / X-Aicode-Prompt-Id / X-Aicode-Trajectory-Id                        [CODE]
X-Aicode-Account-Track                                                                    [CODE]
X-Goog-User-Project                                                                       [CODE]
x-cloudaicompanion-trace-id                                                               [CODE, lowercase in binary]
x-goog-sherlog-Link                                                                       [CODE, lowercase g]
X-Goog-Ext-525006001-bin                                                                  [CODE]
X-Vertex-AI-LLM-Shared-Request-Type / X-Vertex-AI-Labels                                  [CODE]
goog-originating-logical-product-id / goog-originating-service-id                         [CODE]
x-host-ide-version / x-host-browser-enabled                                               [CODE]
X-Jetski-Via-Remote-Control / -Transport / -User-Agent  (remote-control mode only)         [CODE]
```

`[CODE]` Wrapper field names in the binary: `project`, `request_id`, `request` (`GenerateContentRequest`), `model`, `user_prompt_id`, `user_agent`, `request_type`, `enabledCreditTypes`. Inner request fields: `contents`, `systemInstruction`, `tools`, `toolConfig`, `generationConfig`, `sessionId`, `labels`, `safetySettings`, `cachedContent`, `thinkingConfig`, `sessionResumption`, `continuationToken`.

---

## 2. Difference ledger

| # | Layer | Official | Bridge | Status | Closable? |
|---|---|---|---|---|---|
| 1 | OAuth client | `884…` unified (or `107…` personal) | operator file; now able to be `884…` | **closed by configuration** | yes, done |
| 2 | Refresh token provenance | Keychain `gemini`/`antigravity-unified` | `AGY_BRIDGE_TOKEN_SOURCE=keychain` reads the same item | **closed** | yes, done |
| 3 | Token audience (`azp`) | `884…` | `884…` when configured as above | **identical** | — |
| 4 | HTTP version | HTTP/2 (Go client, ALPN h2) | HTTP/2 when `httpx[http2]` is installed (`AGY_BRIDGE_TRANSPORT=auto`); falls back to HTTP/1.1 otherwise. Pseudo-header order **matched by default on h2**: `AGY_BRIDGE_H2_GO_ORDER` defaults on and patches httpcore to emit `:authority,:method,:path,:scheme` with `accept-encoding` last, measured byte-identical to Go apart from port digits and one Huffman choice (`docs/re/h2-order.md`); `=0` opts out | **version and pseudo-order matched by default on h2; regular-header order is randomised by Go itself, so it is not a target** | no; h2 still terminates at ALPN/vendor-quirk level identical to Go only in the HEADERS block |
| 5 | TLS stack / fingerprint | Go `crypto/tls` (the app is built with `boringcrypto`, which swaps primitives only, so the ClientHello is Go's) `[OBS]` | `AGY_BRIDGE_TRANSPORT=go` runs the call through the Go sidecar (`sidecar/`, opt-in, binary built by `sidecar/build.sh`), measured byte-identical to the local Go reference (`d051f60c…`, 0 differing bytes); the default `auto`/`h2`/`1.1` paths stay OpenSSL | **reachable at the Go-reference level, unproven at the app level** | remains unverified: no capture of the app's own ClientHello, and the app's Go 1.28 differs from the 1.27.1 build here (gotip is closer; no 1.28-RC tarball exists) |
| 6 | User-Agent | `antigravity/hub/2.40.0 (…)` | same string | **identical, punctuation inferred** | — |
| 7 | `X-Aicode-Request-Id` | `<convID>/<uuid4>` (`ccpa.ComputeRequestID` branch 1); `req_vrtx_*` is a server response id | `<convID>/<uuid4>` | **format matches the app's branch** | — |
| 8 | `X-Aicode-Prompt-Id` | not sent by the app on this path; only the BAIC `business_licensed_enterprise` leg sets it (`docs/re/ids-and-body-2.md` §3) | not sent by default; `AGY_BRIDGE_BAIC=1` emits the same formula | **not sent by the app on this path; bridge gated off** | — |
| 9 | `X-Aicode-Trajectory-Id` | **not a header on this path** (BAIC/AICode/Vertex only); the id rides in the body | body only; header not sent | **corrected 2026-12-12: header dropped** | — |
| 10 | Trace id | **not a request header on this path** (response-only read) | not sent | **corrected 2026-12-12: header dropped from the bridge** | — |
| 11 | `X-Aicode-Account-Track` | present, `consumer` (or `business` when scope ∈ {`gcp`,`adc`}) | `consumer` by default; `AGY_BRIDGE_ACCOUNT_TRACK` overrides, empty drops it | **matches** | — |
| 12 | `X-Goog-User-Project` | present `[CODE]` whenever a project resolves (cloudcode-pa host + consumer AI Code URL + non-empty project) | sent by default for an owned project; `AGY_BRIDGE_QUOTA_HEADER=0` drops it | **matches the conditional gate** | — |
| 13 | `x-goog-sherlog-Link` | **not sent — response-only read** | not sent unless supplied | **no gap** | — |
| 14 | `X-Goog-Ext-525006001-bin` | present (protobuf/binary ext) | byte-exact value behind `AGY_BRIDGE_VERTEX_HEADERS=1` | **reproducible, opt-in** (app's emit gate unresolved) | — |
| 15 | `X-Vertex-AI-LLM-Shared-Request-Type`, `X-Vertex-AI-Labels` | present | labels byte-exact behind `AGY_BRIDGE_VERTEX_HEADERS=1`; tier sent only for `flex`/`priority` via `AGY_BRIDGE_SERVICE_TIER` | **reproducible, opt-in** (emit gates unresolved) | — |
| 16 | `goog-originating-logical-product-id`, `goog-originating-service-id` | map entries inside `X-Vertex-AI-Labels`, not standalone headers | inside the same header value | **matches the proven form** | — |
| 17 | `x-host-ide-version` | **not sent — inbound gRPC metadata only** | not sent | **no gap** (was a forgery signal) | — |
| 18 | `x-host-browser-enabled` | **not sent — inbound gRPC metadata only** | not sent | **no gap** (was a forgery signal) | — |
| 19 | Jetski trio | remote-control mode only | absent unless supplied | **correctly absent** | — |
| 20 | `project` | `loadCodeAssist` result / tier-driven | `example-project` (env) | **different value, same field** | by project choice |
| 21 | `requestType` | `"agent"` `[INF]` | `"agent"` | **likely identical** | — |
| 22 | `userPromptId` wrapper field | not sent by the app on this path (`ToRequestPayload` never sets it; `docs/re/ids-and-body-2.md` §4) | not sent by default; `AGY_BRIDGE_BAIC=1` emits it equal to the prompt-id header | **not sent by the app on this path; bridge gated off** | — |
| 23 | `enabledCreditTypes` wrapper field | present, e.g. `GOOGLE_ONE_AI` `[CODE]` | now emitted from `AGY_BRIDGE_CREDIT_TYPES` (comma-separated), omitted when unset | **added**, opt-in | operator supplies the value |
| 24 | `userAgent` wrapper field | `[UNK]` value | `"antigravity"` | **unverified** | needs capture |
| 25 | `sessionId` format | decimal `FNV-1a-64` of the conversation id | decimal `FNV-1a-64` of the conversation id | **algorithm matches, hashed input unverified** | capture confirms the input |
| 26 | `thinkingConfig` | `[CODE]` field exists; levels set by model tier | always injected, `includeThoughts: true`, level from model suffix | **probably close, values unverified** | partial |
| 27 | `labels`, `safetySettings`, `cachedContent`, `sessionResumption` | present in schema | never sent | **missing optional fields** | low priority |
| 28 | `continuationToken` | used for mid-stream resume | accepted in `build_request`, not driven | **partially implemented** | yes, engine work |
| 29 | `alt=sse` + SSE response contract | same | same | **identical** | — |
| 30 | Startup call graph | `loadCodeAssist` + `fetchAvailableModels` each launch | `fetchAvailableModels` only when `AGY_BRIDGE_PROJECT` is set | **different behaviour** | yes |
| 31 | Volume / cadence | one interactive session | thread-per-request, unbounded | **different** | policy, not code |
| 32 | Local API | CSRF-gated gRPC/Connect on loopback | OpenAI HTTP + static bearer | **different trust boundary** | n/a |

Note on rows 11–16: the two `goog-originating-*` names are **entries inside the `X-Vertex-AI-Labels` map**, not standalone request headers (row 16 now reflects that), and the sherlog name appears in response/debug paths (`printDebugInfo`, `(*ResponseStream).receiveLocked`, `httpErrorFromResponse`). See `docs/re/gates.md`: the labels header is emitted only for `APIProvider == 26` (Anthropic-on-Vertex) inside a Vertex leg, and the ext header only inside the Vertex metadata helper, so the bridge sends both only with `AGY_BRIDGE_VERTEX_HEADERS=1`, documented as the Vertex/Claude path.

**Path map (`docs/re/gates.md`).** The app has three distinct request paths and the headers do not overlap:
- **Consumer CCPA path** (a normal Gemini turn on `daily-cloudcode-pa`): `X-Aicode-Account-Track` via `setHeaders`, plus the common trace/request/trajectory ids. No prompt id, no Vertex headers.
- **Vertex path** (`business_agent_platform_paygo` tier): `X-Aicode-Account-Track`, unconditional `X-Goog-Ext-525006001-bin`, and conditionally `X-Vertex-AI-Labels` (Anthropic-on-Vertex only, `APIProvider == 26`) and `X-Vertex-AI-LLM-Shared-Request-Type` (`flex`/`priority` **and** `IsBusinessPayGo`). A Gemini turn must not carry any of these.
- **Remote-control path**: `X-Jetski-Via-Remote-Control` and `X-Jetski-Remote-Control-Transport` only; everything else is passthrough.
`X-Goog-Sherlog-Link` is never written on any path (response-only read).

---

## 3. What a server can actually key on

Ordered by how cheap the signal is to use:

1. **`azp`/`aud` of the bearer token** — now matches (row 1–3).
2. **`User-Agent`** — matches (row 6).
3. **Header set** — now matches on the fixed names: the bridge sends the same 6 the app writes on this path (`docs/re/ccpa-headers.md`; the extras it used to add were never sent upstream). Values remain the open gap: `X-Goog-User-Project` and the account-track value depend on runtime state.
4. **HTTP/2 + TLS fingerprint** — still distinguishable: HTTP/2 is now the default when httpx is installed, but the handshake is OpenSSL rather than Go `crypto/tls` and the h2 header order differs (rows 4–5).
5. **Wrapper field set** — `userPromptId` is **not** sent on this path (row 22); `enabledCreditTypes` fills when the operator supplies it (row 23).
6. **Identifier shapes** — partially distinguishable: prompt/trajectory ids have the wrong derivation even though they look plausible (rows 8–9).
7. **Volume and retry behaviour** — distinguishable and the most likely enforcement signal in practice.

Rows 3, 5, and 7 are closed. Rows 11–16 are representable but unfilled, and for rows 13–16 even the app's request-side use is unproven. Rows 4–5 improve but do not close: h2 covers ALPN and version, not header order or the TLS handshake. Rows 22–23 are now emitted (23 opt-in); rows 8–9 and 24–26 need one capture to finish.

## 4. Measured transport and header evidence

Two measurement reports back the corrections above. They are the evidence, not a claim of parity:

- `docs/re/transport.md` — ClientHello captures from local Go builds and from Python `ssl`/`httpx`/`curl_cffi`. Key result `[OBS]`: a `GOEXPERIMENT=boringcrypto` Go build emits a ClientHello byte-identical to plain Go after normalisation, so `boringcrypto` swaps crypto primitives only and the app's handshake is Go `crypto/tls`. httpx with `http2=True` does offer ALPN `h2` and completes a handshake, but its ClientHello is OpenSSL's, not Go's, and its h2 header order (pseudo-header order, `accept-encoding` position and value) differs from Go's client. h2 closes the version gap, not the fingerprint.
- `docs/re/header-values.md` — static disassembly of the app binary. Key result: the two `goog-originating-*` names are map entries built by `vertexAILabels` for `X-Vertex-AI-Labels`, and the sherlog reference sits in response/debug code paths, so neither is proven to be a request header the app sends.

What remains unresolved after those reports: whether the app's Go 1.28-RC ClientHello differs from the local 1.27.1 capture in group IDs; the full serialised `X-Vertex-AI-Labels` value (map ordering, conditional fields); the `X-Goog-Ext-525006001-bin` descriptor and full stream-ID recipe; `X-Vertex-AI-LLM-Shared-Request-Type` normalisation cases; and any live-request proof for rows 11–16, which still needs a capture.

## 5. What one packet capture would settle

`userPromptId` and `X-Aicode-Prompt-Id` are gated off by default (`AGY_BRIDGE_BAIC`); the app sets them only on the BAIC leg.

Everything currently marked `[UNK]` or "needs value": the per-request header values for rows 11, 13–16; the exact body for rows 22–26; the prompt/trajectory id generators. The method already documented is a TLS-terminating proxy with a leaf cert plus `SSL_CERT_FILE` exported to the language server, and it leaves a root CA and live tokens behind unless cleaned.

## 6. Honest bottom line

With the unified client and the keychain source, the bridge now presents the same OAuth identity, the same UA, the same endpoint, the same auth scheme, and the same SSE contract as the official client. The upstream transport now defaults to HTTP/2 when `httpx[http2]` is installed, but it still differs in TLS stack (OpenSSL rather than Go `crypto/tls`), in h2 header order, in header completeness, and in body wrapper fields, and those are exactly the layers a backend can inspect without parsing semantics. Account-level enforcement on the tested account blocks generation regardless of any of this: `loadCodeAssist` returns 200 with `standard-tier` while `streamGenerateContent` returns `403 TOS violation`.
