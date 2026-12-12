# Header values, pass 2 — resolved constants

Static analysis only. Scratch copy of `/Applications/Antigravity.app/Contents/Resources/bin/language_server` at
`~/.hermes/profiles/engineer/cache/scratch/agy-re2/ls.patched` (section `__lrodata_gopcln` renamed to `__gopclntab`
on the copy only). Symbol recovery reproduced this run:
`GoReSym -t -d ls.patched` → 65,725,350 bytes JSON, `Version 1.28`, `go1.28-20261207-RC00`, 198,929 UserFunctions +
13,603 StdFunctions. All addresses are unslid. Function boundaries below are GoReSym intervals, not guesses.

Notation: `@0x…` is a rodata address; `len 0xNN` is the length register value from the adjacent `mov x1, #0xNN`,
so the literal is exact bytes, not a prefix match.

---

## 1. Account track — `X-Aicode-Account-Track`

Writer: `codeassistclient.setAccountTrackAndQuotaProjectHeaders` **0x101d125b0–0x101d12aa0**.
Header key `"X-Aicode-Account-Track"` **@0x103b13e87**, len **0x16 (22)**, references at **0x101d1262c–0x101d12630**
and **0x101d126ec–0x101d126f0**, canonicalised via `net/textproto.CanonicalMIMEHeaderKey` (0x101d12638, 0x101d126f8)
before `runtime.mapassign_faststr` into the client's header map at `[client+0x38]` (0x101d12620 / 0x101d1269c).

The value is a **string argument**, not a literal built here. Signature recovered from the code and from the two call
sites: `setAccountTrackAndQuotaProjectHeaders(client *CodeAssistClient, accountTrack string, f1, f2, f3 func(...))`.

```
0x101d125cc  str  x1,[sp,#0xb0]      ; accountTrack.ptr
0x101d125d4  stp  x4,x5,[sp,#0xc8]
0x101d125d8  cbz  x2, 0x101d12798     ; len(accountTrack)==0 -> skip header entirely
0x101d125dc  stp  x2,x3,[sp,#0xb8]   ; accountTrack.len at 0xb8
```

Two branches select the value:

| Branch | Condition | Value written |
|---|---|---|
| A **0x101d12610–0x101d126d8** | `entitlementScopeFromContext` returned `ok==true` (`tbz w1,#0,0x101d126dc` at 0x101d1260c) | **the scope object's name string**: `ldp x2,x3,[x0]` (0x101d12610) → ptr/len of field 0, stored into the new `*string` at 0x101d1265c + 0x101d12684 and used as the map value |
| B **0x101d126dc–0x101d1278c** | `ok==false` | the `accountTrack` argument verbatim (`[sp,#0xb0]`/`[sp,#0xb8]` at 0x101d12718 + 0x101d1272c) |

`codeassistclient.entitlementScopeFromContext` **0x101d6b5d0–0x101d6b6d0** gates branch A:

```
0x101d6b5f0  ldr  x3,[x0,#0x30]      ; itab method on client+0xf8 iface
0x101d6b608  blr  x3                 ; returns (type, data)
0x101d6b60c  adrp x3,0x108a25000 ; cmp x0,x3   ; type assert to 0x108a25ac0
0x101d6b628  ldp  x2,x3,[x1]         ; asserted object: field0 = string (ptr,len)
0x101d6b62c  cmp  x3,#0x8            ; must be exactly 8 bytes
0x101d6b638  mov  x4,#0x6f63 ; movk x4,#0x736e,lsl16 ; movk #0x6d75,lsl32 ; movk #0x7265,lsl48
0x101d6b648  cmp  x2,x4              ; "consumer"  (LE bytes 63 6f 6e 73 75 6d 65 72)
0x101d6b660  mov  x3,#0x7562 ; movk #0x6973 ; movk #0x656e ; movk #0x7373
0x101d6b670  cmp  x2,x3              ; "business"  (LE bytes 62 75 73 69 6e 65 73 73)
```

So branch A can only ever write **`consumer`** or **`business`** (lowercase, 8 bytes each); any other scope name falls to
branch B. Return is `(obj *T, ok bool)`.

Where the incoming `accountTrack` string comes from — both call sites:

