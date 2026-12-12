# Antigravity 2.40.0 Client Wire Behavior vs. the Current `agy-bridge`

**Status:** current as of 2026-12-11, after bridge commit `68109fa`.

> **Update 2026-12-12 (wire-parity branch):** `identity.headers()` now sends `X-Goog-User-Project` when the project is owned (never `aicode-consumers`); `request_id()` emits `<convID>/<uuid4>`; `build_request()` accepts a `continuationToken`; an optional `httpx` HTTP/2 transport exists (`AGY_BRIDGE_HTTP=h2|auto`, default `1.1`); `headers()` emits `X-Cloudaicompanion-Trace-Id`, `x-host-ide-version`, `x-host-browser-enabled`, `X-Aicode-Account-Track`, and the remaining app header names from `AGY_BRIDGE_EXTRA_HEADERS`; `AGY_BRIDGE_TOKEN_SOURCE=keychain` reads the app's unified token from the macOS Keychain, and the `884…` client + app secret is verified to refresh it. Still residual: the secret is operator-supplied and not in this repo, verified TLS/JA3, runtime-only header values unless supplied, full continuation resume. See `docs/AGY_CLIENT_RE_FINDINGS.md`.
**Scope:** how the official Antigravity desktop client sends model requests, and how the current direct `agy-bridge` repo differs at each layer.
**Relationship to earlier report:** this document supersedes §8 of `~/Documents/Antigravity_Endpoint_Auth_Report.md` for the *current* bridge. That section described the bridge before the app-shaped identity work and before the owned-project fix; it is retained as history.

**Evidence labels used below**

| Label | Meaning |
|---|---|
| `[OBS]` | Observed at runtime: process inspection, live logs, live HTTP probes, or a real completion. |
| `[CODE]` | Static code or strings in the app bundle / Go binary / bridge source. |
| `[INF]` | Inferred from the flow or from a standard client library; not captured on the wire. |
| `[BRIDGE]` | Current `agy-direct` source at commit `68109fa`. |

No access tokens, refresh tokens, ID tokens, OAuth client secrets, CSRF values, host-bridge tokens, or bridge API keys appear in this document.

---

## 0. Executive summary

The official client and the bridge agree on the easy part:

- same upstream host: `daily-cloudcode-pa.googleapis.com`;
- same generation path: `POST /v1internal:streamGenerateContent?alt=sse`;
- same `Authorization: Bearer <access_token>` scheme;
- same SSE response family (`candidates`, `usageMetadata`, `responseId`, `modelVersion`);
- same general wrapper fields (`project`, `requestId`, `request`, `model`, `userAgent`, `requestType`).

They differ on the part that identifies and authenticates the caller:

| Layer | Official Antigravity | Current bridge |
|---|---|---|
| Runtime | Electron shell + Go `language_server` | standalone Python HTTP server |
| Login | Google OAuth code + PKCE + loopback callback | no login; refresh-token grant |
| OAuth client | official app client (`884…` unified, `107…` personal) | user-supplied client file (any client you hold) |
| Token storage | macOS Keychain, keyring-first | optional Keychain read (`AGY_BRIDGE_TOKEN_SOURCE=keychain`) or plaintext refresh-token file + `token_cache.json` |
| HTTP stack | Go client, HTTP/2 | Python `http.client`, HTTP/1.1 |
| Identity headers | full `X-Aicode-*` / trace family | request, prompt, trajectory, trace id, host ide/browser; the rest only from `AGY_BRIDGE_EXTRA_HEADERS` |
| Quota project | dynamic, `loadCodeAssist`-driven | `AGY_BRIDGE_PROJECT` env override, else cached/`aicode-consumers` |
| Body | native `GenerateContentRequest` | OpenAI → Gemini translation |
| Local API | CSRF-gated loopback HTTP/gRPC | OpenAI-compatible loopback HTTP + optional bearer key |
| Streaming | SSE → internal steps, continuation-capable | SSE → OpenAI chunks, no continuation resume |

The bridge is a **transport and response-format emulation**, not a complete client emulation. The app-shaped identity plus the opt-in Keychain token source can now reproduce the app's OAuth client identity and token lineage when the operator supplies the app's `884…` client secret (verified: that pair refreshes the unified token; see §3.5). Transport fingerprint, body schema, project selection, and behavioral gaps remain.

---

## 1. The official Antigravity client

### 1.1 Process topology

`[OBS]` The desktop app is an Electron shell around a Go `language_server` child process.

```text
Electron main
  ├─ Hub window / renderer
  ├─ host bridge on 127.0.0.1
  └─ spawns Go language_server
        ├─ OAuth client + token storage
        ├─ local HTTP/gRPC API on loopback
        └─ model HTTP/SSE client → daily-cloudcode-pa.googleapis.com
```

The Electron layer creates the window, the loopback host bridge, and the child process. The Go process owns sign-in, token refresh, model calls, and the local API. The renderer talks to the Go process over loopback; the Go process talks to Google.

`[OBS]` In the inspected run the language server exposed an HTTPS/gRPC port and an HTTP port on loopback. The exact ports change per launch.

