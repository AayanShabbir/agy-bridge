# agy-bridge

A small, standalone, OpenAI-compatible HTTP bridge to Google's CloudCode
backend. It exposes `/v1/chat/completions` and `/v1/models` on localhost so any
OpenAI-style client can talk to it.

## Read this first

- **Unofficial and unsupported.** This project is not made by, endorsed by, or
  affiliated with Google or Antigravity.
- It calls an **undocumented** endpoint and uses an OAuth client that is not
  issued for this project. Google may change or block it at any time.
- You are responsible for complying with the terms of the account you use. The
  bridge sends requests as that account.
- **Licensing is undecided.** No license is granted yet; do not assume reuse rights.

## Requirements

- Python 3.9 or newer (tested with Python 3.12.13; the test suite also runs on 3.9.6).
- Standard library only for the default HTTP/1.1 path. The upstream transport
  defaults to `AGY_BRIDGE_HTTP=auto`, which uses HTTP/2 when the optional
  `httpx[http2]` dependency is installed and silently falls back to HTTP/1.1
  when it is not (see `requirements.txt`).
- A Google account that already has a CloudCode-backed refresh token on the machine
  (see Setup, step 2).

## Release install and upgrade

No build step or third-party dependencies are required; GitHub release source
archives contain the runnable modules.

1. **Install.** Download and extract the release archive, then keep both runtime
   modules side-by-side in the same directory (for example
   `~/.local/share/agy-bridge-neon`):

   ```sh
   mkdir -p ~/.local/share/agy-bridge-neon
   cp agy_bridge.py agy_tool_schema.py identity.py ~/.local/share/agy-bridge-neon/
   ```

   `agy_bridge.py` imports `agy_tool_schema` and `identity` from the same directory at startup.

2. **Keep local state separate.** Store `oauth_client.json`, `token_cache.json`,
   `signatures.db*`, logs, and dumps in `AGY_BRIDGE_HOME` (default
   `~/.config/agy-bridge`), outside the code directory. If you run this
   alongside another bridge instance, set distinct `AGY_BRIDGE_HOME` and
   `AGY_BRIDGE_PORT` values for each.

3. **Upgrade.** Extract the new release archive, overwrite `agy_bridge.py`,
   `agy_tool_schema.py`, and `identity.py` together in your install directory,
   and restart the bridge. State in `AGY_BRIDGE_HOME` is preserved.

## Setup

1. **Create the config directory.**

   ```sh
   mkdir -p ~/.config/agy-bridge
   chmod 700 ~/.config/agy-bridge
   ```

2. **Provide the OAuth client file.** Create `~/.config/agy-bridge/oauth_client.json`
   with two keys, `client_id` and `client_secret`. Use `config.example.json` as the
   shape, and put your own values in it. Then restrict it:

   ```sh
   chmod 600 ~/.config/agy-bridge/oauth_client.json
   ```

   The bridge will not start a token refresh without this file. It fails with a clear
   error message.

2b. **Choose the token source.** By default the bridge reads refresh tokens from
   the `~/.gemini` files listed in step 3. To use the Antigravity app's own
   unified identity instead, sign in to the app and set:

   ```sh
   AGY_BRIDGE_TOKEN_SOURCE=keychain
   ```

   The bridge then reads the macOS Keychain generic password with service `gemini`
   and account `antigravity-unified` (`security find-generic-password -s gemini -a
   antigravity-unified -w`) and uses that refresh token only; the `~/.gemini` file
   fallbacks are not consulted. `AGY_BRIDGE_TOKEN_FILE` still takes precedence over
   both.

   The app's unified refresh token only refreshes with the app's own `884…` OAuth
   client. Supply that client id and secret yourself in `oauth_client.json` (the file
   is gitignored; never commit it). The secret is embedded in the app binary and is
   deliberately not part of this repo. Generation on an account under
   Terms-of-Service enforcement still returns `403`, which is account-level and not
   an OAuth-client failure (see `docs/AGY_CLIENT_RE_FINDINGS.md` §3).

3. **Refresh token.** By default the bridge reads
   `~/.gemini/jetski-standalone-oauth-token`, then
   `~/.gemini/gemini-credentials.json`, then any `*.json` file in
   `~/.gemini/accounts/`. Set `AGY_BRIDGE_TOKEN_FILE` to pin one file; when it is
   set, the bridge uses only that file and fails rather than silently switching accounts.