* `(*CLIAuthProvider).SetHTTPHeaders` **0x101d0cce0**, call at **0x101d0cd40**; argument is `ActiveScopeSet()`'s first
  return pair (`mov x2,x1 ; mov x1,x0` at 0x101d0cd28–0x101d0cd38).
  `(*CLIAuthProvider).ActiveScopeSet` **0x101d6d770** → `unifiedTokenSourceLocked` **0x101d08f20**. There:
  `cmp x6,#0x3` + `mov x7,#0x6461` ("ad") + `ldrb w5,[x5,#0x2]` `cmp #0x63` ("c") at **0x101d08f44–0x101d08f64**
  compares a 3-byte scope to **`adc`** and, on match, returns the zero string (`0x101d08f90`, all regs zeroed).
  Otherwise the string handed back is whatever the token source's method at `[x5+0x18]` returns (0x101d08ff4–0x101d09024).
  That value is dynamic (credential-derived), there is no further literal in this path.
* `(*AntigravityHubAuthProvider).SetHTTPHeaders` **0x101d12360**, call at **0x101d12584**, value selected at
  **0x101d1249c–0x101d124b8** after `resolveAuthModeLocked` (0x101d123fc):

```
0x101d124a0  adrp x6,0x1039ed000 ; add x6,x6,#0xf80   ; "business" @0x1039edf80 (len 8)
0x101d124a8  adrp x7,0x1039ed000 ; add x7,x7,#0xf70   ; "consumer" @0x1039edf70 (len 8)
0x101d124b0  csel x6,x6,x7,ne                          ; ne -> business, else consumer
0x101d124b4  orr  x3,xzr,#0x8                          ; len 8
```

`(*AntigravityHubAuthProvider).ownScopeSet` **0x101d6c560** produces the same pair and shows the predicate:

```
0x101d6c5fc  ldr  x1,[x0,#0x10] ; cbz -> empty          ; no scope object
0x101d6c604  ldrb w1,[x0,#0x28] ; tbz #0 -> empty       ; flag false
0x101d6c60c  ldr  x1,[x0,#0x48] ; ldr x2,[x0,#0x160] ; csel ; cbnz -> empty
0x101d6c620  ldr  x1,[x0,#0xd0] ; cbnz -> empty
0x101d6c628  ldp  x0,x1,[x0,#0x18]                       ; scope string (ptr,len)
0x101d6c62c  cmp  x1,#0x3 ... "gcp" (gc + 0x70)          ; 0x101d6c634-0x101d6c650
0x101d6c668  mov  x1,#0x6461 ("ad") + 0x63 ("c") == "adc" ; 0x101d6c668-0x101d6c67c
0x101d6c68c  tst  w0,#0x1 ; csel x0 = "business" : "consumer"   ; true -> business
```

Predicate: scope ∈ {`gcp`, `adc`} → `business`, else `consumer`; empty string + `false` when any of the four guards fail.

Adjacent fact (was a lead in pass 1, now disproved for this writer): the lowercase spelling
`"x-aicode-account-track"` **@0x103b1a5d3** is immediately followed by the regex `^[A-Z][A-Z0-9_]{0,63}$`
**@0x103b1a5e9** in one rodata blob (file offset 0x3b1a5d3). Every reference to that regex is in the voice package:
`voice.init+0x50` (0x102fa3c00, `regexp.MustCompile`), `voice.browserHeader+0x1c8` / `+0x274` (0x102fa4198,
0x102fa4244). It is **not** referenced by the codeassist setter and does not constrain the gRPC header value.
The codeassist value is lowercase `business`/`consumer`, so a reimplementation must not uppercase it to satisfy that regex.

Also present in `setAccountTrackAndQuotaProjectHeaders`: `X-Goog-User-Project` **@0x103ae1eab**
(adrp/add at 0x101d129c0–0x101d129c4, len `mov x1,#0x13` = 19 at 0x101d129c8) written from the value returned by the
closure at 0x101d129a0 (`blr`), gated by `isCloudCodePAHost` (0x101d1293c) and `isConsumerAICodeRequestURL` (0x101d12954).
The concrete quota-project string is produced by that closure, not by a literal in this function.

## 2. Vertex service tier — `X-Vertex-AI-LLM-Shared-Request-Type`

`codeassistclient.normalizeServiceTier` **0x101d74610–0x101d74750**, complete:

