# CCPA header map — producer, keys, and what reaches the wire

Static analysis only. Binary `/Applications/Antigravity.app/Contents/Resources/bin/language_server`,
scratch copy `/Users/aayan/.hermes/cache/scratch/agy-re/sym/ls_patched` (`__lrodata_gopcln` renamed
`__gopclntab`), syms.json (198,929 functions), lldb via `lsdis.py`. Addresses are unslid Mach-O VAs.
Closes `ccpa-headers.md` §Unresolved 1.

---

## 0. The chain, corrected

`ccpa-headers.md` said the metadata map is "request field +0x30". That offset is wrong. The map is **+0x90**
of the model request, and the `[x4,#0x30]` load at 0x101d31bb4 (not 0x101d31bc0) copies a different
field into the CCPA codec input at +0x30. The full proven chain:

| Step | Address | What happens |
|---|---|---|
| Producer | `modelapiccpa.(*Client).buildGenerateStreamRequest` **0x102ed6810** | reads inbound metadata map at request **+0x88** (0x102ed6c44), validates it, copies it, adds `request_id`, stores result at new request **+0x90** (0x102ed6fb0) |
| Caller | `modelapiccpa.(*Client).Generate` **0x102ed6420** | `bl 0x102ed6810` at **0x102ed6448**, then passes the result to `GenerateStream` at **0x102ed6544** |
| Forward | `codeassistclient.(*CodeAssistClient).GenerateStream` **0x101d31a30** | `ldr x3,[x4,#0x90]` at **0x101d31bf8** → `str x3,[sp,#0x130]` = buildRequest-input **+0x88** |
| Re-copy | `ccpa.buildRequest` **0x101656140** | `ldr x1,[x3,#0x88]` at **0x10165741c**, `mapIterStart` 0x101657444, `mapassign_faststr` **0x10165764c**; then `request_id` mirror (§1) |
| Store | same | copies into a fresh map at sp+0x238 (0x101657410 `makemap`), ends up at wrapper **+0x80** (`stp x10,x8,[x0,#0x80]` 0x1016575a4) |
| Transport | `ccpahttp.(*Transport).Stream` **0x10166f7d0** | `prepareEnvelope` **0x101670d30** → `shallowCloneAndStamp` 0x10166d410 → `newPostRequest` **0x101671240** (call 0x10166fa30) |
| Emit | `newPostRequest` | per-request map loop, `mapassign_faststr` **0x1016717a8** |

`shallowCloneAndStamp` (0x10166d410–0x10166d74c) does not add, drop or rename any header key; it only
copies proto fields. So the set that leaves the codec is the set that hits the wire.

`RoutingClient.Generate` **0x10345fbe0** is the model router in front of this: it reads the same request
struct (requestType at +0x78, metadata map at +0x88, ref 0x10345fe38/0x10345fe50) but only *reads*
`trajectory_id` out of it, for the `checkpoint` request type (0x10345fe48). It never writes the map.

---

## 1. The producer: every key literal `buildGenerateStreamRequest` writes

The function writes exactly **one** key literal of its own:

| Key | Literal | Len | Write | Source of value |
|---|---|---|---|---|
| `request_id` | @0x103a1e02b | 10 | `mapassign_faststr` **0x102ed6e20** | request field **+0x90/+0x98** (string), `cbz x6,0x102ed6e54` at 0x102ed6dfc — only when non-empty; overwrites any `request_id` already copied from metadata |

Everything else in the map is a **verbatim copy** of the inbound metadata map:

* inbound map read: `ldr x1,[x3,#0x88]` **0x102ed6c44** (and again 0x102ed6d60 for the copy loop)
* copy loop: `mapIterStart` 0x102ed6d88, `mapIterNext` 0x102ed6d98, `mapassign_faststr` **0x102ed6dc0**
  (`ldr x4,[sp,#0x48]; str x4,[x0,#0x8]` at 0x102ed6dc8 writes the value)
