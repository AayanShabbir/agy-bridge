# The app's real ClientHello — measured, not inferred

Earlier passes inferred the app's TLS stack from `go version -m` output and from
the fact that the language server is a Go binary. That inference was wrong, and a
passive capture settles it.

## Method

`sudo tcpdump -i any -s 0 -w /tmp/agy.pcap 'host daily-cloudcode-pa.googleapis.com'`
while the app ran, then TCP reassembly with `scapy` (`PcapReader` + seq-ordered
stream rebuild) and a hand-written ClientHello parser. Nothing was decrypted;
the handshake is cleartext.

Eight distinct flows to the host were reassembled. All eight present the same
profile; the differences between them are only key-share and random bytes.

## Profile

| Field | Value |
|---|---|
| Versions | TLS 1.3, TLS 1.2 |
| Ciphers (13, in order) | `c02b c02f c02c c030 cca9 cca8 c009 c013 c00a c014 1301 1302 1303` |
| Groups | `11ec` X25519MLKEM768, `11eb` MLKEM768, `11ed` MLKEM1024, `18` P-384, `19` P-521, `1d` X25519, `17` P-256 |
| Signature algorithms | `904 905 906 804 403 807 805 806 401 501 601 503 603` |
| ECH | present, ext `0xfe0d`, 314 bytes |
| GREASE | none |
| ALPN | `http/1.1` on 7 of 8 flows; `h2, http/1.1` on one |

The cipher order — ECDHE suites first, TLS 1.3 suites last — is BoringSSL's
default, not Go's (Go puts `1301 1302 1303` first) and not Chromium's either
(Chromium sends GREASE and interleaves differently). ECH and the three ML-KEM
groups are BoringSSL features Go's `crypto/tls` does not emit.

Two artifacts are kept as evidence:

- `output/app-cloudcode-h1.bin` — 1899 B, ALPN `http/1.1` (port 56975)
- `output/app-cloudcode-h2.bin` — 1888 B, ALPN `h2, http/1.1` (port 56890)

## What this overturns

1. **"The app speaks Go's TLS."** False. The binary is Go; its TLS is BoringSSL.
   Google's internal Go toolchain replaces `crypto/tls` with a BoringSSL-backed
   implementation, which is why a public `GOEXPERIMENT=boringcrypto` build does
   not reproduce it — that experiment only swaps primitives, and it was measured
   some passes ago producing a stock Go ClientHello.
2. **"The app uses HTTP/2 to CloudCode."** Mostly false. Seven of eight captured
   flows offer only `http/1.1`. One flow offers `h2, http/1.1`.
3. **The Go sidecar cannot match.** Measured side by side:

| | app | Go 1.28-devel sidecar |
|---|---|---|
| Size | 1899 B | 1590 B |
| Ciphers | 13, BoringSSL order | 16, Go order |
| Groups | 3 ML-KEM + 4 classical | 4 classical |
| ECH | yes | no |
| ALPN | `http/1.1` | `h2, http/1.1` |

No `tls.Config` produces the left column from Go's standard library, because the
extensions and their order are not configurable there.

## What would match

A client that lets every field be chosen: `utls` with a `ClientHelloSpec` built
from this capture (cipher list, curve list, sigalgs, ALPN, extension order).
`curl_cffi` with `impersonate="chrome"` was measured for comparison: 1949 B, 16
ciphers, 19 extensions, ALPN `h2, http/1.1`, no ECH — closer in kind than Go, but
not equal, and not tunable field by field.

Nothing here is committed as a behavioural change yet; the bridge still runs its
current transport selection.
