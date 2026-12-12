# Transport fingerprint: what Python can and cannot match

**Date:** 2026-12-12
**Scope:** local only. Loopback TCP capture, local Go builds, scratch venv. No app launch, no proxy, no MITM, no external network.
**Evidence labels:** `[OBS]` measured on this machine by the probes in `./transport-probes/`; `[INF]` inferred from build tag / repo inputs, not measured; `[UNK]` no evidence.

Target: the Antigravity `language_server`, a Go program reported as built with `boringcrypto` on Go 1.28-RC/arm64. Local toolchain is Go 1.27.1/arm64, so local Go bytes are a proxy for the app, not the app itself.

---

## 1. Does a boringcrypto build work here, and what ClientHello does it emit?

`[OBS]` Yes, via the experiment flag, not the build tag:

| build | command | result |
|---|---|---|
| plain | `go build` | `client_go_plain`, build id `go1.27.1` |
| boringcrypto (experiment) | `GOEXPERIMENT=boringcrypto go build` | `client_go_boring`, build id `go1.27.1-X:boringcrypto` (confirmed with `go version -m`) |
| boringcrypto (tag) | `go build -tags boringcrypto` | **no-op**: binary byte-identical to plain (3951378 bytes, no `GOEXPERIMENT` in build info) |

`[OBS]` The boringcrypto build emits a ClientHello **structurally identical** to stock Go:

- raw bytes: `b155cb9a2b57eb384b6e791d58a09436100372243f7277bc5d88bd85fecd7e83` (1531 B, includes per-run random)
- normalized (random, session ID, key-share payloads zeroed): `d051f60c82512f8f3089c3cfd4e707e35014eb9bb2217dc61b566c6eea57a388`
- plain Go normalized hash is the **same** `d051f60c...`; byte diff after normalization: **0 differing bytes over 1531**.

`[OBS]` Conclusion for the local build, and the key correction to `WIRE-DIFF-REPORT.md` row 5: **`boringcrypto` does not change the TLS ClientHello.** In Go it swaps the crypto primitives (AES, ECDSA, RSA, …) behind `crypto/tls`; the handshake state machine and ClientHello construction remain Go's. So a `boringcrypto` app presents the *Go crypto/tls* fingerprint, not a BoringSSL/libcurl one.

`[INF]` The app is therefore expected to emit the same family of ClientHello as local Go 1.27.1, modulo changes between 1.27 and 1.28-RC (e.g. hybrid-group IDs). That 1.28 delta is `[UNK]` and not measurable without the app's toolchain.

Exact bytes: `transport-probes/output/go-boring.bin` (+ `.txt` hexdump, `.json` parsed fields).

---

## 2. Python ssl (OpenSSL) and curl_cffi

`[OBS]` Python is `/Users/aayan/.hermes/cache/scratch/.venv_pytest/bin/python` 3.14.7 with OpenSSL 3.6.4. `curl_cffi` 0.17.1 was installed into a scratch venv (`/Users/aayan/.hermes/cache/scratch/.venv_transport`), never into the repo, and run with `impersonate="safari15_5"` against `https://localhost:<port>` (so SNI is present).

| stack | raw sha256 | normalized sha256 | len |
|---|---|---|---|
| Go plain | `9bb16f74e31e26526c956aff192a27a001b2903ee032911a83f9046fbc9ecf93` | `d051f60c82512f8f3089c3cfd4e707e35014eb9bb2217dc61b566c6eea57a388` | 1531 |
| Go boringcrypto | `b155cb9a2b57eb384b6e791d58a09436100372243f7277bc5d88bd85fecd7e83` | `d051f60c82512f8f3089c3cfd4e707e35014eb9bb2217dc61b566c6eea57a388` | 1531 |
| Python ssl (http.client shape, no ALPN) | `cbb7c721c67f208a03856b0c666ac75ffa151324e6b0d8289cc31757cc17c65e` | `a2e1262f0b7fe657d27b6bb837723a9951ea4ff33ce5b94357d03c323994cbdc` | 1514 |
| Python ssl + ALPN h2 (httpx shape) | `e215e14783953a65ad919eb598f7d5f9bedc2b226bf586cfedb035a1b2f65da5` | `504bafcebed0a52b703049373e5328053fea6851171efb67fc93449b41d32223` | 1532 |
| curl_cffi safari15_5 (BoringSSL) | `fdd13d3790307ba6dc0d3e1d7bb109d0fdb8fe087f14041de91c8127f72b9292` | `c58fce35b2d915997559cf9ad7d60f31c26faf3d77161c5f73b6ff5b74502ab4` | 517 |

