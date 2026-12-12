# CCPA request headers — definitive write-site table

Static analysis only. Binary: `/Applications/Antigravity.app/Contents/Resources/bin/language_server`, scratch copy at
`/Users/aayan/.hermes/cache/scratch/agy-re/sym/ls_patched` (`__lrodata_gopcln` renamed `__gopclntab` on the copy only).
Symbols: `sym/syms.json` (GoReSym, 198,929 UserFunctions + 13,603 StdFunctions), disassembly via
`lsdis.py` (lldb, ADRP+ADD annotated). No app launch, no network, no instrumentation. Addresses are unslid Mach-O VAs.

Notation: `@0x…` is a rodata literal address, `len` is the exact length from the adjacent register setup.

---

## 0. Where the headers are actually written (call chain, proven)

`generateContentFromCCPA` **0x101d33ae0** and `openCCPAContinuationStream` **0x101d33410** do **no** header work
themselves. Both immediately build `(*ccpaHTTPTransport)` via `newCCPAHTTPTransport` **0x101d32070** (calls at
0x101d33b04 and 0x101d33448) and hand off to `(*ccpaHTTPTransport).Unary` **0x101d32520** /
`.Stream` **0x101d32280**, which delegate to `ccpahttp.(*Transport).Unary` **0x10166fdd0** /
`.Stream` **0x10166f7d0** (calls at 0x101d3262c and 0x101d3238c). Every HTTP request on this path is built by one
function:

**`ccpahttp.(*Transport).newPostRequest` 0x101671240**, which in order:
1. `http.NewRequestWithContext(ctx, "POST", url, body)` — call 0x101671370
2. writes `Content-Type` (0x1016713dc)
3. writes `User-Agent` from the transport's UA field, skipped when empty (0x101671414 `ldp x4,x5,[x3,#0x30]` /
   `cbz x5, 0x1016714dc`, write 0x1016714a4)
4. copies the transport-level header map (5th loop, 0x1016714dc–0x1016716dc)
5. copies the **per-request** header map, `map[string]string` (loop 0x1016716e0–0x1016717d8)
6. calls the transport's header hook `[t+0x58]` at **0x1016717f8** — that hook is
   `newCCPAHTTPTransport.func3` **0x101d80ed0**, whose first instruction sequence calls
   `(*CodeAssistClient).setHeaders` **0x101d38ef0** (call at **0x101d80ef4**).

`newCCPAHTTPTransport` passes that hook to `ccpahttp.New` at 0x101d321e0 (func3 built at 0x101d32178).
`ccpahttp.New` stores it in the transport at `+0x58` (0x10166f57c) and takes the UA string at `+0x30/+0x38`
(0x10166f534). `newCCPAHTTPTransport` passes all-empty transport fields (zeroed stack struct 0x101d320ac–0x101d320c8),
so the transport UA is empty and the UA on the wire comes from `setHeaders`, not from the transport.

Consequence: `setHeaders` runs on **every** CCPA request (unary and streaming). Any header it writes is a CCPA header.

`setHeaders` itself writes exactly three things (0x101d38ef0–0x101d3921c):
* `User-Agent` — key @0x103a1dc89 len 0xa (0x101d38f54), value from `(*CodeAssistClient).userAgent` **0x101d382e0**
  (call 0x101d38f34), mapassign 0x101d38fc0. **Unconditional.**
* `X-Goog-Request-Reason` — key @0x103b03c91 len 0x15 (0x101d39068), mapassign **0x101d390d4**.
  Emitted only when the request-reason getter returns a non-empty string: itab call at 0x101d39024, type assert
  0x101d39030 (`cmp x0,0x109351400`), `cbz x3, 0x101d39108` at 0x101d39048.
* `Content-Type: application/json` — key @0x103a513d5 len 0xc (0x101d3913c), value "application/json"
  @0x103aaa119 len 0x10 (0x101d39168), mapassign **0x101d3918c**. Gated on `req.Method == "POST"`:
  `cmp x3,#0x4` at 0x101d39110 then 4-byte compare against 0x54534f50 ("POST") at 0x101d39124.
  On this path the method is always POST (newPostRequest hard-codes it, 0x101671350), so it always fires.
* then calls the auth provider's `SetHTTPHeaders(req)` through itab slot `+0x90` at **0x101d391d0**, and finally
  `maybeOverrideQuotaProject` when `isConsumerAICodeRequestURL` is true (0x101d391dc, 0x101d39210).