### 1.2 Authentication and token lifecycle

`[OBS]` Desktop sign-in is a standard Google OAuth 2.0 authorization-code flow with PKCE:

- `response_type=code`
- `access_type=offline`
- `code_challenge_method=S256`
- `prompt=consent`
- loopback redirect at `/auth/callback`
- random `state` validated by the local listener
- token exchange at `https://oauth2.googleapis.com/token`
- `client_secret_post` client authentication

`[OBS]` The live log shows the sequence `listener_bound` → `browser_open_requested` → `callback_received` → `code_exchanged` → `validated` → `outcome=success`.

`[CODE]` The app carries three sign-in client families:

| Mode | Client ID | Scope family |
|---|---|---|
| Personal / consumer | `1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com` | `cloud-platform`, `userinfo.email`, `userinfo.profile`, `cclog`, `experimentsandconfigs`, `auth/aicode` |
| Business / unified | `884354919052-36trc1jjb3tguiac32ov6cod268c5blh.apps.googleusercontent.com` | `cloud-platform`, `userinfo.email`, `userinfo.profile`, `cclog`, `experimentsandconfigs`, `auth/flexible-api` |
| Workforce Identity Federation | `a2a6f0e3e-3ff0-462b-869a-47277df4c806` | `cloud-platform`, `openid`, `email`, `profile`, `offline_access` |

`[OBS]` The live unified token's `azp`/`aud` was the `884…` client. The keychain item was stored under service `gemini`, account `antigravity-unified`, encoded as `go-keyring-base64:` plus JSON. The token object contains `access_token`, `refresh_token`, `token_type`, and `expiry`; the surrounding object contains `auth_method`, `unified`, `id_token_email`, and `writer_id`.

`[CODE]` Token storage is a `compositeTokenStorage`: keyring primary, file fallback, and mirroring when the keyring is unavailable or times out. Refresh uses `golang.org/x/oauth2`; the refreshed token is written back through `UpdateStoredToken`.

`[CODE]` The client secret is embedded in the desktop binary (prefix and value withheld here). That is normal for a Google “installed application” client; the secret is not sent on model requests. It is used only at the token endpoint during code exchange or refresh.

### 1.3 Endpoint inventory

`[OBS]` The runtime path in the inspected session:

| Endpoint | Runtime use | Purpose |
|---|---|---|
| `POST https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse` | observed | main streaming generation |
| `POST https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist` | observed | account/project/tier onboarding |
| `POST https://daily-cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels` | observed | model catalog for the account |
| `https://jetski-webchannel.googleapis.com:443` | observed | web channel / remote-control transport |

`[CODE]` Additional hosts exist in the binary but were not exercised:

- `cloudcode-pa.googleapis.com` — production Cloud Code PA host/fallback;
- `autopush-cloudcode-pa.sandbox.googleapis.com`, `preprod-daily-cloudcode-pa.sandbox.googleapis.com`, `cloudcode-pa.sandbox.googleapis.com` — sandbox/staging;
- `businessaicode.googleapis.com` — Business AI Code path;
- `aicode.googleapis.com` — AICode backend selected by CCPA routing;
- `generativelanguage.googleapis.com` — Gemini API path (API key / direct Gemini);
- `{location}-aiplatform.googleapis.com` — Vertex AI path.

`[OBS]` The Electron shell passes `--cloud_code_endpoint https://daily-cloudcode-pa.googleapis.com` and `--api_server_url https://generativelanguage.googleapis.com`. In the inspected run, model/config traffic went to the Cloud Code host; the Gemini API host was not used.

### 1.4 Generation request anatomy

#### Method and URL

`[OBS]`

```http
POST /v1internal:streamGenerateContent?alt=sse HTTP/2
Host: daily-cloudcode-pa.googleapis.com
```

`[INF]` The Go HTTP client uses HTTP/2 by default for an HTTPS host that advertises it. The report records HTTP/2; no TLS packet capture was performed.

#### Headers

`[CODE]` Header names present in the Go binary:

| Header | Role |
|---|---|
| `Authorization: Bearer <access_token>` | OAuth access token |
| `User-Agent` | client family/version |
| `Content-Type: application/json` | body type |
| `Accept` | `application/json, text/event-stream` |
| `X-Aicode-Request-Id` | per-request correlation |
| `X-Aicode-Prompt-Id` | per-prompt correlation |
| `X-Aicode-Trajectory-Id` | conversation/trajectory correlation |
| `X-Aicode-Account-Track` | account track / experiment bucket |
| `X-Goog-User-Project` | quota/billing project |
| `X-Cloudaicompanion-Trace-Id` | distributed trace |
| `X-Goog-Sherlog-Link` | Google request logging |
| `X-Goog-Ext-525006001-bin` | Google API extension; purpose unknown |
| `X-Vertex-AI-LLM-Shared-Request-Type` | Vertex/Business AI Code attribution |
| `goog-originating-logical-product-id` | product attribution |
| `X-Jetski-Via-Remote-Control` | remote-control/SSH relay |
| `X-Jetski-Remote-Control-Transport` | remote-control transport |
| `X-Jetski-Remote-Control-User-Agent` | remote-control UA |

