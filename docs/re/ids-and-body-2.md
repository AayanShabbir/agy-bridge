# Identifiers, pass 2 — every id the BAIC/CCPA bridge sends

Static analysis only. No app launch, no network, no modification of `/Applications/Antigravity.app`. Addresses are unslid Mach-O virtual addresses in the shipped binary. Tooling reused (verified this run): `~/.hermes/cache/scratch/agy-re/sym/syms.json` parses as JSON, `Version 1.28`, `arm64/darwin`, **198,929 UserFunctions + 13,603 StdFunctions** (symbol recovery re-confirmed; no regeneration needed). Disassembly is `lldb --batch` on the section-renamed scratch copy `/Users/aayan/.hermes/cache/scratch/agy-re/sym/ls_patched` via `lsdis.py` (ADRP+ADD annotation, GoReSym names). `go tool objdump` still yields nothing for this binary.

Package abbreviations: `codeassistclient` = `google3/third_party/jetski/language_server/code_assist_client/codeassistclient`; `ccpa` = `google3/third_party/jetski/model_api/codecs/ccpa`; `modelapiccpa` = `google3/third_party/jetski/language_server/modelapiccpa`; `trajectory` = `google3/third_party/jetski/cortex/trajectory/trajectory`; `decorators` = `.../trajectory/decorators`.

Notation: `@0x…` is a rodata address; `len 0xNN` is the length register value from the adjacent `mov x1,#0xNN`, so the literal is exact bytes.

---

## 1. `last_execution_id`

**Answer: the key is the literal `last_execution_id` (17 bytes) written into the request's custom-metadata map by `utils.GetModelRequestCustomMetadata`. Its value is the `execution_id` string (field `0xa8`) of the *last trajectory step*, i.e. a per-execution opaque string stamped onto each appended step by `decorators.executionIDDecorator`. It is not a counter, not the request UUID, and not the protobuf `user_prompt_id`.**

Evidence, in order:

- **Reader (why `deriveBAICPromptID` sees it):** `codeassistclient.(*baicInferenceTracker).start` **0x101d13810**. It looks up `last_execution_id` (`mapaccess1_faststr`, key `@0x103abe176` len 17) at **0x101d139bc** and `prompt_id` (`@0x103a053cc`) at **0x101d13998**, then calls `deriveBAICPromptID` at **0x101d139d4** only when `prompt_id` is absent (`cbnz x5` guard at 0x101d139a8).

- **Producer (the only code that writes the key):** `utils.GetModelRequestCustomMetadata` **0x1015b8db0**. XREF scan of `last_execution_id` `@0x103abe176` returns exactly two sites: this producer and the reader above. The write is `runtime.mapassign_faststr` at **0x1015b9528** (`add x2,#0x176 ; "last_execution_id"`, `mov x3,#0x11` = 17), with the value taken from stack slots set at **0x1015b9138** (`ldp x0,x1,[x0,#0x58]`) and guarded non-empty at **0x1015b9510** (`cbz`).

- **Struct field it comes from:** the value loaded at 0x1015b9138 is the string at offset **`0x58`** of the object returned by taking the *last* step of the trajectory: the function calls the trajectory interface's step-count method (`[itab+0x68]`, 0x1015b90fc–0x1015b9108) and then the step accessor (`[itab+0x28]`, index `count-1`, 0x1015b9120–0x1015b9134). The canonical getter for that field is `trajectory.StepHeaderMetadata.ExecutionID` **0x100a573d0**, which returns `ldp x0,x1,[x0,#0xa8]` — i.e. `execution_id`, the string field at **offset 0xa8** of `StepHeaderMetadata`. (The `0x58` read in the producer is the step *view* wrapper's offset for the same value; the metadata field itself is 0xa8.)

