# Live capture — what the app actually sends (2026-12-12)

Everything below is read off real requests, not inferred from the binary. This
supersedes any earlier guess about the request body.

## Method

1. `mitmdump` on `127.0.0.1:8888` with `agy_capture_addon.py`, which records
   header names/values and body key paths, redacts `authorization` / `cookie` /
   `x-goog-api-key` to a length marker, and keeps short scalar values.
2. mitmproxy's root added to the login keychain, `HTTPS_PROXY` set through
   `launchctl` so GUI children inherit it, app restarted.
3. Trust removed and the env unset immediately afterwards; verified by having Go
   connect through the proxy and fail with `x509: certificate is not trusted`.

Both clients honour the proxy: the Electron side and the Go language server.

## Request line and headers — a generation call

```
POST /v1internal:streamGenerateContent?alt=sse HTTP/1.1
Host: daily-cloudcode-pa.googleapis.com
User-Agent: antigravity/hub/2.40.0 (aidev_client; os_type=darwin; arch=arm64; cl=1042482837)
Content-Type: application/json
Authorization: Bearer <281 chars>
X-Aicode-Account-Track: consumer
Accept-Encoding: gzip
```

Seven headers including `Host` and `Content-Length`. **There is no
`Request_id` header** — that id lives in the body (below). `Connection` is
hop-by-hop and stripped by the proxy view, so its presence cannot be judged here.

Transport is HTTP/1.1 with `?alt=sse`, not HTTP/2.

## Body shape — real values

```json
{
  "model": "gemini-4-neon-medium",
  "project": "aicode-consumers",
  "requestId": "agent/<cascade_id>/<epoch_ms>/<trajectory_id>/<step>",
  "requestType": "agent",
  "userAgent": "antigravity",
  "request": {
    "contents": [...],
    "systemInstruction": {...},
    "tools": [{"functionDeclarations": [ ... 18 entries ... ]}],
    "sessionId": "1726202844035012534",
    "generationConfig": {
      "maxOutputTokens": 262144,
      "thinkingConfig": {"includeThoughts": true, "thinkingLevel": "MEDIUM"}
    },
    "labels": {
      "cascade_id": "5b4d4285-b0fa-4992-a07b-816ad7b3bf8d",
      "root_cascade_id": "5b4d4285-b0fa-4992-a07b-816ad7b3bf8d",
      "trajectory_id": "c613578a-6cb4-48f4-8b5a-62bb32e79440",
      "trajectory_source": "CORTEX_TRAJECTORY_SOURCE_CASCADE_CLIENT",
      "request_id": "c613578a-6cb4-48f4-8b5a-62bb32e79440-86",
      "last_execution_id": "7356822d-08cb-42f6-94b7-e71d17ce0b5d",
      "last_step_index": 198,
      "model_enum": "MODEL_PLACEHOLDER_M533",
      "inbound_edges": "<2.2 KB string>",
      "used_claude": true,
      "used_claude_conservative": true,
      "used_non_gemini_model": true
    }
  }
}
```

Concrete reading of the ids:

- `requestId` = `agent/` + cascade id + `/` + epoch milliseconds + `/` +
  trajectory id + `/` + step number (97 chars in the sample).
- `labels.request_id` = trajectory id + `-` + a per-request counter (85, then 86
  on the next request).
- `sessionId` = **fnv1a64(cascade_id)** rendered as a signed decimal. Checked:
  fnv1a64(`5b4d4285-…b3bf8d`) = `1726202844035012534`, exactly the captured value.
  The bridge's rule is therefore correct, and the hash input is the cascade id.
- `last_step_index` and the trailing `/199` of `requestId` differ by one because
  they are sampled at different points of the same turn.

## Deltas against the bridge — as of the commit that applied them

All six rows below are implemented in the bridge; the table records the diff that
was closed rather than a to-do list.