`(*AntigravityHubAuthProvider).SetHTTPHeaders` **0x101d12360** writes no header key itself: it resolves the auth mode
(0x101d123fc), builds three getter closures (func1/2/3 at 0x101d7dd10 / 0x101d7dcd0 / 0x101d7dcc0) and calls
`setAccountTrackAndQuotaProjectHeaders` at **0x101d12584**. That function writes `X-Aicode-Account-Track` (0x101d1269c /
0x101d1275c) and `X-Goog-User-Project` (0x101d12a30); details in `docs/re/header-values-2.md`.

`Authorization` is not written by `setHeaders` at all. It is attached at transport level by
`codeassistclient.(*oauthTransport).RoundTrip` **0x101d06b10**: it clones the request (call 0x101d06c14) and calls
`oauth2.(*Token).SetAuthHeader` at **0x101d06c24**, which sets the standard `Authorization: Bearer <token>` header
(key literal `Authorization` @0x103a69776; value built inside oauth2). That transport is the HTTP client the CCPA
transport uses: `newCCPAHTTPTransport.func2` obtains it via `acquireHTTPClientWithAuthEpoch` (call 0x101d80fe4) and
`wrapInferenceHTTPClient` (call 0x101d8102c), and `ccpahttp.(*Transport).clientForCall` **0x101671890** is what
`newPostRequest`'s `http.(*Client).do` uses (0x10166ffe4).

---

## 1. Every header name written on the plain CCPA consumer path

| # | Header | Literal address (len) | Writer function | Write address | Condition |
|---|---|---|---|---|---|
| 1 | `User-Agent` | @0x103a1dc89 (10) | `(*CodeAssistClient).setHeaders` 0x101d38ef0 | 0x101d38fc0 | **unconditional** |
| 2 | `Content-Type: application/json` | key @0x103a513d5 (12), value @0x103aaa119 (16) | `ccpahttp.(*Transport).newPostRequest` 0x101671240 | 0x1016713dc | **unconditional** (request always POST) |
| 3 | `Content-Type: application/json` (second write, same value) | key @0x103a513d5, value @0x103aaa119 | `(*CodeAssistClient).setHeaders` 0x101d38ef0 | 0x101d3918c | branch: `req.Method == "POST"` (0x101d39110–0x101d39128); always true here |
| 4 | `Authorization` | key @0x103a69776 (13) | `codeassistclient.(*oauthTransport).RoundTrip` 0x101d06b10 → `oauth2.(*Token).SetAuthHeader` | 0x101d06c24 | **unconditional** when a token source exists; value `Bearer <token>`. Skipped only when the token source returns no token (error path at 0x101d06d88) |
| 5 | `X-Aicode-Account-Track` | @0x103b13e87 (22) | `codeassistclient.setAccountTrackAndQuotaProjectHeaders` 0x101d125b0 | 0x101d1269c and 0x101d1275c | branch: `len(accountTrack) != 0` (`cbz x2,0x101d12798` at 0x101d125d8); value is `consumer`/`business` (or the ctx entitlement-scope name) |
| 6 | `X-Goog-User-Project` | @0x103ae1eab (19) | same function 0x101d125b0 | 0x101d12a30 | branch: `isCloudCodePAHost` (0x101d1293c) **and** `isConsumerAICodeRequestURL` (0x101d12954) **and** a non-empty project from the closure (0x101d129a4 `cbz x1`) |
| 7 | *passthrough*: every key of the per-request header map | keys are runtime strings, not a fixed literal | `ccpahttp.(*Transport).newPostRequest` 0x101671240 (loop) | 0x1016717a8 (`mapassign_faststr`) | branch: key present in the map produced from the turn metadata. See §1a |

That is **6 fixed header names plus one passthrough channel** — the complete fixed set written on this path.

### 1a. The passthrough channel (and what feeds it)

`ccpa.buildRequest` **0x101656140** copies the turn's metadata `map[string]string` verbatim into the CCPA request's
own header map (loop: `mapIterNext` 0x101657620, `mapassign_faststr` **0x10165764c**), then, if `request_id` is
absent (`mapaccess2_faststr` 0x101657698), looks up the metadata key `X-Aicode-Request-Id` @0x103ae1f43 len 0x13
(mapaccess1 at **0x1016576b8**) and stores its value under the key `request_id` @0x103a1e02b len 0xa (mapassign
**0x1016576e4**).

