# Vertex header emission gates

Static analysis only: stripped Go `arm64` binary, scratch copy with `__lrodata_gopcln` renamed to `__gopclntab`, disassembled with static LLDB.
Symbol recovery confirmed for this run: `syms.json` = GoReSym output, `Version 1.28`, 198,929 `UserFunctions` + 13,603 `StdFunctions`, and every function boundary below is a GoReSym interval (no guessed starts).

Type metadata was decoded directly from the Mach-O `__go_type` section (`__TEXT,__DATA_CONST` section at VA `0x108994700`, size `0x178a058`), which is what the notes below cite for interface/struct layouts.

---

## 1. The labels gate — `X-Vertex-AI-Labels`

Writer: `codeassistclient.addVertexAILabelsHeader` **0x101d76580–0x101d76800**.

```asm
0x101d7659c  cbz   x1, 0x101d765a8        ; nil request-info -> value 0
0x101d765a0  ldrsw x1, [x1, #0x30]        ; 32-bit enum field at +0x30
0x101d765ac  cmp   w1, #0x1a              ; == 26 ?
0x101d765b0  b.ne  0x101d767e0            ; not 26 -> return, no header
```

* **Compare address: `0x101d765ac`**, branch `0x101d765b0` → early return at `0x101d767e0` (which is a bare epilogue; nothing is written).
* **Containing function: `addVertexAILabelsHeader`** (0x101d76580).
* **Field: `int32` at offset `0x30` of the request-descriptor argument** (the same value that `vertexURL`/`vertexURLPath` call their request argument).

### Enum type and constants

The field is `codeium_common_pb.APIProvider` (`codeium_common_go_proto.APIProvider`). The enum name and values are taken from the proto file descriptor embedded node-decoded in the binary at file offset `0x42ff7f8` (raw `FileDescriptorProto`: `\n\x0bAPIProvider` followed by the `EnumValueDescriptorProto` list with `\x10` value bytes):

| Constant | Value |
|---|---|
| `API_PROVIDER_UNSPECIFIED` | 0 |
| `API_PROVIDER_INTERNAL` | 1 |
| `API_PROVIDER_GOOGLE_VERTEX` | 3 |
| `API_PROVIDER_GOOGLE_GEMINI` | 24 (0x18) |
| `API_PROVIDER_ANTHROPIC_VERTEX` | **26 (0x1a)** |
| `API_PROVIDER_GOOGLE_EVERGREEN` | 30 (0x1e) |
| `API_PROVIDER_OPENAI_VERTEX` | 31 (0x1f) |
| `API_PROVIDER_OPENAI_RESPONSES_VERTEX` | 32 (0x20) |

The same four values are visible in the sibling switch inside `vertexURLPath` **0x101d757e0** (`cmp #0x3` → `generateContent`/`streamGenerateContent`, `cmp #0x1a` → `rawPredict`/`streamRawPredict` at 0x101d75848 + 0x103aaa859, `cmp #0x1f` → `chat/completions` at 0x101d75964, `cmp #0x20` → `/v1/responses` at 0x101d75944), and the unsupported default prints `unsupported API provider for streaming method: %v` (0x101d758d4, fmt @0x103c0ee63).

**What 26 means in words:** the request is being addressed to the **Anthropic-on-Vertex** API (`rawPredict` / `streamRawPredict`), i.e. a Claude-family model served through Vertex AI rather than Gemini or the CodeAssist/CCPA backend. The labels header is therefore emitted **only on 3P Anthropic Vertex requests**. A Gemini request, whether on `daily-cloudcode-pa` (provider `GOOGLE_GEMINI` = 24) or on Vertex native `generateContent` (provider `GOOGLE_VERTEX` = 3), never passes this gate.

Gate is reached only from the two Vertex request builders:
* `0x101d7506c` inside `(*CodeAssistClient).openVertexAISSEStreamLeg` (0x101d74bb0)
* `0x101d775bc` inside `(*CodeAssistClient).postVertexAIRequest` (0x101d77490)

No other caller exists (full-text BL scan, 2 hits).

---

## 2. The tier gate — `X-Vertex-AI-LLM-Shared-Request-Type`

Writer: `(*CodeAssistClient).addServiceTierHeader` **0x101d74750–0x101d748a0**.