| # | App | Bridge today | Action |
|---|---|---|---|
| 1 | no `Request_id` header | sends `Request_id` | remove the header |
| 2 | `request.labels` with 12 keys | absent | add |
| 3 | `generationConfig.maxOutputTokens = 262144` | unknown/absent | set |
| 4 | `generationConfig.thinkingConfig = {includeThoughts: true, thinkingLevel: "MEDIUM"}` | absent | add |
| 5 | `requestId` = `agent/<cascade>/<ms>/<trajectory>/<step>` | conv/uuid | rewrite |
| 6 | `project` = `aicode-consumers` | same | keep |
| 7 | HTTP/1.1 + `alt=sse` | `auto` prefers h2 | prefer 1.1 |

Residual differences after the change, and why:

- `labels.used_claude*` and `used_non_gemini_model` are per-request here, while
  the app sets them from the whole conversation's history — a conversation that
  never touched Claude differs. Deriving them from history would need per-cascade
  state the bridge does not keep.
- `labels.inbound_edges` is `"[]"`: the app sends the conversation's edge list.
- `model_enum` exists only for the model the capture showed; other models omit it
  rather than borrowing another model's enum.
- `last_step_index` counts this process's requests for the conversation, so it
  starts at 1 instead of continuing the app's numbering.

Not captured, still open: values of `inbound_edges` (2.2 KB of graph state) and
the 18 tool declarations, which are agent-session state rather than protocol.

## 2.42.0 parity update (read-only binary evidence)

- Installed app plist: `CFBundleShortVersionString` and `CFBundleVersion` are both
  `2.42.0`.
- `Contents/Resources/bin/language_server` build metadata names `changelist
  1047352452 with baseline 1046641005` (`//depot/branches/antigravity_web_release_branch/1046641005.1`).
  The literal `1047352452` occurs 5x in the binary (same count the 2.40.0 token
  `1042482837` had); `1042482837` occurs 0x. The `cl=%d` format string is still
  present. `identity.py` defaults are now `2.42.0` / `1047352452`.
- `Contents/Resources/app.asar` contains `1045654436` only in a `computeriface`
  comment; it is not the hub UA token.
- `"gemini-helium"` was added to `CATALOG_PREFIXES` to match the live bridge.
- Capture gap: no live MITM capture of a 2.42.0 request was performed. The
  `cl=1047352452` value is taken from binary build metadata, not observed on the
  wire.


## 2.43.1 parity update (read-only binary evidence)

- Installed app plist: `CFBundleShortVersionString` and `CFBundleVersion` are both
  `2.43.1` (bundle dated 2026-12-23).
- `Contents/Resources/bin/language_server` build metadata names `changelist
  1051944599 with baseline 1049832763` (`//depot/branches/antigravity_web_release_branch/1049832763.1`).
  The literal `1051944599` occurs 5x in the binary (same count pattern as 2.40.0 and
  2.42.0); both earlier tokens `1047352452` and `1042482837` occur 0x. `cl=%d`
  is still present. `identity.py` defaults are now `2.43.1` / `1051944599`.
- The request path string `/v1internal:streamGenerateContent` is still present.
- Capture gap: no live MITM capture of a 2.43.1 request was performed. The
  `cl=1051944599` value is taken from binary build metadata, not observed on the
  wire.

## 2.43.1 gap analysis

Closed in this change, from the public protocol reference, without replacing
what the 2.40 capture already proved (sessionId stays signed fnv1a64 of the
cascade id; labels still carry trajectory_source and inbound_edges; header set
and transport are unchanged):

- Catalog metadata: `fetchAvailableModels` now keeps each model's `model` enum,
  `maxOutputTokens` and `modelProvider`, plus top-level `mqueryModelIds`.
  `build_request` uses them, and falls back to the static enum and the 262144
  Gemini cap when the catalog has no row.
- Turn counters from the message list: `labels.request_id` uses the assistant
  count N, `last_step_index` is S-1, `last_execution_id` is the previous user
  request's execution id and is omitted when E is 0, and the body `requestId`
  last segment is S.
