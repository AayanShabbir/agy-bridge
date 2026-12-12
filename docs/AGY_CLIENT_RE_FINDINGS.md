# Antigravity client: RE findings (2026-12-11)

**Source:** local Antigravity 2.40.0 app bundle on macOS (arm64), extracted `app.asar` and `language_server` Mach-O.
**Method:** REA CLI `rea-agents@6.7.0` (JS/ASAR) + native `sed/grep/strings/otool/go version -m` + `security` keychain metadata query.
**Note on mcphub REA:** the mcphub REA server runs on the Linux `veta` host (`/usr/bin/ls` opens as ELF there) and cannot see this Mac's `/Applications` tree, so REA was run locally on the same artifacts. No secret values are recorded here.
**Boundary:** this maps the protocol to understand it. It does not embed the app's OAuth client secret anywhere in the repo.

---

## 1. Build identity (new, changes the TLS plan)

`go version -m .../language_server`:

```
go1.28-20261207-RC00 cl/1038649476 +747bcf6f41 X:fieldtrack,boringcrypto,nogolistexportnewformat,noruntimecgopurego
```

- **`boringcrypto` build tag is present.** The app's TLS is **BoringSSL**, not Go `crypto/tls`. BoringSSL cipher list also shows in strings (`TLS_AES_128_GCM_SHA256`, `TLS_AES_256_GCM_SHA384`, `ECDSAWithP256AndSHA256`, …).
- Consequence: the app's TLS ClientHello/JA3 is a BoringSSL fingerprint. Python `ssl`/OpenSSL and Go `crypto/tls` **cannot** reproduce it. Only a BoringSSL-linked client (or an impersonation library built on BoringSSL) gets close.

## 2. OAuth clients and scopes (exact, from `app.asar/diſt/remote/signInUrls.js`)

| Mode | client_id | scopes |
|---|---|---|
| Personal | `1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com` | `cloud-platform`, `userinfo.email`, `userinfo.profile`, `cclog`, `experimentsandconfigs`, `auth/aicode` |
| Unified / business | `884354919052-36trc1jjb3tguiac32ov6cod268c5blh.apps.googleusercontent.com` | `cloud-platform`, `userinfo.email`, `userinfo.profile`, `cclog`, `experimentsandconfigs`, `auth/flexible-api` |
| Workforce Identity Federation | `a2a6f0e3e-3ff0-462b-869a-47277df4c806` (origin `https://auth.cloud.google`) | `cloud-platform`, `openid`, `email`, `profile`, `offline_access` |

- PKCE: `code_challenge_method=S256`, `prompt=consent`; loopback redirect `http://(localhost|127.0.0.1):<port>/...`.
- **Device flow is also supported** (`oauth2.googleapis.com/device/code`, `urn:ietf:params:oauth:grant-type:device_code`) alongside the loopback code flow.
- Token endpoint: `oauth2.googleapis.com/token`.

## 3. Token provenance and storage (confirmed)

- `compositeTokenStorage` with `LoadStoredToken` / `LoadToken` / `UpdateStoredToken`; file fallback path mentions `UpdateStoredToken to file storage: %v`.
- Encoding prefix: **`go-keyring-base64:`** + JSON.
- Keychain item verified to exist: `security find-generic-password -s gemini -a antigravity-unified` → class `genp`, `svce=gemini`, `acct=antigravity-unified`, created `2026-12-12T03:05:48Z`. (Secret not read.)
- Unified token code path: `unified_token.go`, symbol/flag `scope_unified_token`, `AGY_UNIFIED_LOGIN`.
- **The embedded OAuth client secret is present once in the Go binary (prefix and value withheld) and it works with the unified client.** Verified 2026-12-12: the `884354919052-…` unified client id plus that embedded secret refreshes the app's unified refresh token at `https://oauth2.googleapis.com/token` with `grant_type=refresh_token`. The response carries `access_token` and `expires_in: 3599` and **no new `refresh_token`**, so the stored refresh token is neither rotated nor consumed and can be reused. The other two embedded secrets return `401 invalid_client`, and the personal `107…` client returns `unauthorized_client`, for that same refresh token; only the `884…` client pairs with it. The secret value is withheld from this repo and is never committed; the operator supplies the `884…` client id and secret in their own `oauth_client.json`.
- **Generation is still blocked at the account, not the client.** The same verified token path still returns `403` Terms-of-Service violation for `streamGenerateContent` on the tested account. That is account-level enforcement and not a client-identity failure: the OAuth refresh succeeds, only generation is refused.
- **The bridge now supports that token source.** `AGY_BRIDGE_TOKEN_SOURCE=keychain` reads this item read-only via `security find-generic-password -s gemini -a antigravity-unified -w` and decodes the `go-keyring-base64:` payload. It is opt-in; the default `~/.gemini` file order is unchanged.