That map is the one `newPostRequest` emits at step 5 above: `ccpahttp.MarshalRequest` **0x10166d300** marshals only the
inner `v1internal.GenerateContentRequest` (type 0x10a07c3d0 at 0x10166d3dc), never the wrapper, so the wrapper's header
map cannot travel in the body — it is HTTP headers only.

Metadata keys the language server itself produces (`utils.GetModelRequestCustomMetadata` **0x1015b8db0**):
`trajectory_id` @0x103a697de, `request_id` @0x103a1e02b, `used_claude` @0x103a38924,
`used_claude_conservative` @0x103b3b72f, `used_non_gemini_model` @0x103b056d1, `last_step_index` @0x103a968a0,
`model_enum` @0x103a1dfe5, `last_execution_id` @0x103abe176, `cascade_id` @0x103a1dc2f,
`trajectory_source` @0x103abf155, `root_cascade_id` @0x103a968af, `parent_cascade_id` @0x103abe187,
`subagent_type` @0x103a6a8c7 (`mapassign_faststr` sites 0x1015b918c … 0x1015b9868).
Whether any of these appear as HTTP headers on a given turn is decided entirely by what the host put in that map;
the language server adds nothing to it on the consumer path.

---

## 2. Literals

### User-Agent

Built by `(*CodeAssistClient).userAgent` **0x101d382e0**. Product name defaults to `antigravity`
@0x103a37a25 len 0xb (0x101d383d4); version from the process global at 0x10c5b2810 (0x101d38404) and its
neighbours (0x10c5a85f8, 0x10c5b2820/0x10c5b2830).

Format strings (all `fmt.Sprintf`, calls 0x101d388c0, 0x101d3891c, 0x101d389d0, 0x101d38a48, 0x101d38b40,
0x101d38c1c, 0x101d38cf0, 0x101d38e28, 0x101d38ea8):

| Format | Address | Len |
|---|---|---|
| `%s/%s (%s)` | @0x103a1e0a3 | 9 |
| `%s/%s/%s (%s)` | @0x103a69c97 | 12 |
| `%s/%s` | @0x1039b88e1 | 5 |
| `; ` (join separator, `strings.Join` 0x101d38d88) | @0x1039a5f4e | 2 |

Optional `key=value` parts appended inside the parentheses: `os_type=%s` @0x103a1e08f, `arch=%s` @0x1039d7a7b,
`auth_method=%s` @0x103a80d22, `purpose=%s` @0x103a1e099, `host_path=%s` @0x103a518e5,
`proxy_client=%s` @0x103a95cd9, `datacollection_opt_in=false` @0x103b6167a, `cl=%d` @0x1039b8ac1.
So the header is `antigravity/<version> (<parts joined by "; ">)`; the parts are environment/auth dependent, not a
single fixed string.

### Accept

**No Accept value is written anywhere on the CCPA path.** The two SSE Accept literals in the binary belong to other
packages, not to CCPA:

| Literal | Address | Only referencing function |
|---|---|---|
| `application/json, text/event-stream` | @0x103bb4fa3 | `mcp.(*streamableClientConn).Write.func1` 0x1020545b8 |
| `application/json;q=1, text/event-stream;q=0` | @0x103beed2e | `interactions.(*Interactions).createOnce` 0x1011e118c, `.Get` 0x1011e4ad8 |
| `text/event-stream` | @0x103abfdd1 / @0x103beed44 | interactions / mcp only |

No `Accept` key appears in `setHeaders`, `newPostRequest`, `ccpa.buildRequest`, or the CCPA transport maps.

---

## 3. Accept-Encoding

**Not set by the app. It is left to `net/http`.** Evidence:
1. `newPostRequest` writes exactly Content-Type, User-Agent and the two maps (§0); no `Accept-Encoding` literal is
   referenced in `ccpahttp` or in the CCPA half of `codeassistclient`.
2. The only `Accept-Encoding` write on the machine is inside `net/http`'s transport (`http.(*Transport)` round trip),
   which adds `gzip` when the header is absent — measured on this machine in `docs/re/transport.md` §5 and
   `docs/re/sidecar.md` ("`accept-encoding` value `gzip`", "always appended last").
So the wire value is `Accept-Encoding: gzip`, produced by `net/http`, not by a `Header.Set` call in the app.

---

## 4. Content-Type and the streaming/unary split