`[CODE]` The User-Agent is built from `--override_user_agent_name antigravity` and `--override_ide_version 2.40.0`. The binary contains the debug format string `Request User-Agent to %s:\nUser-Agent: %s\n`. The exact punctuation is inferred; the bridge uses the observed app-shaped value:

```text
antigravity/hub/2.40.0 (aidev_client; os_type=darwin; arch=arm64; cl=5902526466359296)
```

`[CODE]` The binary also carries the generic Go API client UA `google-api-go-client/0.5`; it may be used by auxiliary Google API calls, not the model stream.

`[INF]` Not every listed header is necessarily sent on every call. Presence in the binary is strong evidence of capability; per-request use is not proven without a packet capture.

#### Body

`[CODE]` The body is a `GenerateContentRequest`-shaped JSON object. Field names present in the binary:

- `contents`
- `systemInstruction`
- `tools`
- `toolConfig`
- `generationConfig`
- `model`
- `sessionId`
- `labels`
- `safetySettings`
- `cachedContent`
- `thinkingConfig`
- `sessionResumption`

`[INF]` The exact serialized body was not logged. The report marks the body schema as static/string evidence, not a captured payload.

`[OBS]` The app’s `loadCodeAssist` response in the inspected session reported:

- `cloudaicompanionProject = aicode-consumers`
- `currentTier = free-tier`
- `allowedTiers = [free-tier, standard-tier]`
- `gcpManaged = false`
- `paidTier = g1-pro-tier` (“Google AI Pro Trial”, credit type `GOOGLE_ONE_AI`)

`[OBS]` A direct REST `loadCodeAssist` with the app token and `{}` reported `allowedTiers = [standard-tier]` and `ineligibleTiers = [free-tier / GOOGLE_TOS_NOT_SUPPORTED_BY_CLIENT]`. The app’s own RPC instead reported `currentTier = free-tier`. The two paths are not equivalent.

#### Streaming response

`[OBS]` The upstream returns `Content-Type: text/event-stream`. Each event is:

```text
data: {"candidates":[{"content":{"parts":[{"text":"..."}]},"finishReason":...}],
       "usageMetadata":{"promptTokenCount":...,"candidatesTokenCount":...,
                        "thoughtsTokenCount":...,"cachedContentTokenCount":...},
       "responseId":"...","modelVersion":"..."}
```

`[CODE]` The binary contains SSE decoder strings (`unmarshal SSE event`, `decoding in-band SSE JSON error`, `got Content-Type %s instead of text/event-stream for standalone SSE stream`) and `UsageMetadata` fields:

- `promptTokenCount`
- `candidatesTokenCount`
- `totalTokenCount`
- `thoughtsTokenCount`
- `cachedContentTokenCount`
- `toolUsePromptTokenCount`

`[OBS]` The log records `ResponseID: <id>` and `Trace: 0x<hex>` for each call. The server can correlate the whole stream to the bearer token, request ID, prompt ID, trajectory ID, response ID, and trace ID.

#### Streaming behavior and retries

`[CODE]` The language server converts SSE frames into internal stream steps and forwards deltas to the Hub over the local Connect stream (`StreamModelResponse` / `StreamCascadeReactiveUpdates`).

`[CODE]` It handles text deltas, thought summaries, tool-call deltas, finish reasons, usage metadata, `thoughtSignature`, `citationMetadata`, and `safetyRatings`.

`[CODE]` Retry/continuation strings include `midStreamRetryBaseBackoff`, `MaxContinuationAttempts`, `latestContinuationToken`, `commitLegBoundaryTokens`, and `streamStepConverter`. The client can resume a broken stream with a continuation token rather than restart the whole turn.

`[OBS]` Authentication is per request, not per chunk. The frames carry no separate token. If the access token expires, the client refreshes before the next request or resumes with a fresh bearer token.

### 1.5 How the endpoint identifies the client

The backend does not receive a single `client=antigravity` field. It sees layers:

1. **OAuth client identity (strongest).** The bearer token was issued to an official Antigravity sign-in client. The token layer can attribute `aud`/`azp` and scopes.
2. **HTTP headers.** `User-Agent`, `X-Aicode-*`, `X-Goog-User-Project`, `X-Cloudaicompanion-Trace-Id`, and the other trace/extension headers.
3. **Request content and routing.** `loadCodeAssist` project/tier, `sessionId`, `labels`, model ID, and the `GenerateContentRequest` schema.
4. **Behavior.** Startup calls (`loadCodeAssist`, `fetchAvailableModels`), stream cadence, retry/continuation behavior, concurrency, and volume.

`[INF]` No plaintext email or password is sent in model requests; identity is the bearer token. No client secret is sent on model requests. No per-chunk auth exists.

### 1.6 Local control plane is separate

`[OBS]` The app also has a local control plane that never goes to Google:

| Token | Creator | Use |
|---|---|---|
| LS admin CSRF token | Electron main, per launch | local HTTP/gRPC calls (`x-codeium-csrf-token`; LS also accepts `x-antigravity-csrf-token`) |
| Hub bootstrap token | LS `POST /auth/mint` | single-use, ~60 s, URL fragment `#t=` |
| Host-bridge bearer | Electron main, 32 random bytes | LS → Electron host calls over loopback |
| Daemon discovery | LS writes `daemon/hub_<port>.json` | pid, ports, version, CSRF value (redacted) |

These are not model access tokens. Confusing them with the OAuth token is a common reading error.

---

## 2. The current `agy-bridge`

### 2.1 Runtime and public API

`[BRIDGE]` The bridge is a standalone Python process. It does not start the Antigravity app, does not use the language server, and does not need the app to be running.

- Listens on `127.0.0.1:8794` by default (`AGY_BRIDGE_PORT`).
- `GET /health`
- `GET /v1/models`
- `POST /v1/chat/completions` (OpenAI-compatible, stream and non-stream)
- `ThreadingHTTPServer`; one thread per request.
- Local auth: `AGY_BRIDGE_API_KEY` or `$AGY_BRIDGE_HOME/api_key`; if neither is set, loopback dev mode accepts requests without a key. It is not the app’s per-launch CSRF system and has no gRPC/Connect surface.

### 2.2 Authentication

`[BRIDGE]` The bridge never performs an interactive login. It reads an existing refresh token from:

1. `AGY_BRIDGE_TOKEN_FILE`, if set;
2. otherwise, when `AGY_BRIDGE_TOKEN_SOURCE=keychain`, the macOS Keychain item `gemini` / `antigravity-unified` and nothing else;
3. otherwise `~/.gemini/jetski-standalone-oauth-token`;
4. otherwise `~/.gemini/gemini-credentials.json`;
5. otherwise the first `~/.gemini/accounts/*.json` with a refresh token.

It loads `$AGY_BRIDGE_HOME/oauth_client.json` (`client_id`, `client_secret`) and performs a standard refresh-token grant:

```http
POST https://oauth2.googleapis.com/token
Content-Type: application/x-www-form-urlencoded

grant_type=refresh_token
client_id=...
client_secret=...
refresh_token=...
```

`[BRIDGE]` The access token is cached in memory and in `token_cache.json` with a 120-second expiry margin. A 401 invalidates the token and project caches and retries once. A 403 is not retried; it is returned to the caller with a classified error (`tos_violation`, `license_required`, or `forbidden`).

`[BRIDGE]` The current deployed lane uses the personal token file and the user-supplied `107…` OAuth client. It is not the app’s unified `884…` token and cannot refresh that token.

### 2.3 Project selection

`[BRIDGE]` `get_project()` behavior at commit `68109fa`:

1. If `AGY_BRIDGE_PROJECT` is set, return it immediately.
2. Else use the in-memory project cache if unexpired.
3. Else use `load_code_assist.json` if its token key matches.
4. Else, on a background refresh, call `POST /v1internal:loadCodeAssist` with `{}` and cache the returned `cloudaicompanionProject`.
5. Else return the module constant `PROJECT = "aicode-consumers"`.

`[BRIDGE]` The deployed instance sets `AGY_BRIDGE_PROJECT=veta-507321`. `/health` reports `project_source: "env"`. With the env set, the bridge does not call `loadCodeAssist` at all; the background `_project_loop` returns the env value and sleeps.

`[BRIDGE]` `build_request()` puts the project in the body wrapper:

```json
{"project": "veta-507321", "requestId": "req-...", "request": {...},
 "model": "...", "userAgent": "antigravity", "requestType": "agent"}
```

`[BRIDGE]` `identity.headers()` emits `X-Goog-User-Project` only when the project is owned; it is omitted for `aicode-consumers`, which caused the earlier `403 USER_PROJECT_DENIED`.

### 2.4 Request construction

`[BRIDGE]` `build_request()` maps OpenAI chat input to a CloudCode-shaped request:

| OpenAI input | Bridge output |
|---|---|
| `messages[].role = system/developer` | `request.systemInstruction.parts[].text` (joined with blank lines) |
| `messages[].role = user` | `request.contents[].role = "user"`, parts from text/image content |
| `messages[].role = assistant` | `request.contents[].role = "model"`; text + `functionCall` parts |
| `messages[].role = tool` | `functionResponse` part under a `user` content; sanitizes `$ref`/definitions |
| `tools` | `request.tools[].functionDeclarations` via `agy_tool_schema` cleaning |
| `tool_choice` | `request.toolConfig.functionCallingConfig` (`ANY`, allowed names) |
| `temperature`, `top_p`, `stop` | `request.generationConfig.temperature`, `topP`, `stopSequences` |
| model suffix `-high` / `-xhigh` | `thinkingConfig.thinkingLevel = "HIGH"` |
| model suffix `-medium` or alias default | `thinkingLevel = "MEDIUM"` |
| other models | `thinkingLevel = "LOW"` |
| `params.session_id` | `request.sessionId`; otherwise `sess-<sha256 prefix>` |