Raw hashes are single captures and differ every run because of the random field; the normalized hash is the stable structural identifier. `.bin`/`.txt`/`.json` for each are under `transport-probes/output/`.

---

## 3. Diff table

Compact view. All rows `[OBS]` from `output/*.json`; full generated table is `transport-probes/output/diff-table.md`.

| field | Go crypto/tls (plain = boringcrypto) | Python ssl / OpenSSL 3.6.4 | curl_cffi safari15_5 |
|---|---|---|---|
| Cipher suites (count) | 13 | 17 | 21 |
| Cipher order | 10 ECDHE (AES-GCM/CHACHA/CBC-SHA) then 3 TLS1.3 suites last | 3 TLS1.3 suites **first**, then ECDHE incl. CBC-SHA256, then AES-CCM | GREASE `0xaaaa` first, TLS1.3, ECDHE, RSA static, 3DES |
| Go-only ciphers | `0xc009 0xc00a 0xc013 0xc014` (CBC-SHA) | — | — |
| OpenSSL-only ciphers | — | `0xc023–28` (CBC-SHA256), `0x9f 0x9e 0x6b 0x67` (AES-CCM) | — |
| Extensions (count) | 12 | 11 (no ALPN) / 12 (+ALPN) | 16 |
| Extension order | SNI, ec_point_formats, reneg, EMS, **SCT, status_request**, groups, sigalgs, **sigalgs_cert(0x32)**, ALPN, versions, key_share | reneg, SNI, ec_point_formats, groups, **session_ticket**, **0x16**, EMS, sigalgs, versions, **psk_modes**, key_share | GREASE, SNI, EMS, reneg, groups, ec_point_formats, ALPN, status_request, sigalgs, SCT, key_share, psk_modes, versions, **compress_certificate**, GREASE, **padding** |
| Go-only extensions | `signed_certificate_timestamp(0x12)`, `status_request(0x5)`, `signature_algorithms_cert(0x32)` | — | — |
| OpenSSL-only extensions | — | `session_ticket(0x23)`, `psk_key_exchange_modes(0x2d)`, `0x16` | `padding(0x15)`, `compress_certificate(0x1b)` |
| ALPN | `h2`, `http/1.1` | **none** (http.client); `h2,http/1.1` when httpx sets it | `h2`, `http/1.1` |
| Supported versions | TLS1.3, TLS1.2 | TLS1.3, TLS1.2 | TLS1.3, TLS1.2, TLS1.1, TLS1.0 (+GREASE) |
| Supported groups | `X25519MLKEM768, 0x11eb, 0x11ed, x25519, secp256r1, secp384r1, secp521r1` | `X25519MLKEM768, x25519, secp256r1, x448, secp384r1, secp521r1, ffdhe2048, ffdhe3072` | `GREASE, x25519, secp256r1, secp384r1, secp521r1` |
| Signature algorithms | 13: `0x904-6, rsa_pss_rsae_sha256, ecdsa_p256, ed25519, …`; **no SHA-1** | 27 incl. `ed448`, `rsa_pss_pss_*`, **SHA-1**, CCM | 11 incl. **SHA-1**, Safari order, no ed25519 |
| Key share | `X25519MLKEM768(1216B)`, `x25519(32B)` | same | `x25519(32B)` only (+GREASE) |
| GREASE | no | no | **yes** (cipher, ext, group) |
| Set similarity to Go (Jaccard: cipher / ext / group) | — | 0.43 / 0.53 (0.60 w/ ALPN) / 0.50 | 0.62 / 0.65 / 0.50 |
| Ordered cipher list equal? | — | no | no |
| Extension order equal? | — | no | no |

Concrete differences (≥6): cipher membership and order, extension membership and order, ALPN default, supported groups, signature-algorithm list/order, key-share groups, GREASE presence, SCT/status_request vs session_ticket/psk_modes.

---

## 4. Verdict