* `Content-Type: application/json` **is** set, and it is written twice with the same value and **no charset**:
  unconditionally by `newPostRequest` (0x1016713dc) and again by `setHeaders` under the `Method == "POST"` branch
  (0x101d3918c). Value literal `application/json` @0x103aaa119, len 16. There is no `charset=` variant anywhere on
  this path.
* No `Accept` is set for **either** unary or streaming calls. `ccpaHTTPTransport.Unary` (0x101d32520) and `.Stream`
  (0x101d32280) run the identical request builder and the identical `setHeaders` hook; the only difference is
  `ccpahttp.(*Transport).Unary` vs `.Stream` (0x10166fdd0 vs 0x10166f7d0). The SSE-ness of the response is handled by
  reading the body/`sseReceiver`, not by an Accept header.

---

## 5. Named headers that are NOT written here

| Header | Status on CCPA path | Evidence |
|---|---|---|
| `X-Aicode-Trajectory-Id` | **NOT written** | literal @0x103b13f0b; complete xref list: `utils.GetModelRequestCustomMetadata` 0x1015b98d8, `utils.carriedInboundEdges` 0x1015b9fb0, `(*baicodeConverter).ToRequestPayload` 0x101d3f47c **and** 0x101d3f670, `(*aicodeConverter).ToRequestPayload` 0x101d3fb8c, `convertToVertexV1` 0x101d760c0. No reference in `ccpa.*`, `ccpahttp.*`, `setHeaders` or the CCPA transport. |
| `X-Aicode-Request-Id` | not originated; only forwarded if the host put it in the turn metadata | literal @0x103ae1f43; the only CCPA-side use is `ccpa.buildRequest` 0x1016576b8, which *reads* it from metadata and mirrors it to `request_id`. The only *writes* are `(*baicodeConverter).ToRequestPayload` 0x101d3f618 and `(*CodeAssistClient).startBAICAttempt` 0x101d14cc4 — BAIC. |
| `X-Aicode-Prompt-Id` | **NOT written** | literal @0x103ad0343; writers `(*baicodeConverter).ToRequestPayload` 0x101d3f5c0, `startBAICAttempt` 0x101d14d84, `NewStandaloneAuthProvider` 0x101d08178. No CCPA reference. |
| `X-Cloudaicompanion-Trace-Id` | **NOT written — response-only** | literal @0x103b63b9a; all references are reads: `ccpahttp.httpErrorFromResponse` 0x10166e148, `ccpahttp.(*sseReceiver).Recv` 0x10166ee54 (`textproto.MIMEHeader.Get` on the response), and `ccpa.mediaContentToPart` 0x101664770/0x1016647a8 (string-blob neighbour, not a header write). Lowercase `x-cloudaicompanion-trace-id` @0x103b615f3 is likewise read-only/logging across ~20 call sites. |
| `X-Goog-Sherlog-Link` | **NOT written** | only three refs, all response reads (0x10165465c, 0x10166e128, 0x10166ee34) — see `docs/re/gates.md` §4. |
| `X-Vertex-AI-Labels` | **NOT written** | writer `addVertexAILabelsHeader` 0x101d76738; only called from Vertex legs. |
| `X-Vertex-AI-LLM-Shared-Request-Type` | **NOT written** | writer `addServiceTierHeader` 0x101d747c0; Vertex legs only. |
| `X-Goog-Ext-525006001-bin` | **NOT written** | writer 0x101d76be0 (`addInternalVertexMetadataHeader`), Vertex legs only. |
| `x-host-ide-version` | **NOT written** (inbound gRPC header only) | literal @0x103ad08d1; refs are `interceptor.contextWithIdentityFromHeader` 0x101dcd6c8 and the generated gRPC server handlers (`language_server_go_proto_connect.NewLanguageServerServiceHandler` 0x101df2f1c, `..._grpc.*GetInputCompletion`). |
| `x-host-browser-enabled` | **NOT written** (inbound gRPC header only) | literal @0x103b14383; refs at 0x101dcd7c8 and the same generated handlers (0x101dda05c). |
| `X-Jetski-*` | **NOT written** | written only by `remotecontrol.newProxiedHTTPRequest` (0x102e159b8, 0x102e15a58, 0x102e15af4) — see `gates.md` §3c. |

---

## 6. Direct answer: does the app send `X-Aicode-Trajectory-Id` on the CCPA path?