* map created: `makemap_small` **0x102ed6d54**
* map stored on the outgoing request: `str x5,[x0,#0x90]` **0x102ed6fb0**

So there are **no `X-` key literals and no snake_case key literals** written by the producer. Which keys
exist is decided entirely by the caller-supplied map.

### The only admission rule: no colons

Before copying, the function walks the inbound map and rejects any entry whose **key** or **value**
contains `:`:

| Check | Address |
|---|---|
| `stringslite.Index(key, ":")` | **0x102ed6cac** (key ptr/len from 0x102ed6c84) |
| `stringslite.Index(value, ":")` | **0x102ed6cd0** (value ptr/len from 0x102ed6c90) |
| error format `custom metadata key or value contains colon: %s=%s` | @0x103c14fe8, len 0x32 (fmt call 0x102ed6d38) |
| returns `(nil, err)` | `ret` 0x102ed6d50 |

This is a validation, not a filter: one bad entry kills the whole request. It is also why an HTTP-hostile
value (a timestamp, a URL, `Bearer …`) can never ride this map. Underscored keys are unaffected —
`_` is legal in an HTTP token and nothing here rewrites it.

### The second copy and the mirror (`ccpa.buildRequest`)

| Key | Literal | Write | Rule |
|---|---|---|---|
| (all inbound keys) | runtime | `mapassign_faststr` **0x10165764c** | verbatim, after `makemap` 0x101657410 |
| `request_id` | @0x103a1e02b, len 10 | `mapassign_faststr` **0x1016576e4** | only when `request_id` absent (`mapaccess2_faststr` 0x101657698, `tbnz w1,#0,0x101657718` 0x10165769c) **and** metadata has `X-Aicode-Request-Id` (`mapaccess1_faststr` **0x1016576b8**, `cbz x5` 0x1016576c0) |

---

## 2. Do snake_case keys survive to HTTP headers, or is there a filter?

**They survive.** There is no key-name filter anywhere on the path, and there is no place a key is
dropped. Proven at three points, each of which is a full-map copy with no predicate on the key:

1. `buildGenerateStreamRequest` 0x102ed6dc0 — every key, only the colon rule (§1).
2. `ccpa.buildRequest` 0x10165764c — every key, plus the `request_id` mirror.
3. `newPostRequest` 0x1016717a8 — every key, `mapassign_faststr` onto `http.Header`; `net/http`
   writes it out verbatim. No `X-` test, no lowercase/uppercase normalization, no allowlist.

`setHeaders` (0x101d38ef0) adds three fixed keys but does not remove or inspect the map.
`shallowCloneAndStamp` (0x10166d410) copies proto fields only.

So the rule is: **a key in the metadata map is a header; a key not in the map is not.** The only
structural exception is `request_id`, which is also injected from request field +0x90 even when the
map has no such entry (0x102ed6e20), and can be re-derived from `X-Aicode-Request-Id` (0x1016576b8).

---

## 3. Definitive list for a normal consumer turn

### 3a. Headers the CCPA layer always/conditionally originates (not from the turn map)

| Key | Writer | Address |
|---|---|---|
| `User-Agent` | `(*CodeAssistClient).setHeaders` | 0x101d38fc0 (unconditional) |
| `Content-Type: application/json` | `newPostRequest` | 0x1016713dc; again in `setHeaders` 0x101d3918c |
| `Authorization` | `oauthTransport.RoundTrip` → `SetAuthHeader` | 0x101d06c24 |
| `X-Aicode-Account-Track` | `setAccountTrackAndQuotaProjectHeaders` | 0x101d1269c / 0x101d1275c |
| `X-Goog-User-Project` | same | 0x101d12a30 |
| `X-Goog-Request-Reason` | `setHeaders` | 0x101d390d4 |

### 3b. Keys that can become headers only through the turn map