```asm
0x101d74774  bl    GetVertexServiceTier           ; client+0xb0 string under mutex client+0xa0
0x101d74778  bl    normalizeServiceTier           ; flex / priority / "" for everything else
0x101d7477c  cbz   x1, 0x101d74874                ; empty tier -> no header
0x101d74788  ldr   x3, [sp,#0x78]                 ; x3 = *CodeAssistClient
0x101d7478c  ldp   x3, x4, [x3]                   ; x3 = itab, x4 = data of field 0
0x101d74790  cbz   x3, 0x101d747ac                ; nil interface -> header IS written
0x101d74794  ldr   x3, [x3, #0x70]                ; itab method slot
0x101d74798  mov   x0, x4
0x101d7479c  ldp   x1, x2, [sp,#0x80]             ; ctx
0x101d747a0  blr   x3
0x101d747a4  cbnz  x1, 0x101d74868               ; error -> no header
0x101d747a8  tbz   w0, #0, 0x101d74868            ; false -> no header
```

### The interface

Field 0 of `*CodeAssistClient` is the interface **`codeassistclient.AuthProvider`**. Decoded from the type section:
`*codeassistclient.CodeAssistClient` (pointer type at `0x108a214d0`, elem `0x10a06dd30`, struct size 1288) has field 0 at offset `0x0` whose type descriptor is the interface at `0x109cf6a08` with 18 methods.

Itab method slot `0x70` = `Fun[(0x70 − 0x18)/8]` = `Fun[11]`. Interface method 11 (0-based, linker order = declaration order) is:

* **`IsBusinessPayGo(ctx context.Context) (bool, error)`** — decoded func type: 1 input, 2 outputs (bool + error), matching the `cbnz x1` / `tbz w0,#0` tests.

### Concrete implementations

Six types implement the full interface (all have `IsBusinessPayGo`):

| Concrete type | `IsBusinessPayGo` |
|---|---|
| `*AntigravityHubAuthProvider` (0x101d11770) | `ResolveAuthMode()` must equal the 29-byte string `business_agent_platform_paygo` (compares at 0x101d117b4–0x101d1180c) |
| `*CLIAuthProvider` (0x101d0b870) | same test: `ResolveAuthMode() == "business_agent_platform_paygo"` (0x101d0b890–0x101d0b90c) |
| `*HostAuthProvider` (0x101d079e0) | constant `(false, nil)` |
| `*StandaloneAuthProvider` (0x101d083e0) | constant `(false, nil)` |
| `*StubbyAuthProvider` (0x101d133f0) | constant `(false, nil)` |
| `*GeminiAPIKeyAuthProvider` (0x101d31470) | constant `(false, nil)` |

(Eval/unified/WIF wrapper providers delegate to one of the above; they are not separate composition roots.)

### Runtime condition for the header

Header written iff **all** of:

1. `GetVertexServiceTier()` normalises to non-empty — i.e. the stored tier is `flex` or `priority` (`standard`/`unspecified`/anything else normalise to `""` and suppress it);
2. and either the `AuthProvider` interface field is nil (no provider installed → gate passes), or `AuthProvider.IsBusinessPayGo(ctx)` returns `true` with a nil error.

For the consumer build that means: **the tier header is a business pay-as-you-go signal**, present only when the active auth mode string is exactly `business_agent_platform_paygo`. A normal consumer (`consumer`/`business` scope, free or pro tier) fails the predicate.

Callers: `0x101d75060` (`openVertexAISSEStreamLeg`) and `0x101d775b0` (`postVertexAIRequest`) — the two Vertex builders only.

---

## 3. Header inventory per path

Shared facts used below:

* `(*CodeAssistClient).setHeaders` **0x101d38ef0** is the single place that applies provider headers: at **0x101d391d0** it loads `client.authProvider` (field 0) and calls itab slot **0x90** = `Fun[15]` = `SetHTTPHeaders(req)`. Every request builder calls `setHeaders` (20 call sites; CCPA, AI Code, business, remote control and both Vertex legs).
* `SetHTTPHeaders` → `setAccountTrackAndQuotaProjectHeaders` (0x101d125b0, from `docs/re/header-values-2.md`) writes `X-Aicode-Account-Track` straight into `req.Header` (Request header map at offset `0x38`). So the account-track header follows `setHeaders`, not the Vertex helpers.
* `X-Goog-Ext-525006001-bin` is written only by `addInternalVertexMetadataHeader` (key @0x103b3a73f, write at 0x101d76be0), called from exactly the two Vertex builders (0x101d75050, 0x101d775a0).

