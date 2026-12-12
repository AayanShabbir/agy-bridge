# Official Antigravity request vs. agy-bridge request — exact difference report

**Date:** 2026-12-12
**Repo state:** `main` @ `723a125` (wire-parity branch merged, 106 tests passing)
**Bridge instance measured:** `AGY_BRIDGE_HOME=~/.config/agy-bridge-unified`, `AGY_BRIDGE_TOKEN_SOURCE=keychain`, `AGY_BRIDGE_PROJECT=veta-507321`, HTTP mode left at its code default.

Evidence labels: `[OBS]` observed live or executed; `[CODE]` read from app binary/Electron bundle or bridge source; `[INF]` inferred, not captured; `[UNK]` no evidence either way.

**There is still no packet capture of an official request.** The only unanswered questions below are the ones a capture would settle: per-request header values and the exact serialized body. Everything else is code-level fact on both sides.

---

## 1. The two requests side by side

### 1.1 Bridge (exact, dumped from the running code)

`[OBS]` Produced by calling `build_request()` + `identity.headers()` on `main`:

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
  "project": "veta-507321",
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

Bodies ≥1024 bytes also get `Content-Encoding: gzip` (the bridge does not add an `Accept-Encoding` request header).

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
| 4 | HTTP version | HTTP/2 (Go client, ALPN h2) | HTTP/1.1 by code default; `AGY_BRIDGE_HTTP=auto` upgrades via httpx | **different by default** | partly; needs `auto` + httpx |
| 5 | TLS stack / fingerprint | BoringSSL (`boringcrypto` build tag) | OpenSSL via Python `ssl` or httpx | **unreachable** | no, not on this stack |
| 6 | User-Agent | `antigravity/hub/2.40.0 (…)` | same string | **identical, punctuation inferred** | — |
| 7 | `X-Aicode-Request-Id` | `req_vrtx_<24 alnum>` | `req_vrtx_<24 base62>` | **format identical, alphabet differs** | near-zero value |
| 8 | `X-Aicode-Prompt-Id` | unknown generator | `p-` + sha256(prompt)[:24] | **guessed format** | needs capture |
| 9 | `X-Aicode-Trajectory-Id` | unknown generator | `sess-` + hex | **guessed format** | needs capture |
| 10 | Trace id | `0x` + 16 hex | `0x` + 16 hex random | **format identical, value unrelated** | value only from capture |
| 11 | `X-Aicode-Account-Track` | present, runtime value | absent unless `AGY_BRIDGE_EXTRA_HEADERS` | **missing by default** | need real value |
| 12 | `X-Goog-User-Project` | present `[CODE]`, may be omitted per call `[INF]` | env-gated, off by default | **missing by default** | yes, opt-in exists |
| 13 | `x-goog-sherlog-Link` | present | absent unless supplied | **missing** | need format |
| 14 | `X-Goog-Ext-525006001-bin` | present (protobuf/binary ext) | absent unless supplied | **missing** | need value |
| 15 | `X-Vertex-AI-LLM-Shared-Request-Type`, `X-Vertex-AI-Labels` | present | absent unless supplied | **missing** | need values |
| 16 | `goog-originating-logical-product-id`, `goog-originating-service-id` | present | absent unless supplied | **missing** | need values |
| 17 | `x-host-ide-version` | `2.40.0` | `2.40.0` | **identical** | — |
| 18 | `x-host-browser-enabled` | present (`true`?) | `true` | **likely identical** | — |
| 19 | Jetski trio | remote-control mode only | absent unless supplied | **correctly absent** | — |
| 20 | `project` | `loadCodeAssist` result / tier-driven | `veta-507321` (env) | **different value, same field** | by project choice |
| 21 | `requestType` | `"agent"` `[INF]` | `"agent"` | **likely identical** | — |
| 22 | `userPromptId` wrapper field | present `[CODE]` | now emitted, equal to the `X-Aicode-Prompt-Id` value `[CODE]` | **added** (equality `[INF]`) | — |
| 23 | `enabledCreditTypes` wrapper field | present, e.g. `GOOGLE_ONE_AI` `[CODE]` | now emitted from `AGY_BRIDGE_CREDIT_TYPES` (comma-separated), omitted when unset | **added**, opt-in | operator supplies the value |
| 24 | `userAgent` wrapper field | `[UNK]` value | `"antigravity"` | **unverified** | needs capture |
| 25 | `sessionId` format | `[UNK]` | `sess-<24 hex>` | **unverified** | needs capture |
| 26 | `thinkingConfig` | `[CODE]` field exists; levels set by model tier | always injected, `includeThoughts: true`, level from model suffix | **probably close, values unverified** | partial |
| 27 | `labels`, `safetySettings`, `cachedContent`, `sessionResumption` | present in schema | never sent | **missing optional fields** | low priority |
| 28 | `continuationToken` | used for mid-stream resume | accepted in `build_request`, not driven | **partially implemented** | yes, engine work |
| 29 | `alt=sse` + SSE response contract | same | same | **identical** | — |
| 30 | Startup call graph | `loadCodeAssist` + `fetchAvailableModels` each launch | `fetchAvailableModels` only when `AGY_BRIDGE_PROJECT` is set | **different behaviour** | yes |
| 31 | Volume / cadence | one interactive session | thread-per-request, unbounded | **different** | policy, not code |
| 32 | Local API | CSRF-gated gRPC/Connect on loopback | OpenAI HTTP + static bearer | **different trust boundary** | n/a |

---

## 3. What a server can actually key on

Ordered by how cheap the signal is to use:

1. **`azp`/`aud` of the bearer token** — now matches (row 1–3).
2. **`User-Agent`** — matches (row 6).
3. **Header set completeness** — still distinguishable: the bridge omits `X-Aicode-Account-Track`, sherlog, extension, Vertex, originating-product, and (by default) `X-Goog-User-Project` (rows 11–16).
4. **HTTP/2 + TLS fingerprint** — distinguishable: HTTP/1.1 by default, OpenSSL handshake (rows 4–5).
5. **Wrapper field set** — closer: `userPromptId` is now sent and `enabledCreditTypes` fills when the operator supplies it (rows 22–23).
6. **Identifier shapes** — partially distinguishable: prompt/trajectory ids have the wrong derivation even though they look plausible (rows 8–9).
7. **Volume and retry behaviour** — distinguishable and the most likely enforcement signal in practice.

Rows 3, 5, and 7 are closed. Rows 11–16 are representable but unfilled. Rows 4–5 are the hard wall. Rows 22–23 are now emitted (23 opt-in); rows 8–9 and 24–26 need one capture to finish.

## 4. What one packet capture would settle

`userPromptId` is now emitted and equals the `X-Aicode-Prompt-Id` value; that equality is an inference from the app having one prompt id per turn, not a captured fact.

Everything currently marked `[UNK]` or "needs value": the per-request header values for rows 11, 13–16; the exact body for rows 22–26; the prompt/trajectory id generators. The method already documented is a TLS-terminating proxy with a leaf cert plus `SSL_CERT_FILE` exported to the language server, and it leaves a root CA and live tokens behind unless cleaned.

## 5. Honest bottom line

With the unified client and the keychain source, the bridge now presents the same OAuth identity, the same UA, the same endpoint, the same auth scheme, and the same SSE contract as the official client. It still differs in transport (HTTP/1.1 + OpenSSL), in header completeness, and in body wrapper fields, and those three are exactly the layers a backend can inspect without parsing semantics. Account-level enforcement on the tested account blocks generation regardless of any of this: `loadCodeAssist` returns 200 with `standard-tier` while `streamGenerateContent` returns `403 TOS violation`.