**No Python-installable stack reaches the Go fingerprint, and `curl_cffi` is not materially closer in the way that matters.**

- Exact match requires reproducing Go's ordered cipher list, extension set/order, group list, and key-share layout. `ssl`, `httpx`, and `curl_cffi` all fail on ordered equality (`[OBS]`).
- `curl_cffi` has the highest *set* overlap (cipher 0.62, ext 0.65) but it does so by emitting a Safari/BoringSSL fingerprint: GREASE in cipher/ext/group, 197 bytes of padding, `compress_certificate`, Safari signature order, and no MLKEM group. Those are exactly the features a JA3/JA4-style classifier keys on, and none of them occur in Go's ClientHello. Its higher Jaccard is an artifact of overlapping browser-era ECDHE suites, not of Go parity.
- The closest non-GREASE option is **Python `ssl`/OpenSSL with ALPN `h2`**, the surface `AGY_BRIDGE_HTTP=auto` already produces via httpx. It shares the no-GREASE shape, the MLKEM+ x25519 key share, and a TLS1.3+ECDHE family, but still differs on ordered cipher list, extension set/order, groups (x448/ffdhe), signature algorithms, and SCT/status_request.
- Therefore: do **not** add `curl_cffi` to `requirements.txt`. It would add a native dependency to move from "OpenSSL, clearly not Go" to "Safari, clearly not Go". Reaching Go parity needs a Go-shaped TLS stack (uTLS-equivalent), which is not available as a drop-in Python transport; that is a different project, not a dependency swap.

What remains distinguishable for any Python option: ordered cipher suites (`[OBS]`), extension set and order, supported groups, signature algorithms, and GREASE/padding. Under HTTP/2, also the header order below.

---

## 5. HTTP/2 ALPN and header order

`[OBS]` Both `httpx(http2=True)` and Go offer ALPN `h2` on loopback and complete an h2 handshake (`output/h2-go.json`, `output/h2-httpx.json`).

`[OBS]` Header order on the wire for the same POST (all names lowercase per h2; casing is identical):

| position | Go net/http h2 | httpx h2 |
|---|---|---|
| pseudo 1 | `:authority` | `:method` |
| pseudo 2 | `:method` | `:authority` |
| pseudo 3 | `:path` | `:scheme` |
| pseudo 4 | `:scheme` | `:path` |
| regular | `content-type, accept, user-agent, x-goog-api-client, content-length, accept-encoding` | `accept-encoding, content-type, accept, user-agent, x-goog-api-client, content-length` |
| `accept-encoding` value | `gzip` | `gzip, deflate` |

So: ALPN `h2` is reachable by httpx; pseudo-header order and `accept-encoding` position/value differ from Go, and would be visible to an h2-aware server. Header *casing* is not a differentiator (h2 mandates lowercase for both).

---

## Probe inventory

All under `/Users/aayan/code/agy-direct/docs/re/transport-probes/` (new `docs/re/` tree; nothing added to the Python package, tests, `requirements.txt`, or CI):

- `capture.py` — loopback TCP listener + ClientHello parser; writes `.bin`, `.txt` hexdump, `.json`.
- `compare.py` — normalized hashes + markdown diff table.
- `client_go.go`, `go.mod` — minimal Go TLS client (`h2`,`http/1.1` ALPN).
- `client_ssl.py` — Python ssl client (`h2` arg optional).
- `client_curlcffi.py` — curl_cffi impersonation client.
- `h2_probe.py` — loopback HTTP/2 server recording header order.
- `client_h2_go.go`, `client_h2_httpx.py` — same request from Go and httpx.
- `output/*.bin|.txt|.json`, `output/diff-table.md`, `output/h2-*.json` — captured evidence.

Reproduce: build both Go clients, then run each `capture.py`/`h2_probe.py` invocation as recorded in the file headers.

## Not measured / limits

- The app's real ClientHello. All app claims are `[INF]` from the build tag; the binary was not run, per scope.
- Go 1.28-RC vs 1.27.1 ClientHello differences.
- HTTP/2 SETTINGS and priority fingerprint (only header order was captured).
- JA3/JA4 hash values (the raw ordered fields they derive from are in the JSONs; no external tool was used).
- Server-side acceptance: none of this proves Google's edge treats these clients differently; it proves the bytes differ.