`[BRIDGE]` `generationConfig.thinkingConfig.includeThoughts` is always `true`. The bridge deliberately does not forward a client `max_tokens` budget: flash models can spend the budget on hidden thinking and return `finishReason = MAX_TOKENS` with no text.

`[BRIDGE]` `map_messages()` also:

- merges adjacent model turns;
- preserves `thoughtSignature` on replayed `functionCall` parts;
- adds `functionCall.id` for Claude-on-Vertex tool replay;
- converts an uncalled tool result into a text observation rather than a `functionResponse`;
- handles image URLs by inlining data URLs or fetching public HTTP(S) images with SSRF guards (loopback/private/link-local/reserved/multicast rejected; redirects disabled; 12 MiB cap).

### 2.5 Transport

`[BRIDGE]` Current upstream transport:

- `http.client.HTTPSConnection(HOST, timeout=...)` — HTTP/1.1;
- keep-alive pool, up to 8 idle connections, 55 s idle TTL;
- `Connection: keep-alive`;
- gzip compression for bodies ≥ 1024 bytes unless a `Content-Encoding` header is already present;
- retry once on a reused-connection failure;
- retry once on HTTP 401 (invalidate token) and HTTP 429 (`Retry-After`, capped at 10 s);
- no retry on 403;
- streaming path always calls `/v1internal:streamGenerateContent?alt=sse`, even when the local client requested non-stream; the bridge aggregates frames into a single OpenAI response.

`[BRIDGE]` `call_upstream()` builds headers from `identity.headers()` when a `meta` dict is present:

```http
Authorization: Bearer <access_token>
User-Agent: antigravity/hub/2.40.0 (aidev_client; os_type=darwin; arch=arm64; cl=5902526466359296)
Content-Type: application/json
Accept: application/json, text/event-stream
X-Aicode-Request-Id: req_vrtx_...
X-Aicode-Prompt-Id: p-...
X-Aicode-Trajectory-Id: sess-...
X-Cloudaicompanion-Trace-Id: 0x0123456789abcdef
x-host-ide-version: 2.40.0
x-host-browser-enabled: true
```

It does **not** derive `X-Aicode-Account-Track`, `x-goog-sherlog-Link`, `X-Goog-Ext-525006001-bin`, the `X-Vertex-AI-*` / `goog-originating-*` attribution headers, or the Jetski remote-control trio. Those names are sent only with values supplied in `AGY_BRIDGE_EXTRA_HEADERS`.

### 2.6 Response mapping

`[BRIDGE]` `parse_sse_stream()` reads `data:` frames incrementally from the upstream response. `extract_from_frame()` returns text parts, thought parts, tool calls, finish reason, and usage metadata.

`[BRIDGE]` The local response is OpenAI-shaped:

- `chat.completion.chunk` deltas for streaming;
- `chat.completion` for non-streaming;
- `finish_reason` mapped from upstream `finishReason` (`MAX_TOKENS` → `length`; tool calls → `tool_calls`; otherwise `stop`);
- usage mapped to `prompt_tokens`, `completion_tokens`, `total_tokens`, `prompt_tokens_details.cached_tokens`, `completion_tokens_details.reasoning_tokens`;
- tool calls emitted as OpenAI `tool_calls` with generated `call_<hex>` ids;
- `thoughtSignature` stored in an in-memory LRU and SQLite (`signatures.db`) keyed by the generated tool-call id, so a later tool-result turn can replay the signature;
- optional `<thought>...</thought>` prefix only when `AGY_BRIDGE_THOUGHTS=1`;
- SSE keep-alive comment every 10 s;
- no continuation-token resume; a broken upstream stream becomes an error chunk or a 502.

### 2.7 Model catalog and prompt rewriting

`[BRIDGE]` The bridge has a static fallback catalog of Gemini 3.8 Flash, Claude Sonnet/Opus 5.5, Gemini 4 Argon/Hydrogen/Neon, plus aliases. At startup it starts `refresh_models()`, which calls `POST /v1internal:fetchAvailableModels` with `{"project": get_project()}` and replaces the catalog if the response has at least 3 usable model IDs. It refreshes every 6 hours.

`[BRIDGE]` A request model not in the catalog is still passed upstream (`catalog_id_allowed()` only filters the advertised list). The deployed bridge also has a `prompt_rewrites.json` hot-reload path in `run_bridge.py`; the repo core itself does not rewrite prompts.

---

## 3. Deep comparison by layer

### 3.1 Request lifecycle

| Stage | Official Antigravity | Current bridge |
|---|---|---|
| Trigger | user prompt in Hub → local `StreamModelResponse` RPC | OpenAI client → `POST /v1/chat/completions` |
| Auth acquisition | interactive OAuth code + PKCE, keychain | refresh-token grant, plaintext token file |
| Project discovery | `loadCodeAssist` at startup; dynamic tier/project | env override; optional cached `loadCodeAssist`; default `aicode-consumers` |
| Model discovery | `fetchAvailableModels` at startup | `fetchAvailableModels` at startup, static fallback |
| Upstream call | Go HTTP/2 POST to Cloud Code | Python HTTP/1.1 POST to Cloud Code |
| Stream consumption | SSE → internal steps → Hub stream | SSE → OpenAI chunks |
| Retry | mid-stream continuation tokens, backoff | 401/429 once; network retry once; no continuation |
| Local auth | per-launch CSRF + host-bridge bearer | optional API key; open loopback if unset |