### (a) Normal consumer Gemini turn on `daily-cloudcode-pa`

Branch: `(*CodeAssistClient).GenerateContent` dispatches on the user-tier string. The default arm `0x101d33a70` returns the CCPA result path, and the two real forwards are `bl generateContentFromCCPA` at **0x101d3390c / 0x101d33924** (`generateContentFromCCPA` 0x101d33ae0). Streaming equivalent: `openStreamGenerateContentWithOptions` first calls **`openCCPAContinuationStream` 0x101d33410** at `0x101d3319c`, and only falls through to the business/Vertex legs when the tier string matches the business arms below.

| Header | Sent? | Why |
|---|---|---|
| `X-Aicode-Account-Track` | **yes** | CCPA builder → `setHeaders` → `SetHTTPHeaders` (0x101d391d0) |
| `X-Vertex-AI-Labels` | no | no call to `addVertexAILabelsHeader` outside the Vertex legs |
| `X-Goog-Ext-525006001-bin` | no | only `addInternalVertexMetadataHeader`, Vertex legs only |
| `X-Vertex-AI-LLM-Shared-Request-Type` | no | only `addServiceTierHeader`, Vertex legs only |
| `X-Jetski-*` | no | only written by the remote-control proxy (see c) |
| `X-Goog-Sherlog-Link` | no | never written; response-only (see 4) |

### (b) Vertex-routed turn

Branches: `openVertexAISSEStreamLeg` 0x101d74bb0 is the closure `func5` (built at 0x101d33350) selected when the tier string is the 29-byte `business_agent_platform_paygo` (`cmp x3,#0x1d` at 0x101d332b4 → string tests 0x101d332d8–0x101d33334). Non-streaming equivalent: `GenerateContent` forward to `GenerateContentFromVertexAI` at **0x101d33a60**, same 29-byte test at 0x101d339d0–0x101d33a50.

| Header | Sent? | Why |
|---|---|---|
| `X-Aicode-Account-Track` | **yes** | `setHeaders` at 0x101d74f00 (stream) / 0x101d77588 (post) |
| `X-Goog-Ext-525006001-bin` | **yes** | unconditional, `addInternalVertexMetadataHeader` 0x101d75050 / 0x101d775a0 |
| `X-Vertex-AI-LLM-Shared-Request-Type` | **conditional** | gate in §2 — business PAYG + `flex`/`priority` tier |
| `X-Vertex-AI-Labels` | **conditional on model family** | gate in §1 — only APIProvider 26 (Anthropic/Claude on Vertex); a Gemini model on this same leg is provider 3/24 and sends none |
| `X-Jetski-*` | no | not a remote-control proxy request |
| `X-Goog-Sherlog-Link` | no | never written |

### (c) Remote-control proxied turn

Branch: `remotecontrol.newProxiedHTTPRequest` **0x102e157c0–0x102e15dd0**. It rebuilds a request, copies every inbound header (map iteration 0x102e158e4–0x102e159a0), then unconditionally writes:

* `X-Jetski-Via-Remote-Control: true` — key 0x103b60c24 (len 27), write at **0x102e159b8**, value literal `true` @0x1039ae2ea
* `X-Jetski-Remote-Control-Transport` — key 0x103b9f6b1 (len 33), write at **0x102e15a58** with value `datachannel` (11 bytes, @0x103a37a51) when the transport selector (`[sp,#0x150]`) is `1`, else at **0x102e15af4** with `webchannel` (10 bytes, @0x103a1dc43)

`X-Jetski-Remote-Control-User-Agent` is **not** written anywhere: its only reference in the whole binary is a `textproto.MIMEHeader.Get` read inside `requestorigin.Details` 0x102df7948. Same function also reads `X-Jetski-Via-Remote-Control` (0x102df7900, requires value `true`) and `X-Jetski-Remote-Control-Transport` (0x102df798c, accepts `webchannel`/`datachannel`) to classify the inbound origin.

