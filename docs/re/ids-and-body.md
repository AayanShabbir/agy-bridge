# Antigravity language server: identifier generators and body-field population

Static analysis only. No app launch, no network, no modification of `/Applications/Antigravity.app`. Addresses are unslid Mach-O virtual addresses in the shipped binary. Package abbreviations: `codeassistclient` = `google3/third_party/jetski/language_server/code_assist_client/codeassistclient`, `ccpa` = `google3/third_party/jetski/model_api/codecs/ccpa`, `ccpahttp` = `google3/third_party/jetski/model_api/transports/ccpahttp`, `modelapiccpa` = `google3/third_party/jetski/language_server/modelapiccpa`.

## Symbol recovery (reproduced)

1. Copy `/Applications/Antigravity.app/Contents/Resources/bin/language_server` to scratch.
2. In the copy only, patch the `LC_SEGMENT_64` section header at file offset `0x1f0`: section name `__lrodata_gopcln` → `__gopclntab` (16-byte field).
3. `GoReSym -t -d <copy>` → parses. Output: `Version 1.28`, `Go 1.20` tabmeta, arm64/darwin, **198,929** functions recovered.

GoReSym output: `/Users/aayan/.hermes/cache/scratch/agy-re/sym/syms.json`. Disassembly helper (lldb + ADRP/ADD resolver, annotates string literals and GoReSym function names): `/Users/aayan/.hermes/cache/scratch/agy-re/lsdis.py`. `go tool objdump` still produces nothing for this binary; all disassembly below is `lldb --batch disassemble` on the section-renamed copy.

---

## 1. `X-Aicode-Prompt-Id`

**Answer: deterministic SHA-256-derived hex digest, not random, not a protobuf id.**

- Generator: `codeassistclient.deriveBAICPromptID` at **`0x101d13740`** (size `0xd0`).
  - Byte layout at `0x101d13780`–`0x101d13790`: `runtime.concatbyte4` over four pieces in this exact order:
    1. literal `"antigravity/baic/prompt_id/v1"` (`0x103b82f4a`, length `0x1e` = 30),
    2. first string argument,
    3. single-byte separator `/` (`0x1043e3fe8`, length 1),
    4. second string argument.
  - `sha256.Sum256` at `0x101d13794`.
  - `encoding/hex.Encode` at `0x101d137cc` with **source length `0x10`** (`x4 = #0x10`) into a 32-byte destination, then `runtime.slicebytetostring` with length `0x20`.
  - Effective algorithm: `hex(sha256("antigravity/baic/prompt_id/v1" + a + "/" + b)[0:16])`.
- Alphabet: lowercase hex `[0-9a-f]`. Length: exactly **32** characters. No prefix, no dashes.
- Arguments at the call site `0x101d139d4` in `(*baicInferenceTracker).start` (`0x101d13810`):
  - `a` = the `"trajectory_id"` value from the request metadata map (map lookup `0x101d13868`, key literal `0x103a697de`),
  - `b` = the `"last_execution_id"` value (map lookup `0x101d139c4`, key `0x103abe176`, length 17).
- **Condition:** only computed when the metadata map has no `"prompt_id"` entry (`mapaccess1_faststr` at `0x101d139a0`; branch `cbnz x5` at `0x101d139a8` skips derivation). An existing `prompt_id` passes through verbatim.
- Header writer: `(*baicodeConverter).ToRequestPayload` at **`0x101d3f2b0`**, write at `0x101d3f5c0`. It reads metadata key `"prompt_id"` (`0x101d3f334`), **deletes** that key from the map (`0x101d3f374`), then writes the value under header name `X-Aicode-Prompt-Id` only if non-empty. Same function writes the header in `(*CodeAssistClient).startBAICAttempt` (`0x101d14be0`, header xref `0x101d14d84`).

**Note on scope:** this header is produced by the BAIC (Business AICode) attempt path. The plain CCPA path (`ccpa.buildRequest`) does not write `X-Aicode-Prompt-Id`; it only normalizes it (`X-Aicode-Request-Id` → metadata `request_id`, see item 3). Whether the shipped app sends this header on a normal agent turn is **unresolved** — it depends on which converter (`baicodeConverter` / `aicodeConverter` / `ccpa.buildRequest`) the turn goes through, and the routing condition was not fully traced.

## 2. `X-Aicode-Trajectory-Id` and body `sessionId`

**Answer: two different values. The header is the trajectory id passed through verbatim; the body `sessionId` is an FNV-1a hash of it rendered in decimal.**