### 3.2 Identity layers

| Layer | Official | Bridge | Difference |
|---|---|---|---|
| OAuth client | official `884…` unified or `107…` personal | user-supplied `107…` client file | token `azp` may match a real client, but not necessarily the app’s unified client |
| Token issuer/scopes | app sign-in scopes (`aicode` / `flexible-api`) | whatever the refresh token carries | bridge cannot request additional scopes |
| Token storage | Keychain, keyring-first | plaintext cache + token file | different compromise surface; not visible upstream |
| User-Agent | `antigravity/hub/2.40.0 … cl=5902526466359296` | same string after `bf2b9f6` | matches at header layer |
| Correlation headers | full `X-Aicode-*` family | request, prompt, trajectory only | account-track and trace missing |
| Quota header | `X-Goog-User-Project` capability | owned project only | sent for an owned project, omitted for `aicode-consumers` |
| Project | `loadCodeAssist` result, tier-driven | env `veta-507321` or cached/`aicode-consumers` | different project selection logic |
| HTTP version | Go HTTP/2 | Python HTTP/1.1 | different transport fingerprint |
| TLS fingerprint | Go `crypto/tls` | Python `ssl` | different JA3/JA4-class signature `[INF]` |
| Body | native `GenerateContentRequest` | OpenAI→Gemini translation | different schema and content |
| Startup pattern | `loadCodeAssist` + `fetchAvailableModels` | `fetchAvailableModels`; `loadCodeAssist` only without env | different call graph |
| Concurrency | app UI/harness | thread-per-request | different volume/cadence |

### 3.3 What is actually identical

- Host and generation path.
- Bearer auth scheme.
- SSE response format and usage metadata field names.
- General wrapper fields (`project`, `requestId`, `request`, `model`, `userAgent`, `requestType`).
- The app-shaped User-Agent string after the identity patch.

### 3.4 What is equivalent but not identical

- The bridge’s `requestId` and `sessionId` are correlation IDs, but their formats are generated locally (`req-<uuid hex>`, `sess-<sha256 prefix>`), not proven to match the app’s generators.
- The bridge’s `X-Aicode-Prompt-Id` is a SHA-256 prefix of the last user prompt (`p-<24 hex>`); the app’s prompt-ID algorithm is not captured.
- The bridge’s SSE parsing handles the same `data:` frames, but its downstream event model is OpenAI, not the app’s internal `StreamModelResponse`.
- The bridge’s tool-call handling preserves `thoughtSignature`, but it invents `call_<hex>` ids and stores signatures in SQLite; the app’s tool-call IDs are internal.

### 3.5 What is different in depth

1. **OAuth client identity.** The app uses the official unified client `884…` for the keychain token. The bridge can now do the same: `AGY_BRIDGE_TOKEN_SOURCE=keychain` reads that token, and the operator's `oauth_client.json` can hold the `884…` client id and secret. **Verified 2026-12-12:** the `884…` client id plus the secret embedded in the app binary refreshes the app's unified refresh token at `https://oauth2.googleapis.com/token` with `grant_type=refresh_token`; the response carries `access_token` and `expires_in: 3599` and **no new `refresh_token`**, so the stored refresh token is not rotated or consumed. The other two embedded secrets return `401 invalid_client` and the personal `107…` client returns `unauthorized_client` against that token, so only the `884…` pair works. The secret value is withheld from this repo; nothing here embeds it.
2. **Token acquisition.** The app performs an interactive PKCE flow and stores the token in Keychain. The bridge never logs in: it either reads the app's Keychain item read-only (opt-in) or a plaintext refresh-token file, then performs a refresh-token grant. The upstream sees a bearer token in both cases; the bridge still caches the access token in `token_cache.json`. On the tested account, generation after a successful refresh still returns `403` Terms-of-Service violation. That is account-level enforcement, not a client-identity failure.
3. **Transport.** The app is a Go HTTP/2 client. The bridge is Python `http.client` HTTP/1.1. TLS version/cipher selection, ALPN, header order, and connection reuse differ. This is not visible in the JSON body, but it is visible at the connection layer.
4. **Header completeness.** The bridge sends request, prompt, trajectory, `X-Cloudaicompanion-Trace-Id`, `x-host-ide-version`, and `x-host-browser-enabled`. The app also has account-track, sherlog, extension, and remote-control headers; those are emitted only when the operator supplies them in `AGY_BRIDGE_EXTRA_HEADERS`.
5. **Project semantics.** The app’s `loadCodeAssist` reports `aicode-consumers` for the consumer tier, but the app’s actual quota attribution is tier/routing-dependent. The bridge’s env project `veta-507321` is a user-owned project that returns 200 body-only; it is not the value the app’s `loadCodeAssist` returns.
6. **Body schema.** The app sends native `contents` / `systemInstruction` / `tools` / `generationConfig` fields. The bridge translates OpenAI messages and always injects a `thinkingConfig`; it does not reproduce the app’s full harness fields (`labels`, `safetySettings`, `cachedContent`, `sessionResumption`, etc.).
7. **Startup call graph.** The app calls `loadCodeAssist` and `fetchAvailableModels` at startup and uses `jetski-webchannel` for remote control. The bridge with `AGY_BRIDGE_PROJECT` set calls only `fetchAvailableModels`; it never calls `loadCodeAssist` and never uses Jetski.
8. **Local API.** The app’s local API is CSRF-gated and gRPC/Connect; the bridge is an OpenAI-compatible HTTP server with an optional static bearer key. The local API is not upstream traffic, but it changes the trust boundary.
9. **Streaming semantics.** The app can resume a broken stream with continuation tokens. The bridge cannot; it converts an interruption into an error.
10. **Behavioral volume.** The app is one interactive session; the bridge is a thread-per-request server that can be driven by any local client. Concurrency and cadence are not constrained by the app UI.