| Key | Becomes a header | Evidence |
|---|---|---|
| `request_id` (mirror) | **yes**, when request +0x90 is non-empty | 0x102ed6e20 |
| whatever the caller put in `ModelRequest.Metadata` (map at +0x88) | **yes**, verbatim, for every entry | 0x102ed6dc0 → 0x10165764c → 0x1016717a8 |
| an entry containing `:` in key or value | **no** — whole request errors | 0x102ed6cac / 0x102ed6cd0, 0x102ed6d50 |

### 3c. Keys that stay in the body only

Nothing on this path. `ccpahttp.MarshalRequest` 0x10166d300 marshals only
`v1internal.GenerateContentRequest` (type 0x10a07c3d0 at 0x10166d3dc), never the wrapper that holds the
header map, so the map cannot travel in the body — it is headers or nothing.

### 3d. Keys dropped

None. There is no drop site between the inbound map and `http.Header`.

### 3e. What the language server itself puts in that map

`utils.GetModelRequestCustomMetadata` **0x1015b8db0** writes only snake_case keys, at these `mapassign_faststr`
sites (key literal address, exact len where the instruction carries it):

| Key | Literal | Len | Write |
|---|---|---|---|
| `trajectory_id` | @0x103a697de | 13 | 0x1015b918c |
| `request_id` | @0x103a1e02b | 10 | 0x1015b9268 |
| `used_claude` | @0x103a38924 | 11 | 0x1015b92e8 |
| `used_claude_conservative` | @0x103b3b72f | 24 | 0x1015b9368 |
| `used_non_gemini_model` | @0x103b056d1 | 21 | 0x1015b93e8 |
| `last_step_index` | @0x103a968a0 | 15 | 0x1015b9480 |
| `model_enum` | @0x103a1dfe5 | 10 | 0x1015b94dc |
| `last_execution_id` | @0x103abe176 | 17 | 0x1015b9530 |
| `cascade_id` | @0x103a1dc2f | 10 | 0x1015b9598 |
| `trajectory_source` | @0x103abf155 | 17 | 0x1015b9604 |
| `root_cascade_id` | @0x103a968af | 15 | 0x1015b9684 |
| `parent_cascade_id` | @0x103abe187 | 17 | 0x1015b96f4 |
| `subagent_type` | @0x103a6a8c7 | 13 | 0x1015b9798 (value: `strings.Replace(v,":","_",-1)` at 0x1015b9774) |
| `siloed` | @0x1039c60f4 | 6 | 0x1015b9868 (value `true`) |
| `fork_source_cascade_id` | @0x103b13ef5 | 22 | 0x1015b98e0 |
| `fork_boundary_step_index` | @0x103b3a5ef | 24 | 0x1015b996c |
| `inbound_edges` | @0x103a69ca4 | 13 | 0x1015b99dc |

`GetModelRequestCustomMetadata` has exactly **two** callers in the binary:
`integration.(*augmentedSerializer).Serialize` **0x10239bb80** (stores the map at +0x40 of a serialized
payload, 0x10239bba4) and `checkpoint.(*CheckpointHandler).generateCheckpoint` **0x10336dfec**. Neither is
the CCPA request builder, and neither writes `ModelRequest.Metadata` (+0x88). So this function is *not*
the producer of the CCPA header map, and its keys are not proven to appear on the wire.

---

## 4. Direct answers (code, not passthrough possibility)

**(a) Does the wire carry `X-Aicode-Request-Id` on a consumer turn?  No.**
No CCPA-path function writes that key. The only two writers in the whole binary are
`(*baicodeConverter).ToRequestPayload` 0x101d3f618 and `(*CodeAssistClient).startBAICAttempt` 0x101d14cc4 —
both BAIC. On CCPA, `ccpa.buildRequest` only *reads* it (0x1016576b8) and only mirrors it to `request_id`
when it is already present (0x1016576e4). Since nothing on this path puts it in the map, it is not written
and does not reach the wire.