```
0x101d7462c  bl strings.TrimSpace
0x101d74630  bl strings.ToLower
0x101d74634  cmp x1,#0x4  / b.gt 8 / .../ 11 dispatching on len
len 4  0x101d74648  mov x3,#0x6c66 ; movk #0x7865  -> "flex"      ; if equal:
       0x101d74658  adrp/add @0x1039ae4e6, orr x1,xzr,#0x4  -> returns "flex"   (len 4)
len 8  0x101d7467c  "priority" (0x7270 6f69 6972 7974)              ; if equal:
       0x101d746b0  adrp/add @0x1039ee048, orr x1,xzr,#0x8  -> returns "priority" (len 8)
len 8  0x101d74694  "standard" (0x7473 6e61 6164 6472)              ; if equal: returns "" (0x101d74708)
len 11 0x101d746d4  "unspecified" (un/sp/ec/if + e/… + 0x64)         ; if equal: returns "" (0x101d7471c)
default                                                                       returns ""
```

Literals verified byte-exact: `flex` @0x1039ae4e6, `priority` @0x1039ee048. There is **no** `ENTERPRISE`, `STANDARD+`,
`FLEX` or any other tier string in this function. `standard` and `unspecified` are recognised and map to the empty
string, which suppresses the header.

`(*CodeAssistClient).addServiceTierHeader` **0x101d74750–0x101d748a0**: `GetVertexServiceTier` (0x101d74774) →
`normalizeServiceTier` (0x101d74778) → `cbz x1, return` (0x101d7477c, empty ⇒ no header) → an interface predicate on
`[client iface itab+0x70]` called with the tier string (0x101d74794–0x101d747a8; header skipped if it returns an error
(`cbnz x1`) or `false` (`tbz w0,#0`)) → key `"X-Vertex-AI-LLM-Shared-Request-Type"` **@0x103bb1542**, len **0x23 (35)**
(0x101d747bc–0x101d747c4) → map value = the normalised string (`[sp,#0x48]` ptr / `[sp,#0x38]` len, stored at
0x101d747e8 + 0x101d74814).

`(*CodeAssistClient).GetVertexServiceTier` **0x101d257c0–0x101d258b0** — not a config key, not an enum: it takes
`RWMutex` at `client+0xa0` and returns the two-word string field at **`client+0xb0` (ptr) / `client+0xb8` (len)**
(`ldp x0,x1,[x0,#0xb0]` at 0x101d25858). `SetVertexServiceTier` **0x101d256f0** stores
`normalizeServiceTier(input)` into those same fields (0x101d2574c–0x101d25770). So the header values are exactly
`flex` or `priority`, and only after normalisation.

## 3. Extension header `X-Goog-Ext-525006001-bin`

**The stream ID is not a request ID.** `getStreamID` builds a synthetic env label:

`codeassistclient.getStreamID` **0x101d76950–0x101d76a50**, args `(product string, isProd bool)`:

```
0x101d7696c  tst  w2,#0x1                                    ; isProd
0x101d76970  orr x2,xzr,#0x4 ; orr x3,xzr,#0x7 ; csel x2     ; len 4 / 7
0x101d7697c  add x3,x3,#0x3a2   ; "prod"    @0x1039ae3a2 (len 4)
0x101d76984  add x4,x4,#0xaba   ; "nonprod" @0x1039d7aba (len 7)
0x101d7698c  csel x3,x3,x4,ne                                ; ne(isProd) -> "prod", else "nonprod"
0x101d76990  cbz x1, 0x101d769f0                             ; product == "" ? short form : long form
long  : fmt.Sprintf(fmt@0x103b8cecd, product, envkind)       ; "antigravity.%s.env_%s.tier_paid"  (31 bytes)
short : fmt.Sprintf(fmt@0x103b6d217, envkind)                ; "antigravity.env_%s.tier_paid"     (28 bytes)
```

Both format strings end in the literal `.tier_paid`. So the value is
`antigravity.<product>.env_prod.tier_paid` (or `env_nonprod`), and `antigravity.env_prod.tier_paid` when the product
name is empty.

Product name: package global string at **0x10c5b2810** (read as `ldp x0,x3,[x27]`, x27 = 0x10c5b2000+0x810, in
`addInternalVertexMetadataHeader` 0x101d76bac–0x101d76bb4 and in `vertexAILabels` 0x101d76428–0x101d76430).
It is populated in `main.main` at **0x10356f3cc** (and its length at 0x10356f3a8) from the process-level string at
0x10c5b2620, and is skipped when that length is zero (0x10356f39c). Fallback literal `"antigravity"` **@0x103a37a25**
(len 0xb, no trailing dash) at 0x101d76438–0x101d76440; expanded form `"antigravity-%s"` **@0x103a80e02** (len 0xe) at 0x101d7645c–0x101d76464.