### 3.6 What remains unknown

- Exact upstream header set per app request; no TLS packet capture.
- Exact app JSON body and whether `X-Goog-User-Project` is always sent.
- Exact User-Agent punctuation on the wire (inferred from flags/strings).
- App’s request-ID / prompt-ID algorithms.
- Whether the backend cross-checks OAuth client ID against User-Agent, or uses only one of them.
- TLS/JA3/JA4 fingerprints of the app vs the bridge.
- Whether the app uses HTTP/2 in all network conditions (proxy, VPN, corporate TLS inspection).
- Whether `fetchAvailableModels` and `loadCodeAssist` calls are weighted in enforcement.
- Whether the `veta-507321` project is valid for every account/tier, or only the tested personal token.

---

## 4. Observed behavior

`[OBS]` Before the project/header fix, the bridge sent `X-Goog-User-Project: aicode-consumers` and received:

```text
403 PERMISSION_DENIED
USER_PROJECT_DENIED
Caller does not have required permission to use project aicode-consumers
```

`[OBS]` With an owned project in the body and no `X-Goog-User-Project`, the live bridge returned:

| Probe | Result |
|---|---|
| `gemini-2.5-flash` | HTTP 200, `LIVE_OK` |
| `gemini-2.5-flash` streaming | HTTP 200, `LIVE_STREAM_OK` |
| `claude-sonnet-5-5` | HTTP 200, `LIVE_CLAUDE_OK` |
| `gemini-4-hydrogen-low` | HTTP 429, personal weekly quota exhausted |

`[OBS]` The deployed `/health` reported `project: veta-507321`, `project_source: env`, and the app-shaped UA.

`[OBS]` The app lane itself showed TOS enforcement in its own log at multiple timestamps, including after successful logins. The bridge lane and the app lane are not the same enforcement path: the app uses the `884…` unified token and the app’s own `loadCodeAssist`; the bridge uses the personal `107…` token and an owned project.

`[OBS]` The vetafleet account was TOS-blocked after the app-shaped identity work. That is a data point that the header/UA mimicry did not prevent enforcement on that account. It does not prove which signal triggered it.

---

## 5. Evidence ledger

| Claim | Evidence | Confidence |
|---|---|---|
| App spawns Go language server; LS owns auth and model calls | Electron `dist/main.js`, `dist/languageServer.js`; process inspection | High |
| App sign-in is OAuth code + PKCE S256 + loopback | `dist/remote/signInUrls.js`; live log | High |
| App token is in Keychain under `gemini` / `antigravity-unified` | Keychain metadata; decoded JSON shape (values redacted) | High |
| App model calls go to `daily-cloudcode-pa…/v1internal:streamGenerateContent?alt=sse` | live `language_server.log` | High |
| App calls `loadCodeAssist` and `fetchAvailableModels` | live log counts | High |
| App sends SSE and consumes `usageMetadata` | binary strings; live log | High |
| App has `X-Aicode-*` / trace headers | binary strings | High for presence; per-request use inferred |
| App UA is `antigravity/<version>` | Electron flags + binary format string | Medium (exact punctuation unobserved) |
| Bridge uses refresh-token grant | `agy_bridge.py` `get_access_token()` | High |
| Bridge uses Python HTTP/1.1 | `http.client.HTTPSConnection` | High |
| Bridge sends only request/prompt/trajectory headers | `identity.headers()` | High |
| Bridge omits `X-Goog-User-Project` | `identity.headers()` after `68109fa` | High |
| Bridge uses `veta-507321` when env set | `get_project()`; live `/health` | High |
| Body-only owned project returns 200 | live probes | High |
| Vetafleet TOS-blocked after identity work | user report; app log shows TOS enforcement | Medium (causal signal not isolated) |

---

## 6. Field map: OpenAI → bridge → CloudCode