- `X-Aicode-Trajectory-Id`: written by `(*baicodeConverter).ToRequestPayload` at **`0x101d3f2b0`**, write at `0x101d3f670`. Value = metadata map entry `"trajectory_id"` (`0x103a697de`, looked up at `0x101d3f3fc`), deleted from the map at `0x101d3f434`, and written only when non-empty (`cbz x1` at `0x101d3f664`). No transformation: the header value is the raw trajectory id string.
- Body `sessionId`: `ccpa.buildRequest` at **`0x101656140`** calls `ccpa.HashSessionID` at `0x101657484` on the string at `[requestOptions+0x60]` and stores the result into the built request struct at offset `0xc0` (`0x1016575a0`).
  - `ccpa.HashSessionID` at **`0x101655c60`** is FNV-1a 64-bit: offset basis `0xcbf29ce484222325`, prime `0x100000001b3`, `xor` then `mul` per byte (`0x101655cc4`–`0x101655cd0`), then `strconv.FormatInt(x, 10)` at `0x101655ce4`. Empty input returns the empty string.
  - So body `sessionId` = decimal string of a 64-bit FNV-1a hash, length 1–20 chars, alphabet `[0-9]` plus a possible leading `-` (Go prints int64 as signed).
- The same `[requestOptions+0x60]` string is also the first argument to `ccpa.ComputeRequestID`, i.e. the "conversation/cascade id" input, not the trajectory id itself.
- **Unresolved:** the exact identity of the `[requestOptions+0x60]` field (trajectory id vs. cascade id). `modelapiccpa` builds `keepAliveTrajectoryID` (`0x102ed7920`) and hashes a *trajectory*-derived string there; the ID *type* stored at that offset was not proven. Which proto field the `0xc0` struct slot maps to was also not read out of the descriptor. Confidence: probable-not-verified.

## 3. `requestId` / `userPromptId`

**Answer: `requestId` is built by `ccpa.ComputeRequestID` (`0x101655d10`) from a conversation id plus a UUID, timestamp and integer; it is NOT the `req_vrtx_<token>` shape. The literal `req_vrtx` does not exist anywhere in the binary.**

- Generator: `ccpa.ComputeRequestID` at **`0x101655d10`**. Three branches, selected by whether the third string argument is empty and whether the normalized conversation id is empty:
  - third string empty → `uuid.NewRandom()` at `0x101655ec8`, then `fmt.Sprintf("%v/%v", convID, uuid)` at `0x101655f30` (format at `0x1039b9e99`, length 5). Result: `<convID>/<uuid-v4>`.
  - normalized conversation id empty → `fmt.Sprintf("%v/%v/%v/%v", convIDOr"unknown", unixMillis, thirdString, int32)` (`0x101655eb0`, format length 11 at `0x103a399ba`).
  - otherwise → `fmt.Sprintf("%v/%v/%v/%v/%v", convID, normalizedConvID, unixMillis, thirdString, int32)` (`0x101655e20`, format length 14 at `0x103a82b7c`).
  - `convID` falls back to the literal `"unknown"` (7 bytes, `0x1039d7780`) when empty (`0x101655d60`–`0x101655d6c`).
  - `unixMillis` is computed inline from `time.Now()` (`0x1000bce20`, conversion at `0x101d32d34`–`0x101d32d84` in the caller).
- Call site for the streaming path: `(*CodeAssistClient).openStreamGenerateContentWithOptions` at **`0x101d32b60`**, call at `0x101d32d9c`; the result is stored into the request's `request_id` slot (`0x101d32dc0`).
- Alphabet/length: not fixed. UUID branch ⇒ `8-4-4-4-12` lowercase hex with dashes (36 chars) appended after `convID + "/"`. Continuation branches ⇒ mixed (`/` separators around a decimal ms timestamp and a decimal int32).
- Where it appears on the wire: `ccpa.buildRequest` (`0x101656140`) writes it under metadata key `request_id` (`0x1016576e4`), preferring an existing `request_id` map entry and otherwise promoting an inbound `X-Aicode-Request-Id` header value (`0x1016576b8`). So `request_id` in the body custom metadata and the `X-Aicode-Request-Id` header carry the same value.
- `userPromptId`: the proto field name `user_prompt_id` (`0x103a82b8a`) appears in `ccpahttp.shallowCloneAndStamp` at **`0x10166d410`** (xref `0x10166d4c0`) as one of the six fields excluded when cloning a request for a continuation leg: `project`, `user_agent`, `model`, `request_id`, `user_prompt_id`, `request`. **The function that populates `user_prompt_id` was not located — unresolved**, and no evidence ties it to the `req_vrtx_` shape.
- `req_vrtx_<token>`: `grep -abo "req_vrtx"` over the binary returns zero hits. The shape is server-generated; `~/Library/Logs/Antigravity/language_server.log` line 748 shows it as `ResponseID: req_vrtx_011Chw2F7ZucyqgwtbrQgrpt` on the `streamGenerateContent` response log line emitted by `http_helpers.go:824`. Do not reproduce it client-side.