- **How the step's `execution_id` is populated (format):** `decorators.(*executionIDDecorator).AppendStep` **0x1022380d0** reads a string stored on the decorator receiver at `[x0,#0x10]` (**0x102238148**, `ldp x5,x6,[x0,#0x10]`) and writes it into the new step header's `execution_id` at **0x102238168** (`str x5,[x4,#0xa8]`; the same pair is mirrored to `0xb0`). `SetStep` **0x1022381a0** does the same at **0x102238238**. So every step in one execution carries one fixed identifier copied from the decorator.
  - The identifier is a **string** (proto field `execution_id`, getter above). No literal prefix/template exists in rodata for it: `grep -abo "exec-"` only finds the unrelated HTTP `exec-path` strings (0x103a39381, 0x103bdce7e). There is no counter or format string on the stamping path.
  - The generator of the decorator's stored string was **not** located as a named function. The `AgentExecutor` generates random ids via `uuid.New` / `uuid.NewString` in several places (`agentexecutor.(*AgentExecutor).Run` **0x102a4175c**; `(*CascadeManager).getTrajectoryMetadata` **0x102be9704**; `executeOne` **0x102be20f0**), but no instruction trace was found proving the decorator's `+0x10` is the `AgentExecutor` UUID rather than a value handed down from the host request. **Marked unresolved (probable-not-verified):** treat the value as an opaque per-execution string, most plausibly a UUID rendered as 36-char lowercase hex, but do not rely on that shape.

**Bridge synthesis / server cross-check.** A bridge *can* synthesize a value: `deriveBAICPromptID` consumes whatever string is present, and the only check is non-emptiness (the `cbz` at 0x1015b9510 and the `cbz x1` before the header write in `ToRequestPayload`). Nothing in the read path validates the format. However the value is also read by `CheckpointHandler.generateCheckpoint` **0x10336dfec** and `integration.(*augmentedSerializer).Serialize` **0x10239bb80** (the two callers of `GetModelRequestCustomMetadata`), so a client-invented execution id that collides with, or diverges from, the server's real `execution_id` risks mismatched checkpoint/telemetry correlation. The header `X-Aicode-Prompt-Id` is only a sha256 of this string, so no server-side validation of the hash input is observable from the client. **Recommendation: do not invent one; carry the real `execution_id`.** Whether the *server* rejects a mismatched `last_execution_id` is not decidable from this binary (server-side).

---

## 2. `sessionId`

**Answer: there is exactly one call site. `ccpa.buildRequest` hashes the string at offset `0x60` of the ccpa request struct with `ccpa.HashSessionID` and stores the result (decimal `FormatInt`) into the request's `sessionId` at `+0xc0`. That `+0x60` string is the conversation/cascade "session id" that `modelapiccpa.(*Client).buildGenerateStreamRequest` copies from the *leading string field* (offset `0x00`/`0x08`) of its options argument. It is a host-supplied conversation/cascade identifier, and the same string is the first argument to `ccpa.ComputeRequestID` (the `convID`).**

Evidence:

- **Only caller of `ccpa.HashSessionID` 0x101655c60:** `ccpa.buildRequest` **0x101656140**, at **0x101657484**. `ldp x0,x1,[x4,#0x60]` at **0x101657480** loads the argument, and the result is stored into the built request at **`[out+0xc0]`** by `stp x9,x3,[x0,#0xc0]` at **0x1016575a0**. No other call site exists (BL-target scan).
- `ccpa.HashSessionID` **0x101655c60** is FNV-1a 64-bit (basis `0xcbf29ce484222325`, prime `0x100000001b3`) then `strconv.FormatInt(x,10)`; empty input → empty string. (Established pass 1; unchanged.)
- **Where `+0x60` comes from:** `codeassistclient.(*CodeAssistClient).GenerateStream` **0x101d31a30** builds the stack struct passed to `buildRequest` and copies the input request's `+0x60` string into it: `ldp x3,x5,[x4,#0x60]; stp x3,x5,[sp,#0x108]` at **0x101d31be0**, where `x4` is the request object (saved `[sp,#0x180]`) and `sp+0x108` is the `buildRequest` options `+0x60` (`buildRequest` arg `x0 = sp+0xa8`). 
- That request object is the output of `modelapiccpa.(*Client).buildGenerateStreamRequest` **0x102ed6810** (called from `modelapiccpa.(*Client).Generate` **0x102ed6420** at **0x102ed6448**, forwarded to `GenerateStream` at **0x102ed6544** as `x3`). `buildGenerateStreamRequest` writes the request's `+0x60` string from its options struct's **leading string field** (`opts+0x00` ptr / `opts+0x08` len): `ldp x3,x4,[x1]; str x4,[x0,#0x68]; str x3,[x0,#0x60]` at **0x102ed6f4c–0x102ed6f68**.
- **Same string is `convID`:** in `openStreamGenerateContentWithOptions` **0x101d32b60**, the request's `+0x60` string is loaded (`ldp x0,x1,[x2,#0x60]` at **0x101d32d14**) and passed as the first argument to `ccpa.ComputeRequestID` at **0x101d32d9c**. So `sessionId` and the `convID` inside `requestId` derive from the same conversation/cascade id.

**Server-issued?** Yes, functionally: it is the conversation/cascade id the host (app.asar / language server turn) supplies to the model client; the language server does not mint it in this path (the only minting UUIDs nearby are unrelated ids). A client that invents a different value still gets a syntactically valid `sessionId` (the decimal FNV hash is well-formed for any string), but it will no longer match the conversation/cascade the rest of the turn uses (checkpoints, request_id prefix, telemetry). The server can correlate `sessionId` back to the cascade; a fabricated value would break that correlation rather than being rejected by a format check. **Exact proto/field name of the `opts+0x00` string is unresolved** (the options struct is passed by value and not symbolically typed at the call site); its role is proven to be the conversation/cascade id by the `ComputeRequestID` convID use.

---

## 3. BAIC vs CCPA routing

**Answer: the predicate is a model-identifier string match inside `codeassistclient.(*CodeAssistClient).openStreamGenerateContentWithOptions` (0x101d32b60). The BAIC leg (the only path that sets `X-Aicode-Prompt-Id` and derives `prompt_id`) is selected only when that string equals the literal `business_licensed_enterprise` (28 bytes). A normal interactive agent turn on `daily-cloudcode-pa` with a consumer token resolves to a Gemini model id, does not match that literal, and falls through to the default CCPA leg — so it does NOT send `X-Aicode-Prompt-Id`. Answer: NO.**

Evidence:

- Both converters are reached through closures of the same router: `openBusinessAICodeSSEStreamLeg` **0x101d16420** is called only from `openStreamGenerateContentWithOptions.func4` **0x101d81280**; `openAICodeSSEStreamLeg` **0x101ced8d0** only from `.func7` **0x101d81160**. `baicodeConverter.ToRequestPayload` **0x101d3f2b0** is reached from `openBusinessAICodeSSEStreamLeg` (call at 0x101d164cc) and `GenerateContentFromBusinessAICode` (0x101d16ba0).
- The router computes the resolved model-id string (call through the client interface itab slot `+0x80` at **0x101d32e60–0x101d32e70**, result ptr/len in `[sp+0xb8]`/`[sp+0x78]`) and then branches on its length and bytes:
  - `len == 7` and bytes `gateway` → gateway leg `func6` (**0x101d33008–0x101d33034**, `isOpenAIGateway` at 0x101d32f84).
  - `len == 0x11 (17)` and bytes `personal_consumer` (assembled immediates at **0x101d33094–0x101d330dc**, compared byte-exact; last byte `r` at 0x101d330d4) → `useAICodePredictionFlow` **0x101d330f4** → AICode leg `func7` (**0x101d33114**). This is the plain-AICode path (`aicodeConverter`, not BAIC).
  - `len == 0x1c (28)` and bytes `business_licensed_enterprise` (assembled at **0x101d331e4–0x101d33258**; chunks: `business` @0x101d33208, `_license` @0x101d33220, `d_enterp` @0x101d331f0, `terprise` @0x101d3323c) → BAIC leg `func4` (**0x101d33278**), which is the only branch that runs `openBusinessAICodeSSEStreamLeg` and therefore `baicodeConverter.ToRequestPayload` → `X-Aicode-Prompt-Id`.
  - `len == 0x1d (29)` and bytes `business_agent_platform_…` → `func5` (**0x101d33350**).
  - **Default/else** (any other model id, including Gemini model ids): falls to **0x101d3338c**, returning the already-built CCPA stream path (`openCCPAContinuationStream` / the ccpa request assembled at the top of the function, 0x101d32b60–0x101d32d9c).