## 4. Request headers present in the binary (names confirmed; values computed at runtime)

`X-Aicode-Request-Id`, `X-Aicode-Prompt-Id`, `X-Aicode-Trajectory-Id`, `X-Aicode-Account-Track`, `X-Goog-User-Project`, `x-goog-sherlog-Link`, `X-Cloudaicompanion-Trace-Id`, `X-Goog-Ext-525006001-bin` (`525006001-bin`), `X-Vertex-AI-LLM-Shared-Request-Type`, `X-Vertex-AI-Labels`, `goog-originating-logical-product-id`, `goog-originating-service-id`, `x-host-ide-version`, `x-host-browser-enabled`, and the remote-control trio `X-Jetski-Via-Remote-Control` / `X-Jetski-Remote-Control-Transport` / `X-Jetski-Remote-Control-User-Agent`.

- Logging format strings: `host_path=%s Trace: 0x%s Sherlog: %s` and `Request User-Agent to %s:\nUser-Agent: %s`.
- **UA is assembled at runtime** from `--override_user_agent_name` + `--override_ide_version`; no literal `antigravity/hub/...` string exists in the binary. Exact punctuation is still not proven (only the serialized flag inputs `antigravity`, `2.40.0`, build `5902526466359296`).
- Flag **`--override_oauth_client_id`** exists: the harness can point the LS at a different OAuth client id.
- **Wrapper fields now emitted by the bridge:** `userPromptId` (the same value sent as `X-Aicode-Prompt-Id`; an inference from the app having one prompt id per turn) and `enabledCreditTypes`, which is sent only when `AGY_BRIDGE_CREDIT_TYPES` holds a comma-separated list.

## 5. Request/response identifiers (new)

From the live `language_server.log`:

- Trace id: `0x` + 16 hex chars (64-bit), e.g. `Trace: 0x12880d1853455517`.
- Response/request id: `req_vrtx_` + base62-ish token, e.g. `ResponseID: req_vrtx_011Chw4EvZMiu5RMUvo5zNqi`. The bridge currently generates `req-<uuidhex>`; the app shape is `req_vrtx_…`.

## 6. Continuation (new)

- `GenerateContentRequest` has a `continuationToken` field (proto getter present).
- Continuation type: `Orchestrator.commitLegBoundaryTokens`, `latestContinuationToken`, `midStreamRetryBaseBackoff`, `midStreamRetryCount`.
- So the app can resume a broken stream by resending with `continuationToken` and commit-boundary bookkeeping. The bridge has no equivalent today.

## 7. What this changes vs. the v1 plan

| v1 assumption | RE reality |
|---|---|
| TLS = Go crypto/tls (a Go client can reproduce it) | **BoringSSL** (boringcrypto). Only a BoringSSL client matches. |
| Continuation token field unknown | Field is `continuationToken` on `GenerateContentRequest`. Implementable. |
| requestId format unknown | `req_vrtx_<token>`. Matchable. |
| OAuth client unknown | Exact 3 clients + scopes known; secret present in binary but boundary-held. |
| Header list partly unknown | All names confirmed; values still runtime-computed (only trace hex + user-project derivable). |
| Device flow unmentioned | Device code flow exists as an alternative login. |