**(b) Does the wire carry `X-Aicode-Trajectory-Id`?  No.**
Literal @0x103b13f0b. Every writer is BAIC/AICode/Vertex: 0x101d3f670, 0x101d3fb8c, 0x101d760c0. No
reference in `ccpa.*`, `ccpahttp.*`, `setHeaders`, or the transport maps. `buildGenerateStreamRequest`
copies keys, it never injects this one (its only literal is `request_id`, §1).

**(c) Does the wire carry any snake_case header such as `trajectory_id`?  No, not on a normal consumer turn.**
The transport would carry one verbatim if the map held one (§2), but nothing on the consumer turn writes
snake_case keys into that map: the only snake_case producer, `utils.GetModelRequestCustomMetadata` 0x1015b8db0,
is called from the integration serializer (0x10239bb80) and the checkpoint handler (0x10336dfec), not from
the request builder. The map the CCPA codec receives is whatever the model layer supplied; on the CCPA
path the language server contributes only `request_id` (0x102ed6e20). Caveat stated explicitly: the map's
inbound population is outside `modelapiccpa` and was not traced to a named write site, so this is "no
evidence that a snake_case key enters the map", not "the code forbids it".

**(d) `request_id` (snake, and the one snake key that can appear):** it is a header only when request
+0x90 is non-empty (0x102ed6e20) or `X-Aicode-Request-Id` is in the map (0x1016576b8). `ccpa.ComputeRequestID`
**0x101655d10** exists and is called at **0x101d32d9c** in `openStreamGenerateContentWithOptions`, which runs
after `buildRequest`, so it stamps the request it is given rather than adding headers here.

---

## 5. Worst case if a client omits all of these

| Server behaviour | Depends on these headers? | Evidence |
|---|---|---|
| Dedupe / idempotency (`request_id`, `X-Aicode-Request-Id`) | **No evidence.** No code in the binary reads a request-id header off a CCPA **response** or asserts on one; `X-Aicode-Request-Id` is read only from the request-side metadata map (0x1016576b8), and that read is a field copy, not a server response. `request_id` is also written into the request body wrapper on the CCPA side (0x1016576e4). | no evidence |
| Checkpoint correlation (`trajectory_id`, `fork_*`, `cascade_id`) | **No evidence of a header dependency.** The checkpoint handler builds its own metadata via `GetModelRequestCustomMetadata` 0x1015b8db0 and passes it into a payload (`str x0,[x5,#0x40]` in the serializer, 0x10239bba4; the checkpoint path stores it at sp+0xe0, 0x10336dff0), not into CCPA headers. | no evidence |
| Telemetry correlation (`model_enum`, `used_*`, `last_execution_id`, `trajectory_source`) | **No evidence.** Same producer, same two callers; the trajectory/telemetry writers (`telemetry.(*Client).RecordCortexTrajectoryStep` etc.) put `trajectory_id` into telemetry records, not into the model request map. | no evidence |

The only measured client-side consequence of omitting the map is that `newPostRequest` sends fewer
passthrough headers; the fixed set (§3a) still goes out, so auth, project routing, account track, request
reason and content type are unaffected. There is no binary evidence that the server rejects a CCPA request
missing any of the optional headers.

---

## 6. Count

* Fixed header names written on the CCPA path: **6** (`User-Agent`, `Content-Type`, `Authorization`,
  `X-Aicode-Account-Track`, `X-Goog-User-Project`, `X-Goog-Request-Reason`).
* Plus **1** derived key the CCPA layer can add to the map: `request_id` (0x102ed6e20, 0x1016576e4).
* Plus an **open passthrough** of every key in `ModelRequest.Metadata` (0x102ed6dc0 / 0x10165764c / 0x1016717a8),
  with the single admission rule "no `:` in key or value" (0x102ed6cac, 0x102ed6cd0).
* `X-` keys originated by the CCPA layer: **0**.
* snake_case keys originated by the CCPA layer: **1** (`request_id`).