`isProd` source: `(*CodeAssistClient).openVertexAISSEStreamLeg` calls `isProdEnv` (0x101d75044 → `0x101d76800`) and
passes the bool as arg 2 to `addInternalVertexMetadataHeader` (0x101d75048–0x101d75050).

`codeassistclient.createStreamIDMetadata` **0x101d76a50–0x101d76b90**, exact byte construction:

```
0x101d76a70  add  x2,x1,#0x2 ; cmp x2,#0x20 ; b.hi -> heap   ; n = len(s)+2, inline buffer 32 bytes
0x101d76ad8  mov  x5,#0xa ; strb w5,[x3]                     ; buf[0] = 0x0a
0x101d76ae0  strb w1,[x3,#0x1]                               ; buf[1] = byte(len(s)) (truncating)
0x101d76b28  bl   runtime.memmove                            ; buf[2:] = s
0x101d76b2c  adrp x27,0x10c5ab000 ; ldr x0,[x27,#0x3a0]      ; encoding object = StdEncoding
0x101d76b58  bl   encoding/base64.(*Encoding).encodeBuf      ; dst = stack [64]byte
0x101d76b68  bl   runtime.slicebytetostring
```

This is field 1 (`0x0a`), length-delimited, with a **single-byte** length (no varint continuation), i.e. correct only
for stream-ID strings shorter than 128 bytes; longer IDs are silently truncated to `len & 0xff`. Worth copying verbatim
rather than "improving".

Base64 variant: the pointer is `encoding/base64.StdEncoding`, stored by `encoding/base64.init` at **0x1001d1e4c–0x1001d1e50**
(`str x0,[x27,#0x3a0]`) after building an `Encoding` whose alphabet is `"ABC…+/"` @0x103c505d8 and whose pad byte is
`0x3d` `=` (`mov x1,#0x3d ; str w1,[x0,#0x140]` at 0x1001d1d84–0x1001d1d88). Standard alphabet, **padding on**.
Global slot map established in the same init: 0x3a0 StdEncoding, 0x3a8 URLEncoding, 0x3b0 RawStdEncoding, 0x3b8
RawURLEncoding.

Header write: key `"X-Goog-Ext-525006001-bin"` **@0x103b3a73f**, len **0x18 (24)** at 0x101d76be0–0x101d76be8.

Reproducible? Yes, from `isProdEnv()` and the product-name global alone — no per-request identifier is involved, so a
client can emit a byte-identical value for the same env. (Only if `product` could be derived from something request
scoped would this differ between requests; the only writer is `main.main`, i.e. process startup.)

## 4. `X-Vertex-AI-Labels`

`codeassistclient.vertexAILabels` **0x101d76410–0x101d76580** builds `map[string]string` with exactly three keys:

| key (address, len) | value (address, len) |
|---|---|
| `goog-originating-logical-product-id` @0x103bb1588, len 0x23 (35) | `48c6cd67-05ce-4112-a170-ad8e0c7c136c` @0x103bb942f, len 0x24 (36) — 0x101d764a0 + 0x101d764c0–0x101d764c8 |
| `goog-originating-service-id` @0x103b6171c, len 0x1b (27) | `a153-a454-6272` @0x103a80e10, len 0xe (14) — 0x101d764e8 + 0x101d76508–0x101d76510 |
| `client` @0x1039c5ef0, len 6 | product label: `"antigravity"` @0x103a37a25 (len 0xb) or `fmt.Sprintf("antigravity-%s", product)` @0x103a80e02 (len 0xe) — 0x101d76438–0x101d76478, stored 0x101d76520–0x101d76534 |

So a third key `client` is always present in addition to the two originating ids. Its value is the same
product-derived string used for the stream ID (default `antigravity`).

`codeassistclient.addVertexAILabelsHeader` **0x101d76580–0x101d76800**, serialisation:

```
0x101d7659c  cbz  x1,0x101d765a8 ; ldrsw x1,[x1,#0x30] ; cmp w1,#0x1a ; b.ne return
                                   ; only emitted when an enum field == 26 (name of that enum unresolved)
0x101d765b8  bl   vertexAILabels
0x101d765e8  bl   encoding/json/v2.Marshal        ; 0x1003a5790
0x101d765ec  cbz  x3, 0x101d766d0                  ; marshal error path
0x101d766b8  log.ctxlogf("Failed to encode %s header: %v" @0x103b83058, len 0x1e)
0x101d766d0  adrp x27,0x10c5ab000 ; ldr x7,[x27,#0x3b8]   ; encoding object
0x101d76708  bl   encoding/base64.(*Encoding).encodeBuf   ; dst = [64]byte on stack
0x101d76718  bl   runtime.slicebytetostring
0x101d76734  key "X-Vertex-AI-Labels" @0x103ad04ab, mov x1,#0x12 (18)
```

Answer: **one header, value = base64(JSON object)**, not comma-joined k=v and not repeated headers.
JSON, because the serialiser is `encoding/json/v2.Marshal` on a `map[string]string`.

Base64 variant here differs from the stream-ID header: slot **0x3b8** = `base64.RawURLEncoding`
(`encoding/base64.init` 0x1001d1f9c–0x1001d2000: copies the URLEncoding object from 0x3a8 and sets pad to `-1`
via `mov x1,#-0x1 ; str w1,[x2,#0x140]` at 0x1001d1fd8–0x1001d1fdc). URL-safe alphabet `-_`, **no padding**.

Unresolved detail: whether `encoding/json/v2.Marshal` emits the three keys in sorted order (v2 sorts map keys in the
general case) is a property of that stdlib function, not of this binary. A reimplementation should sort keys
alphabetically (`client`, `goog-originating-logical-product-id`, `goog-originating-service-id`); this is inferred from
the stdlib contract, not observed here.

---

## Still unresolved / flagged

1. The interface predicate inside `addServiceTierHeader` (`[itab+0x70]`, 0x101d74794–0x101d747a8) — behaviour is clear
   (skip on error/false) but the method name is not recovered.
2. The enum compared to `0x1a` (26) in `addVertexAILabelsHeader` (0x101d765ac) — the gate for emitting the labels
   header. Neither the enum type nor its name is resolved.
3. The exact runtime string returned by `CLIAuthProvider.unifiedTokenSourceLocked` (dynamic token-source value);
   only the `adc` short-circuit literal and the `business`/`consumer` fallbacks used by the Hub provider are literals.
4. The process-level product name (global 0x10c5b2810) default is not a literal in `.data`; it is copied in `main.main`
   from 0x10c5b2620 only when non-empty. Empty is the observed default path (→ `antigravity`).
5. JSON key ordering in the labels header (see above).

## Summary table

| Value | Resolved? | Exact literal / recipe | Implementation-ready |
|---|---|---|---|
| `X-Aicode-Account-Track` value | yes | `consumer` @0x1039edf70 or `business` @0x1039edf80 (len 8); Hub: scope ∈ {`gcp`,`adc`} → `business` else `consumer`, empty on 4 guards; ctx entitlement scope overrides with the same two names; CLI path forwards the token source's scope string | yes |
| `X-Aicode-Account-Track` key | yes | `X-Aicode-Account-Track` @0x103b13e87, len 22 | yes |
| Service-tier values | yes | `flex` @0x1039ae4e6 (len 4), `priority` @0x1039ee048 (len 8); `standard`, `unspecified` → omitted | yes |
| `X-Vertex-AI-LLM-Shared-Request-Type` key | yes | @0x103bb1542, len 35 | yes |
| Stream ID string | yes | `antigravity.%s.env_%s.tier_paid` / `antigravity.env_%s.tier_paid` with product (default `antigravity`) and `prod` / `nonprod` from `isProdEnv()` | yes |
| Stream-ID bytes + base64 | yes | `0x0a ‖ byte(len) ‖ id`, then `base64.StdEncoding` (standard alphabet, `=` padding) | yes |
| `X-Goog-Ext-525006001-bin` key | yes | @0x103b3a73f, len 24 | yes |
| `X-Vertex-AI-Labels` serialisation | yes | single header, `base64.RawURLEncoding` (URL alphabet, no padding) of `json/v2.Marshal(map[string]string)` | yes (key order sorted by policy) |
| `X-Vertex-AI-Labels` keys | yes | `goog-originating-logical-product-id`, `goog-originating-service-id`, `client` | yes |
| Tier/labels emit gates (itab+0x70, enum 26) | no | behaviour known, names not recovered | no |
