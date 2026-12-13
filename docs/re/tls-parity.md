# TLS parity: the sidecar vs the app's captured ClientHello

Companion to `app-clienthello.md` (what the app sends) and `live-capture.md`
(what the app sends at HTTP level). This file records what the sidecar now
emits, what it cannot, and the uTLS experiment that tried to close the gap.

All numbers below are from `docs/re/transport-probes/capture.py`, which records
one ClientHello per client and hashes it after normalising the random fields.

## Current comparison

| | App (BoringSSL) | Sidecar (Go 1.28 + uTLS off) | Python ssl (fallback) |
|---|---|---|---|
| Bytes | 1899 | 1587 | 1514 |
| Cipher suites | 13 | 13 — identical list | 17 |
| Groups | `11ec 11eb 11ed 18 19 1d 17` | identical | adds `0100 0101` (ffdhe) |
| ALPN | `http/1.1` | `http/1.1` (was `h2, http/1.1`) | none |
| Extensions | 12 | 12 | 12 |
| ECH (`fe0d`) | present, GREASE-style | **absent** | absent |
| `signature_algorithms_cert` (`0032`) | absent | **present** | absent |
| Extension order | sn, ec, reneg, ems, sct, ech, status, groups, sigalgs, alpn, versions, key_share | sn, ec, reneg, ems, sct, status, groups, sigalgs, **0x32**, alpn, versions, key_share | sn, ec, reneg, ems, sess_ticket, 0x16, status-free order differs |

After the ALPN fix the sidecar differs from the app by exactly two extensions:
it is missing `ech` (0xfe0d) and carries an extra `0x32`. Every other field —
cipher list, order, group list, order, ALPN, supported versions — matches.

`auto` transport now resolves to the sidecar whenever the binary is present,
because it is the closest match; `1.1` and `h2` remain selectable.

## The uTLS experiment (blocked)

`github.com/refraction-networking/utls` v1.8.2 can parse the captured record
directly — `ClientHelloSpec.FromRaw(record)` returns all 12 extensions typed,
including the app's ECH as `GREASEEncryptedClientHelloExtension`, and uTLS
regenerates that GREASE payload per connection (two runs produced different
normalised hashes, so it is not a static replay).

Two reproducible failures stop it being usable:

1. `FromRaw` yields a `KeyShareExtension` whose shares carry no private key.
   Regenerating them from the captured group list then fails the handshake
   against `daily-cloudcode-pa.googleapis.com:443` with
   `tls: invalid server key share`.
2. Replacing the key share with a single P-384 share moves the failure to
   `tls: CurvePreferences includes unsupported curve` — the app's
   `supported_curves` lists ML-KEM768 (`0x11eb`) and ML-KEM1024 (`0x11ed`),
   which `crypto/tls` in Go 1.28-devel cannot perform (only the hybrid
   `X25519MLKEM768` is implemented).

So the blocker is not uTLS but Go's lack of standalone ML-KEM curves. Until
`crypto/tls` supports them, replaying this exact ClientHello is not possible
without shipping a BoringSSL build, which is far outside a "smallest diff".

## What a passive observer can still tell

With the sidecar: two extension-level facts (no ECH, extra `0x32`) and a 312-byte
size difference, all of which change the JA3/JA4 hash. With the Python fallback:
everything above, plus 4 extra ciphers, an ffdhe group pair, and no ALPN.

Nothing here is load-bearing for the server's view of the *request*; it is
load-bearing for anyone fingerprinting the connection itself.

## BoringSSL behind Go was not enough either (2026-12-12)

Built public BoringSSL (HEAD) and pointed it at the same endpoint with the app's
knobs — strict cipher list, `SSL_CTX_set1_group_ids` with the captured ids,
ALPN `http/1.1`, TLS 1.2–1.3. Measured with the same probe:

| | App | Go sidecar | BoringSSL (public HEAD) |
|---|---|---|---|
| Bytes | 1899 | 1587 | 1503 |
| Ciphers | 13 | 13, same order | 13, **TLS 1.3 suites first** |
| Groups | 11ec 11eb 11ed 18 19 1d 17 | identical | **11ec 1d 17 18** (ML-KEM768/1024 dropped) |
| Extensions | 12 | 12 | **11** |

Public BoringSSL does not advertise standalone ML-KEM768/1024, reorders the
cipher list (1.3 suites first, where the app sends them last), and adds
`session_ticket`/`psk_modes` while omitting `sct`, `status_request` and ECH.

So the app's hello is not the default output of any public stack: it comes from
Google's internal BoringSSL build with that curve set and that cipher order.
Reproducing it byte-for-byte would mean shipping that build, not a public one.

**Decision:** keep the Go sidecar. It matches ciphers, cipher order, groups,
group order and ALPN exactly, and differs by two extensions (no ECH, extra
`0x32`). Public BoringSSL is strictly further away on four axes.