| Header | Sent? | Why |
|---|---|---|
| `X-Jetski-Via-Remote-Control` | **yes** | 0x102e159b8 |
| `X-Jetski-Remote-Control-Transport` | **yes** | 0x102e15a58 / 0x102e15af4 |
| `X-Jetski-Remote-Control-User-Agent` | no (read-only) | 0x102df7948 is a `MIMEHeader.Get` |
| `X-Aicode-Account-Track` | **passthrough** | copied from the proxied original request (0x102e158e4); present iff the original turn had it |
| Vertex trio | passthrough only | no Vertex helper is called in this function |
| `X-Goog-Sherlog-Link` | no | never written |

---

## 4. Sherlog — `X-Goog-Sherlog-Link` is response-only

Key literal `X-Goog-Sherlog-Link` @0x103ae476a (len 19). Complete xref set for the literal is **three**, and all three are reads on a **response** header map:

| Address | Function | Operation |
|---|---|---|
| 0x10165465c | `ccpa.(*ResponseStream).receiveLocked` | `http.Header.Get` (call 0x1002f0370) on the response, result stored at `*ResponseStream+0xb0/b8` |
| 0x10166e128 | `ccpahttp.httpErrorFromResponse` | `textproto.MIMEHeader.Get` on the error response |
| 0x10166ee34 | `ccpahttp.(*sseReceiver).Recv` | `textproto.MIMEHeader.Get` on the SSE response |

There is **no write site**: no `mapassign_faststr`, `Header.Set`, `Header.Add` or string-literal store keyed by this string anywhere in the binary (the only three code references are the `Get` calls above). `receiveLocked` at 0x101654660 stores the value into the response object, which is where the "Sherlog: %s / TraceID: 0x%s / Headers: %s" logging and trace propagation consume it (0x103c0f923 / 0x103a518fe strings appear only as format text, never as header writes).

**Conclusion:** `X-Goog-Sherlog-Link` is *never* a request header on any path. It is read from HTTP responses (and SSE error responses) only.

---

## Summary table

| Header | Sent on normal consumer turn | Gate | Evidence address |
|---|---|---|---|
| `X-Aicode-Account-Track` | yes | `setHeaders` → `AuthProvider.SetHTTPHeaders`; provider decides `consumer`/`business` | 0x101d391d0 (call), 0x101d125b0 (writer) |
| `X-Vertex-AI-Labels` | no | `APIProvider == 26` (`ANTHROPIC_VERTEX`) in a Vertex leg only | cmp 0x101d765ac; calls 0x101d7506c / 0x101d775bc |
| `X-Goog-Ext-525006001-bin` | no | unconditional inside `addInternalVertexMetadataHeader` (Vertex legs only) | 0x101d76be0; calls 0x101d75050 / 0x101d775a0 |
| `X-Vertex-AI-LLM-Shared-Request-Type` | no | tier normalises to `flex`/`priority` **and** `AuthProvider.IsBusinessPayGo(ctx)` (itab slot 0x70) true | 0x101d7477c, 0x101d747a0–0x101d747a8 |
| `X-Jetski-*` | no | only `remotecontrol.newProxiedHTTPRequest` writes them | 0x102e159b8, 0x102e15a58, 0x102e15af4 |
| `X-Goog-Sherlog-Link` | no | never written; read from responses only | reads 0x10165465c / 0x10166e128 / 0x10166ee34 |

---

## Still unknown / bounded

1. The **type name** of the request-descriptor struct whose `+0x30` field carries `APIProvider` was not decoded (only its layout and use: `ldrsw` at +0x30 in `addVertexAILabelsHeader`, `vertexURLPath`, `GenerateContentFromVertexAI`, `postVertexAIRequest`). The enum type itself is resolved; the wrapper struct is not named.
2. Whether a normal consumer turn *ever* installs a non-nil `AuthProvider` that can return `true` from `IsBusinessPayGo`: with the six known implementations, only the Hub and CLI providers can, and only when `ResolveAuthMode()` is exactly `business_agent_platform_paygo` — that string is a runtime auth state, not a constant in the request path.
3. On a remote-control proxied turn, `X-Aicode-Account-Track` presence is inherited from the proxied request (the proxy copies headers); it is not minted there.