4. **Choose the project.** Set `AGY_BRIDGE_PROJECT` to a GCP project owned by
   the account (for example one returned by the app's `SearchGcpProjects`).
   The bridge puts it in the request body and does **not** send
   `X-Goog-User-Project`. Do not use `aicode-consumers`: it is a shared
   free-tier project and returns `USER_PROJECT_DENIED`.

5. **Run the bridge.**

   ```sh
   python3 agy_bridge.py
   ```

   It listens on `127.0.0.1:8794` by default.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `AGY_BRIDGE_HOME` | `~/.config/agy-bridge` | Directory for `oauth_client.json`, the token cache, the signature store, logs, and dumps. |
| `AGY_BRIDGE_PORT` | `8794` | Localhost port to listen on. |
| `AGY_BRIDGE_TOKEN_FILE` | `~/.gemini/jetski-standalone-oauth-token` | Pin one refresh-token file; when set, no account fallback and it outranks `AGY_BRIDGE_TOKEN_SOURCE`. |
| `AGY_BRIDGE_TOKEN_SOURCE` | `file` | `keychain` reads the app's unified refresh token from the macOS Keychain (`gemini` / `antigravity-unified`) and skips the `~/.gemini` fallbacks. |
| `AGY_BRIDGE_THOUGHTS` | `0` | `1` prepends upstream thinking as a `<thought>` block. |
| `AGY_BRIDGE_HTTP` | `auto` | Upstream HTTP mode: `auto` (h2 when `httpx[http2]` is installed, else 1.1), `h2` (httpx HTTP/2, fails loudly without httpx), or `1.1` (stdlib only). `/health` reports the effective mode as `http_mode`. |
| `AGY_BRIDGE_QUOTA_HEADER` | `0` | `1` sends `X-Goog-User-Project` for an owned project. Off by default; it can 403 with `SERVICE_DISABLED`. |
| `AGY_BRIDGE_UA` | app-shaped `antigravity/hub/...` | Override the upstream `User-Agent`. |
| `AGY_BRIDGE_APP_VERSION` | `2.40.0` | Version used in the default `User-Agent`. |
| `AGY_BRIDGE_BUILD` | `5902526466359296` | Build suffix used in the default `User-Agent`. |
| `AGY_BRIDGE_EXTRA_HEADERS` | unset | JSON object of app header name to value for the runtime-only headers (`X-Aicode-Account-Track`, `x-goog-sherlog-Link`, `X-Goog-Ext-525006001-bin`, `X-Vertex-AI-*`, `goog-originating-*`, `X-Jetski-*`). Malformed JSON is ignored with one log line; `Authorization` is dropped. |
| `AGY_BRIDGE_ACCOUNT_TRACK` | `consumer` | Value for `X-Aicode-Account-Track`. The app sends `consumer` on the Hub path (`business` only when the auth scope is `gcp`/`adc`). Set empty to drop the header entirely. |
| `AGY_BRIDGE_VERTEX_HEADERS` | `0` | Vertex/Claude path only. `1` sends `X-Vertex-AI-Labels` (Anthropic-on-Vertex only) and `X-Goog-Ext-525006001-bin` headers, byte-exact to the app. Off by default: a Gemini turn must not carry them. |
| `AGY_BRIDGE_BAIC` | `0` | `1` sends `X-Aicode-Prompt-Id` and the body `userPromptId`. The app does this only on the `business_licensed_enterprise` (BAIC) leg; a consumer Gemini turn uses the default CCPA path and sends neither. |
| `AGY_BRIDGE_SERVICE_TIER` | unset | `flex` or `priority` sends `X-Vertex-AI-LLM-Shared-Request-Type` with that value; anything else (including `standard`) sends nothing. |
| `AGY_BRIDGE_ENV` | `prod` | Selects the stream-id env segment in `X-Goog-Ext-525006001-bin`: `nonprod` uses `env_nonprod`, anything else `env_prod`. |
| `AGY_BRIDGE_API_KEY` | unset | When set (or `api_key` exists in `AGY_BRIDGE_HOME`), require `Authorization: Bearer <key>` on completions. |

Diagnostic dumps are off unless you create the file `DUMPS_ON` inside
`AGY_BRIDGE_HOME`. The dumps can contain your prompts, so keep them private.

## Using it from a client

Point any OpenAI-compatible client at:

```
base_url = http://127.0.0.1:8794/v1
api_key  = any non-empty string by default; if AGY_BRIDGE_API_KEY (or api_key in AGY_BRIDGE_HOME) is set, use that exact value
```

Check it is up:

```sh
curl -s http://127.0.0.1:8794/health
```

`status` is `ok` when a token can be obtained. It is `degraded` otherwise.

## Tests

The tests are offline. They use temporary directories and never read real
credentials or make network calls.

```sh
python3 -m unittest discover -s tests -v
```

## Layout

```
agy_bridge.py          HTTP bridge entrypoint, OAuth, SSE, pooling, request/response mapping (stdlib; optional httpx for HTTP/2)
agy_tool_schema.py     pure OpenAI tool-schema to CloudCode functionDeclarations conversion (stdlib only)
identity.py            wire-identity helpers: User-Agent, correlation headers, project cache
tests/test_bridge.py   offline unit and HTTP tests
tests/test_identity.py offline identity/project-cache tests
config.example.json    shape of oauth_client.json, with placeholder values
.env.example           documented environment variables
```