- The last plain-text user turn is wrapped in `<USER_REQUEST>` plus
  `<ADDITIONAL_METADATA>` with the local time. Images and tool results are not.
- App presence: `companion.py`, started from `run_bridge.py`, sends the startup
  sequence (prod and daily `loadCodeAssist`, userinfo, fetchUserInfo,
  fetchAdminControls, quota, listExperiments, cascadeNuxes, fetchConfig) and
  then polls nux / userinfo / experiments. A new conversation id fires
  `writeTrajectoryAcls` without blocking generation. HTTP 403 TOS_VIOLATION
  stops the loop.
- Title checkpoint: the first turn of a new conversation also POSTs
  `streamGenerateContent` with `requestType: checkpoint` (mquery model, unwrapped
  first user text and inline images, fixed title instruction). The SSE body is
  discarded. No model id, or no text and no image, skips it.
- Clearcut: `clearcut.py` queues a short startup batch after init and
  `conversation_new` per new conversation, then POSTs a protobuf `LogRequest`
  (source 2747) to `https://play.googleapis.com/log` over HTTP/2 every 5s.
  2xx and ordinary 4xx drop the batch; connection errors, 408, 429 and 5xx keep it.

- JSON spacing: upstream bodies go through `identity.space_json` when the build
  changelist is odd (1051944599), matching protojson's structural-comma space.
- System prompt: `app_prompt.py` carries the official 2.39.0 `identity` section
  by default (`AGY_BRIDGE_APP_PROMPT=off|identity|medium`; medium adds
  `guidelines` and `communication_style`), prefixed ahead of the caller's system
  prompt. Source text: `docs/re/official-prompt-2.39.0.txt`. The first user turn
  also gets the `<USER_SETTINGS_CHANGE>` block with the catalog display name.
- Transport: the Go sidecar now clones `http.DefaultTransport` (90s idle, 100
  idle per host), uses the app dialer (30s dial, keepalive idle 30s / interval
  5s / count 3, Linux TCP_USER_TIMEOUT 45s), disables h2 via empty `TLSNextProto`
  and ALPN `http/1.1`. ClientHello bytes are unchanged (verified against the
  previous sidecar capture), and the 32KB read buffer already matched.

- PKCE login: `oauth_pkce.py --login [--out PATH]` (loopback S256, client from
  `oauth_client.json`, token in the app's envelope shape, `--code` for headless
  paste). Default output is `~/.gemini/accounts/pkce.json`, separate from the
  active account file.
- Installed version: `identity.refresh_installed_version()` reads the app plist
  and the `language_server` changelist at bridge start and caches it in
  `state/app_version.json`; UA/spacing follow the cache unless env overrides.
- Device profile: `device.py` persists os/arch/user/app_data_dir/timezone/
  installation_id in `state/device.json`.
- Clearcut completeness: field 36 experiment config from listExperiments /
  fetchConfig, common extras (subclientType, ideVersion, ideName, os,
  installation_id x2), client_event_time_ms, summary_store_reconcile and lock
  events, unique startup connection fields.
- Session timing: new-conversation event set (conversation_new,
  AGENT_MANAGER_NEW_WORKSPACE_CONVERSATION, PROJECT_RESOURCES_FINALIZED,
  CASCADE_CONVERSATION_STARTED, conversation_load_completed first time,
  conversation_title_generation) plus send events 245-255ms later
  (model_changed on switch, SEND_USER_CASCADE_MESSAGE_LATENCY,
  CASCADE_MESSAGE_SENT).

Still open:

- official tool schemas
- per-turn session event details (hook/execution token payloads, code-2 templates)
- TOS is account-level policy, not request shape
- the public 2.34 clone sends `streamGenerateContent` chunked; our 2.40 live
  capture saw Content-Length, so we keep Content-Length