| OpenAI field | Bridge transform | CloudCode field |
|---|---|---|
| `messages[].role=system/developer` | join text | `request.systemInstruction.parts[].text` |
| `messages[].role=user` | text/image parts | `request.contents[].parts[]` |
| `messages[].role=assistant` | text + `functionCall` | `request.contents[].role=model` |
| `messages[].role=tool` | `functionResponse` | `request.contents[].parts[].functionResponse` |
| `tools` | clean/convert schema | `request.tools[].functionDeclarations` |
| `tool_choice` | mode/name | `request.toolConfig.functionCallingConfig` |
| `temperature` | float | `request.generationConfig.temperature` |
| `top_p` | float | `request.generationConfig.topP` |
| `stop` | string/list | `request.generationConfig.stopSequences` |
| `max_tokens` | dropped | none |
| `stream` | local only | upstream always SSE |
| `user` | hash into session ID | `request.sessionId` |
| `model` | alias map | wrapper `model` |

---

## 7. Wire-shape examples

### 7.1 Official app (inferred from code/strings)

```http
POST /v1internal:streamGenerateContent?alt=sse HTTP/2
Host: daily-cloudcode-pa.googleapis.com
Authorization: Bearer <redacted>
Content-Type: application/json
Accept: application/json, text/event-stream
User-Agent: antigravity/hub/2.40.0 (aidev_client; os_type=darwin; arch=arm64; cl=5902526466359296)
X-Aicode-Request-Id: <request id>
X-Aicode-Prompt-Id: <prompt id>
X-Aicode-Trajectory-Id: <trajectory id>
X-Aicode-Account-Track: <track>
X-Goog-User-Project: <project>
X-Cloudaicompanion-Trace-Id: <trace>
```

Body shape: `GenerateContentRequest` with `contents`, `systemInstruction`, `tools`, `generationConfig`, `model`, `sessionId`, `labels`, and optional `safetySettings`, `cachedContent`, `sessionResumption`.

### 7.2 Current bridge (code-derived)

```http
POST /v1internal:streamGenerateContent?alt=sse HTTP/1.1
Host: daily-cloudcode-pa.googleapis.com
Authorization: Bearer <redacted>
Content-Type: application/json
Accept: application/json, text/event-stream
User-Agent: antigravity/hub/2.40.0 (aidev_client; os_type=darwin; arch=arm64; cl=5902526466359296)
X-Aicode-Request-Id: req-<uuid hex>
X-Aicode-Prompt-Id: p-<sha256 prefix>
X-Aicode-Trajectory-Id: sess-<sha256 prefix>
Connection: keep-alive
Content-Encoding: gzip   # when body >= 1024 bytes
```

Body:

```json
{
  "project": "veta-507321",
  "requestId": "req-...",
  "request": {
    "contents": [{"role": "user", "parts": [{"text": "..."}]}],
    "systemInstruction": {"role": "user", "parts": [{"text": "..."}]},
    "generationConfig": {
      "thinkingConfig": {"includeThoughts": true, "thinkingLevel": "LOW"}
    },
    "sessionId": "sess-..."
  },
  "model": "gemini-3.8-flash-low",
  "userAgent": "antigravity",
  "requestType": "agent"
}
```

---

## 8. Practical reading of the difference

The bridge reproduces:

- the endpoint,
- the auth scheme,
- the SSE response contract,
- the app-shaped UA,
- a subset of the correlation headers.

It does not reproduce:

- the official OAuth client / token provenance,
- the Keychain-backed token lifecycle,
- HTTP/2 and the Go TLS fingerprint,
- the full `X-Aicode-*` / trace header set,
- the native `GenerateContentRequest` body and harness fields,
- the app’s `loadCodeAssist` startup behavior when `AGY_BRIDGE_PROJECT` is set,
- continuation-token retry semantics,
- the app’s local CSRF/gRPC control plane,
- the app’s volume and concurrency profile.

That is the depth of the gap: the bridge is close enough to work, and far enough to be distinguishable by anything that looks past the URL and the UA.

---

## 9. Source references

- `/Users/aayan/Documents/Antigravity_Endpoint_Auth_Report.md` — full app RE report (sections 1–7 and evidence ledger).
- `~/.hermes/cache/scratch/agy/verify/rea-app-token-findings.md` — keychain/token/project findings and the working project fix.
- `~/code/agy-direct/agy_bridge.py` — current bridge: project selection L86–123; catalog L134–165; auth L321–431; SSE/transport L433–726; mapping/build L839–992; local API L1041–1104; streaming/output L1234–1349.
- `~/code/agy-direct/identity.py` — UA L18–29; headers L41–55; project cache L74–110.
- `~/code/agy-direct/tests/test_identity.py`, `tests/test_bridge.py` — 80 tests passing at commit `68109fa`.
- `/Applications/Antigravity.app/Contents/Resources/app.asar` — Electron shell and sign-in code.
- `/Applications/Antigravity.app/Contents/Resources/bin/language_server` — Go binary strings for OAuth, headers, SSE, and token storage.
- `~/Library/Logs/Antigravity/language_server.log` — live endpoint, sign-in, TOS, and response-ID observations.

---

*Prepared 2026-12-11 from the existing RE report, current bridge source, and live probes. Header/body details not captured on the wire are marked `[INF]`; no secrets are included.*