- `baicodeConverter.ToRequestPayload` **0x101d3f2b0** is where `X-Aicode-Prompt-Id` is written: it reads metadata `prompt_id` (`@0x103a053cc`) at 0x101d3f334, deletes it at 0x101d3f374, and writes the header at **0x101d3f5c0** only when non-empty. `deriveBAICPromptID` is called earlier by `baicInferenceTracker.start`. None of this runs on the default CCPA branch.

So the deciding flag is effectively the **model/request-type identifier string**, not a boolean toggle and not the auth scope. `daily-cloudcode-pa` with a consumer token serves consumer Gemini models; those do not equal `business_licensed_enterprise`, so the turn takes the plain `ccpa.buildRequest` leg and **no `X-Aicode-Prompt-Id` is sent**.

---

## 4. `user_prompt_id` producer

**Answer: unresolved at function level. The field is `user_prompt_id` on the CCPA request wrapper (`v1internal_prediction_service_go_proto.GenerateContentRequest`), a proto string field. Its getter is 0x100acbf40 (returns the string at offset 0x40), but the getter has zero call sites and no writer of that field was located on the analyzed wire path. `baicodeConverter.ToRequestPayload` does not set it; the only non-proto reference to the name is the continuation-clone exclusion list. There is no evidence that it equals the `X-Aicode-Prompt-Id` header value, and positive evidence it is a different string (the header value is metadata `prompt_id`, a sha256-derived 32-hex value, while `user_prompt_id` is a separate proto field).**

Evidence:

- Field name literal `user_prompt_id` `@0x103a82b8a` has exactly one ADRP+ADD xref: `ccpahttp.shallowCloneAndStamp` **0x10166d410** at **0x10166d4c0**, where it is one of six fields excluded when cloning a request for a continuation leg (`project`, `user_agent`, `model`, `request_id`, `user_prompt_id`, `request`). That establishes the field exists on the wrapper and is *not* re-stamped per leg — it is set once, before cloning.
- Getter: `v1internal_prediction_service_go_proto.(*GenerateContentRequest).GetUserPromptId` **0x100acbf40** → `ldp x0,x1,[x0,#0x40]` (string at offset 0x40). A BL-target scan finds **zero callers** of this getter, so nothing in the binary reads it by that accessor — consistent with it being produced via the generated proto builder/reflection rather than the getter.
- `baicodeConverter.ToRequestPayload` **0x101d3f2b0** only clones the inbound wrapper (`proto.Clone` of type `0x10a07c3d0` at 0x101d3f2e4) and mutates the metadata map (deleting `prompt_id`, `request_id`, `trajectory_id`, etc. and writing the corresponding headers). Its only stores into the cloned object target the header map, never `+0x40`. So the prompt-id path does not populate `user_prompt_id`.
- `baicodeconverter.ToBusinessAICodeGenerateContentRequest` **0x10170e500** builds the BAIC request message but writes offsets `0x10/0x18/0x20/0x78/0x88`; it does not set `+0x40`.
- The value the header carries is provably different: `X-Aicode-Prompt-Id` = metadata `prompt_id` (or `deriveBAICPromptID` output), a 32-char lowercase-hex digest; `user_prompt_id` is an independent proto field.