## 4. Wrapper literals: `userAgent` and `requestType`

**`requestType`.** Validated in `modelapiccpa.(*Client).buildGenerateStreamRequest` at **`0x102ed6810`**, a length-then-bytes switch at `0x102ed683c`–`0x102ed6ad8` over the string at `[opts+0x78]`. Unknown values produce `"unknown requestType: %q"` (`0x103b2dba2`, `errutil.NewWithDepthf` at `0x102ed6b10`); an empty value produces `"requestType is unspecified"` (`0x103b56796`, `0x102ed6b44`). Complete set of accepted literals recovered byte-for-byte:

| len | literal | compare site |
|---|---|---|
| 4 | `chat` | `0x102ed6864` |
| 4 | `eval` | `0x102ed6878` |
| 4 | `plan` | `0x102ed6888` |
| 5 | `agent` | `0x102ed689c` |
| 6 | `mquery` | `0x102ed68c0` |
| 7 | `command` | `0x102ed68e8` |
| 9 | `fastapply` | `0x102ed691c` |
| 11 | `checkpoint` | `0x102ed6948` |
| 12 | `custom_agent` | `0x102ed6978` |
| 13 | `context_check` | `0x102ed69ac` |
| 16 | `agent_monitoring` | `0x102ed69ec` |
| 18 | `antigravity_review` | `0x102ed6a24` |
| 19 | `generate_commit_message` | `0x102ed6a7c` |

**Conditional override (`0x102ed6b5c`–`0x102ed6c38`):** if the flag at `[opts+0x18]` is set **and** the incoming type is exactly `agent`, the code compares metadata `root_cascade_id` (`0x103a968af`, len 15) with `cascade_id` (`0x103a1dc2f`, len 10). If they are **not** equal, `requestType` is rewritten to `custom_agent` (literal at `0x103a5180d`). A second flag at `[opts+0x19]` short-circuits the comparison to `true` (forcing `custom_agent`). This is the subagent/child-cascade condition.

**`userAgent`.** The wrapper field name is `user_agent`: it appears in the six-name exclude list in `ccpahttp.shallowCloneAndStamp` at **`0x10166d410`** (`"user_agent"` at `0x103a1f8d1`, length 10, xref `0x10166d494`). The value comes from the auth provider's `GetUserAgentName`; the Antigravity implementation `(*AntigravityHubAuthProvider).GetUserAgentName` at **`0x101d11bd0`** returns the 11-byte literal `"antigravity"` at `0x103a37a25` when no global override is installed, otherwise the override value. The override is installed by `codeassistclient.SetUserAgentNameOverride` at **`0x101d05550`**, called from `main.main` (`0x10356f38c`); the override's source string was not traced — **unresolved**. Other providers return the same shape (`HostAuthProvider` `0x101d07d10`, `StandaloneAuthProvider` `0x101d08720`, `CLIAuthProvider` `0x101d0c450`, `gateway.(*AuthProvider)` `0x1033c46a0`), all 11 bytes or an override.
- The literal `"antigravity-%s"` (`0x103a80e02`) is used **only** in `codeassistclient.vertexAILabels` at `0x101d76460`; it is a label value (e.g. `antigravity-<version>`), not the `userAgent` field.

## 5. Inner body fields

What is proven:

- **Custom metadata map** (the `request` wrapper's metadata): `modelapiccpa.(*Client).buildGenerateStreamRequest` (`0x102ed6810`) copies the incoming map entry-by-entry into a fresh map (`0x102ed6d54`–`0x102ed6df4`), **rejecting any key or value containing `:`** (`stringslite.Index` on `":"` at `0x102ed6ca8`, error `"custom metadata key or value contains colon: %s=%s"` at `0x103c14fe8`, return at `0x102ed6d50`). It then adds `request_id` from `[opts+0x90]` if non-empty (`0x102ed6e14`).
- **`ccpa.buildRequest`** (`0x101656140`) builds a second metadata map from `[req+0x88]`, sets `sessionId` from `HashSessionID` (item 2), and normalizes `X-Aicode-Request-Id` → `request_id`.

What is **unresolved**:

- **`labels` on the body.** The wrapper's own `labels` field was not shown to be set on a normal agent turn. The label map that *is* proven is the `X-Vertex-AI-Labels` **header** map, not a body field: `codeassistclient.vertexAILabels` at **`0x101d76410`** builds it with keys `goog-originating-logical-product-id` (value `48c6cd67-05ce-4112-a170-ad8e0c7c136c`, `0x103bb942f`) and `goog-originating-service-id` (value `a153-a454-6272`, `0x103a80e10`), plus an `antigravity-%s` entry at `0x101d76460`; written by `addVertexAILabelsHeader` at `0x101d76580`. Whether the same map is also assigned to a body `labels` field is not established.
- **`safetySettings`, `cachedContent`, `sessionResumption`, `thinkingConfig`.** None of these names appear as referenced Go literals anywhere in the cloudcode/v1internal request path. The only ADRP-referenced occurrences of `safetySettings`, `cachedContent`, `sessionResumption`, `thinkingConfig` are in `google.golang.org/genai` REST marshallers (`genai.generateContentConfigToMldev` `0x10125d064`/`0x10125d2cc`, `genai.generateContentConfigToVertex` `0x10125e1e4`/`0x10125e440`, `genai.liveConnectConfigTo*`), i.e. the public Gemini SDK, not the Antigravity wire path. No setter for these fields was located in `buildGenerateStreamRequest`, `ccpa.buildRequest`, or `openStreamGenerateContentWithOptions`. **Status: unresolved — absence of evidence here is not proof they are never set; they may be populated via proto reflection or a builder not yet located.**
- **`thinkingConfig` level selection.** Config keys exist as strings (`thinking_budget` `0x103a95...`, `min_thinking_budget`, `supports_thinking`, `thinking_level`), and the enum `GetModelResponseThinkingLevel` (`0x100b658c0`, values `..._MINIMAL/_LOW/_MEDIUM/_HIGH`) exists in `language_server_go_proto`, but the function mapping model config → `GenerationConfig.ThinkingConfig` was not found. **Unresolved.**

## 6. Final table

| Field | Bridge value today | App value / algo | Reproducible today | Effort |
|---|---|---|---|---|
| `X-Aicode-Prompt-Id` | implements the app formula (`trajectory_id` = conversation id, `last_execution_id` = this turn's request uuid) | `hex(sha256("antigravity/baic/prompt_id/v1"+trajectoryId+"/"+lastExecutionId)[0:16])`, 32 chars `[0-9a-f]`; skipped if metadata already has `prompt_id` | **yes** | done (exec id input unverified) |
| `X-Aicode-Trajectory-Id` | unknown | raw `trajectory_id` metadata value, verbatim | **yes** | trivial |
| `X-Aicode-Request-Id` | unknown | `ccpa.ComputeRequestID`: `<convID>/<uuid4>`, or `<convID>/<normConvID>/<unixMs>/<str>/<int32>` on continuation; also written to body metadata `request_id` | **yes** (branch selection depends on continuation state) | ~30 min |
| `requestId` ≠ `req_vrtx_…` | — | `req_vrtx_` never appears in the binary; it is a server `ResponseID` | n/a | none — do not generate |
| `userPromptId` | unknown | proto field `user_prompt_id` exists in the wrapper; producer **unresolved** | no | unknown |
| `userAgent` (body `user_agent`) | your current UA string | `"antigravity"` (11 bytes) unless `SetUserAgentNameOverride` was called from `main.main`; override source unresolved | partially (constant only) | ~10 min to hardcode; override resolution unresolved |
| `requestType` | unknown | one of the 13 literals above; `agent` → `custom_agent` when `root_cascade_id != cascade_id` (or when flag `[opts+0x19]` set) | **yes** for the enum strings; the override condition needs `root_cascade_id`/`cascade_id` | ~20 min |
| body `sessionId` | unknown | `strconv.FormatInt(fnv1a64(sessionString), 10)` | **yes** given the source string | ~15 min (field identity of the hashed string partly unresolved) |
| body `labels` | unknown | not proven to be set; the proven label map is the `X-Vertex-AI-Labels` header | no | unresolved |
| `safetySettings` / `cachedContent` / `sessionResumption` / `thinkingConfig` | not set | no setter located in the Antigravity wire path | no | unresolved |
| custom metadata keys | — | copied verbatim, `:` in a key or value is a hard error; `request_id` injected | **yes** | trivial |

## Method and limitations

`grep -abo` for byte offsets plus a full `__text` ADRP+ADD scan (917,446 ADRP sites, mapped to GoReSym function intervals) produced the string cross-references above. Confirmed: `X-Aicode-Prompt-Id` `0x103ad0343`, `X-Aicode-Request-Id` `0x103ae1f43`, `X-Aicode-Trajectory-Id` `0x103b13f0b`, `X-Aicode-Account-Track` `0x103b13e87`. Struct field offsets were read from store instructions; the mapping from a struct offset to a proto field name was **not** verified against the descriptor for the `0xc0` (`sessionId`) and `[opts+0x60]` slots. No call chain was executed; nothing here is runtime-observed. `go tool objdump` still returns nothing for this binary, so every instruction quoted is `lldb` static disassembly of the renamed copy. No secret values were read or written; the `~/.hermes/cache/scratch/agy-re/ls.strings` dump was not consumed.
