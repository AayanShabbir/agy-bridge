# Accounts and token sources

No secrets here — only which account a token belongs to and what it can reach.
Token files live under `~/.gemini/accounts/`; the OAuth client lives in the
bridge state dir (`oauth_client.json`) and belongs to project `1071006060591`.

## Measured (2026-12-12)

| Token file | Account | id_token issued | Refresh | CloudCode call |
|---|---|---|---|---|
| `personal.json` | `aa***@gmail.com` (no hosted domain) | 2026-10-15 | 200 | **200** |
| `vetafleet.json` | `ve***@gmail.com` (no hosted domain) | 2026-09-10 | 200 | 403 |

`vetafleet.json` refreshes fine but the service rejects the account:
`This service has been disabled in this account`. It cannot be used for
generation regardless of project.

## Project matters more than people expect

With the personal token:

- `aicode-consumers` → 200 (this is what the app sends)
- `veta-507321` → **403** `Cloud Code Private API has not been used in project
  veta-507321 before or it is disabled`

So the bridge's `AGY_BRIDGE_PROJECT` must be `aicode-consumers` for this
account. The launcher (`agy_direct_guard.sh`) was pointing at `veta-507321`,
which produced a 403 on every request.

## Why "refresh" is not the problem

Both refresh tokens return 200 with the client in the bridge state dir. The
bridge refreshes automatically; a refresh token only needs a human login when
Google actually rejects it (revoked, password change, or the client's consent
screen expires). A `401 unauthorized` from the bridge itself is different: it
means the caller omitted `Authorization: Bearer <api_key>`
(`~/.hermes/agy-bridge/state/api_key`), not that Google said no.