**Status: unresolved.** The producer of `user_prompt_id` (whether it is populated from a host-side field, left empty, or set via proto reflection) was not identified. No claim that it equals the prompt-id header is supported.

---

## Final table

| Field | Exact derivation | Resolved | Bridge can reproduce | Consequence of getting it wrong |
|---|---|---|---|---|
| `last_execution_id` (metadata key feeding `deriveBAICPromptID`) | key `"last_execution_id"` @0x103abe176 (len 17); value = `StepHeaderMetadata.execution_id` (field 0xa8, getter 0x100a573d0) of the last trajectory step, copied from `executionIDDecorator` receiver+0x10 (AppendStep 0x1022380d0 → 0x102238168). Opaque string; generator not symbolically pinned. | Key/field: **yes**. Generator/format: **no** (probable UUID, unverified). | Partly — must use the real per-execution id; any non-empty string hashes fine, but wrong value breaks checkpoint/telemetry correlation. | Prompt-id hash won't match server-side trajectory step correlation. |
| `sessionId` (body) | `strconv.FormatInt(fnv1a64(S),10)` where `S` = request struct `+0x60` = options leading string = conversation/cascade id. `ccpa.buildRequest` 0x101656140 hashes at 0x101657484, stores to `+0xc0` at 0x1016575a0; `S` fed from `buildGenerateStreamRequest` 0x102ed6810 (0x102ed6f68) via `GenerateStream` 0x101d31a30 (0x101d31be0); same `S` is convID for `ComputeRequestID` (0x101d32d14). | Mechanism **yes**; exact options field name **no**. | Yes if the same cascade/conversation id is used; a fabricated id still formats but breaks cascade correlation. | sessionId won't correspond to the conversation the server has. |
| Routing BAIC vs CCPA | `openStreamGenerateContentWithOptions` 0x101d32b60 matches resolved model id: `business_licensed_enterprise` (len 28) → BAIC leg (`func4` 0x101d33278 → `openBusinessAICodeSSEStreamLeg` 0x101d16420 → `baicodeConverter.ToRequestPayload` 0x101d3f2b0, sets `X-Aicode-Prompt-Id`); `personal_consumer` → AICode; `gateway` → gateway; default → CCPA. | **Yes** | n/a (client chooses) | If bridge force-sends `X-Aicode-Prompt-Id` on a Gemini/consumer turn, it injects a header the app never sends — server may reject or mis-bill; conversely omitting it on a business_licensed_enterprise turn drops required attribution. |
| `user_prompt_id` | Proto string field on `v1internal_prediction_service_go_proto.GenerateContentRequest`, getter 0x100acbf40 (offset 0x40); excluded from continuation cloning by `ccpahttp.shallowCloneAndStamp` 0x10166d410 (0x10166d4c0). Producer **not located**. | **No** | No (unknown producer/value) | If the server cross-checks it as the request's user-prompt identifier, a missing/ wrong value could drop or misattribute the turn; whether it equals `prompt_id` is unproven. |

---

## Method and limitations

- Symbol recovery and parse confirmed: `syms.json` → 198,929 user functions this run.
- All evidence is static (`lldb` disassembly of the renamed scratch copy; ADRP+ADD xref scans over `__text`). No runtime, no network, no MITM.
- Literal `business_licensed_enterprise` and `personal_consumer` were reconstructed from immediate `mov/movk` byte sequences (no rodata copy), verified by chunk-boundary indexing against the compared length (28 / 17).
- Unresolved and explicitly marked: (a) the symbolic generator of the decorator's execution-id string; (b) the exact proto/field name of the options struct's leading string (the conversation/cascade id); (c) the producer of `user_prompt_id`.
- No OAuth client-secret or access-token value was read or written; the `ls.strings` secret dump was not consumed.