**No.** On the CCPA path the language server never writes `X-Aicode-Trajectory-Id`. The only writers of that literal
(@0x103b13f0b) are the BAIC and plain-AICode converters (`0x101d3f47c`, `0x101d3f670`, `0x101d3fb8c`) and the Vertex
converter `convertToVertexV1` (0x101d760c0); on BAIC the value comes from the `trajectory_id` metadata entry read by
`(*baicodeConverter).ToRequestPayload`. `ccpa.buildRequest` does not touch it, and neither does `setHeaders`.
The one caveat is the generic passthrough channel (§1a): if the host placed a key literally spelled
`X-Aicode-Trajectory-Id` in the turn metadata map, `ccpa.buildRequest` copies every entry verbatim (0x10165764c) and
`newPostRequest` would emit it. The language server itself never creates that key.

---

## 7. Diff checklist for the bridge

| Header | App sends on CCPA | Value rule | Evidence address |
|---|---|---|---|
| `User-Agent` | **yes** | `antigravity/<version> (<parts>)`, from `userAgent()`; see §2 | 0x101d38fc0 (write), 0x101d382e0 (builder), @0x103a1e0a3 / @0x103a69c97 (formats) |
| `Content-Type` | **yes**, always | `application/json`, no charset | 0x1016713dc, 0x101d3918c; @0x103aaa119 |
| `Authorization` | **yes**, when a token exists | `Bearer <access token>` from the oauth2 token source | 0x101d06c24 (`SetAuthHeader`) |
| `X-Aicode-Account-Track` | **yes**, when account track non-empty | `consumer` or `business` (lowercase, 8 bytes) | 0x101d1269c / 0x101d1275c; @0x1039edf70 / @0x1039edf80 |
| `X-Goog-User-Project` | **conditional** | the resolved quota project, only on cloudcode-pa host + consumer AI Code URL + non-empty project | 0x101d12a30; gates 0x101d1293c, 0x101d12954 |
| `X-Goog-Request-Reason` | **conditional** | the request-reason string, only when non-empty | 0x101d390d4; guard 0x101d39048 |
| `Accept` | **no** | never set; nothing emitted | absence; see §2 |
| `Accept-Encoding` | **no** (net/http adds `gzip`) | transport default | §3 |
| `X-Aicode-Request-Id` | **no** (LS never originates it here) | would only appear via the metadata passthrough | 0x1016576b8 (read), 0x101d3f618 (BAIC writer) |
| `X-Aicode-Trajectory-Id` | **no** | BAIC/AICode/Vertex only | 0x101d3f670, 0x101d3fb8c, 0x101d760c0 |
| `X-Aicode-Prompt-Id` | **no** | BAIC only | 0x101d3f5c0 |
| `X-Cloudaicompanion-Trace-Id` | **no** (response-only) | read from responses for logging/trace echo | 0x10166e148, 0x10166ee54 |
| `X-Goog-Sherlog-Link` | **no** (response-only) | read from responses | 0x10165465c, 0x10166e128, 0x10166ee34 |
| Vertex trio (`X-Vertex-AI-Labels`, `X-Vertex-AI-LLM-Shared-Request-Type`, `X-Goog-Ext-525006001-bin`) | **no** | Vertex legs only | 0x101d76738, 0x101d747c0, 0x101d76be0 |
| `x-host-ide-version`, `x-host-browser-enabled` | **no** | inbound gRPC metadata only | 0x101dcd6c8, 0x101dcd7c8 |
| `X-Jetski-*` | **no** | remote-control proxy only | 0x102e159b8, 0x102e15a58, 0x102e15af4 |

---

## Unresolved

1. **RESOLVED — see `docs/re/ccpa-header-map.md`.** The map lives at `+0x90`, not `+0x30`; `ldr x3,[x4,#0x90]` at
   0x101d31bf8 lands in the buildRequest input at +0x88 (0x10165741c). The producer is
   `modelapiccpa.(*Client).buildGenerateStreamRequest` 0x102ed6810, which copies the inbound `agent.ModelRequest`
   metadata map (+0x88, read 0x102ed6c44) verbatim (0x102ed6dc0) and writes exactly one key of its own, `request_id`
   @0x103a1e02b (0x102ed6e20). No `X-` literal and no snake_case literal other than that one is written on the
   consumer path, so `X-Aicode-Request-Id`, `X-Aicode-Trajectory-Id` and snake_case headers are absent unless the
   host put them in that map.
2. The exact conditional set of UA `key=value` parts depends on runtime globals (version, auth method, purpose,
   host_path, proxy_client); only the format strings and part literals are resolved above.
