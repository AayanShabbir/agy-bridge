#!/usr/bin/env python3
"""agy_bridge.py — Standalone OpenAI-compatible bridge to Google's CloudCode
backend (Code Assist API), bypassing the Antigravity app entirely.

Request protocol (as observed against the CloudCode endpoint):
  POST https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse
  Headers:
    Authorization: Bearer <consumer OAuth access token>
    User-Agent: antigravity/hub/2.40.0 (aidev_client; os_type=darwin; arch=arm64; cl=5902526466359296)
    Content-Type: application/json
  Body: {"project":"aicode-consumers","requestId":"...","request":{"contents":[...],
         "systemInstruction":{...},"tools":[...]?,"generationConfig":{"thinkingConfig":
         {"includeThoughts":true,"thinkingBudget":-1,"thinkingLevel":"LOW"}},"sessionId":...},
         "model":"gemini-3.8-flash-high","userAgent":"antigravity","requestType":"agent"}

Auth: refresh token read from ~/.gemini/jetski-standalone-oauth-token (override with
AGY_BRIDGE_TOKEN_FILE), or, when AGY_BRIDGE_TOKEN_SOURCE=keychain, from the macOS
Keychain item service 'gemini' / account 'antigravity-unified'. Refreshed against
oauth2.googleapis.com using the OAuth client JSON at $AGY_BRIDGE_HOME/oauth_client.json
(chmod 600; you supply it, see README.md).

Serves: GET /health, GET /v1/models, POST /v1/chat/completions (stream + non-stream)
OpenAI-compatible, SSE chunked. Thinking frames are exposed as a separate <thought>
prefix only when asked (AGY_BRIDGE_THOUGHTS=1), otherwise skipped.
"""
from collections import OrderedDict
from datetime import datetime
import atexit, base64, gzip, hashlib, hmac, http.client, importlib.util, io, ipaddress, json, os, re, shutil, socket, sqlite3, ssl, struct, subprocess, sys, tempfile, threading, time, urllib.error, urllib.parse, urllib.request, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import app_prompt
import identity
from agy_tool_schema import (
    claude_safe_schema as _claude_safe_schema,
    clean_cc_tools as _clean_cc_tools,
    clean_schema as _clean_schema,
)

# ---- Configuration & model catalog ----

# Config dir holds oauth_client.json, token_cache.json, signatures.db, logs and dumps.
def _config_dir(env=None):
    """Resolve the bridge state dir from AGY_BRIDGE_HOME (default ~/.config/agy-bridge)."""
    env = os.environ if env is None else env
    return os.path.expanduser(env.get("AGY_BRIDGE_HOME") or os.path.join("~", ".config", "agy-bridge"))

HOME = os.path.expanduser("~")
PORT = int(os.environ.get("AGY_BRIDGE_PORT", "8794"))
CONFIG_DIR = _config_dir()
OAUTH_FILE = os.path.join(CONFIG_DIR, "oauth_client.json")
TOKEN_CACHE = os.path.join(CONFIG_DIR, "token_cache.json")
TOKEN_FILE = os.path.expanduser(os.environ.get("AGY_BRIDGE_TOKEN_FILE") or os.path.join(HOME, ".gemini", "jetski-standalone-oauth-token"))
HOST = "daily-cloudcode-pa.googleapis.com"
PROJECT = "aicode-consumers"
UA = identity.user_agent()
PROJECT_CACHE = os.path.join(CONFIG_DIR, "load_code_assist.json")
_PROJECT_CACHE = {}
_PROJECT_LOCK = threading.Lock()
_TOKEN_SOURCE = ""


def _token_key():
    path = _TOKEN_SOURCE or TOKEN_FILE
    try:
        st = os.stat(path)
        return f"{path}:{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return path
# Fallback only, used if the live catalog fetch fails. Advertised catalog is
# restricted to Gemini 3.8 Flash, Claude Sonnet/Opus 5.5, Gemini 4 Argon, Hydrogen and Neon.
STATIC_MODELS = ["gemini-4-argon", "gemini-4-argon-high", "gemini-4-argon-medium", "gemini-4-argon-low",
                 "gemini-4-hydrogen-low", "gemini-4-hydrogen-medium", "gemini-4-hydrogen-high", "gemini-4-hydrogen-xhigh",
                 "gemini-4-hydrogen-tiered-high", "gemini-4-hydrogen-tiered-xhigh", "gemini-4-hydrogen-sonar",
                 "gemini-4-neon-low", "gemini-4-neon-medium", "gemini-4-neon-high", "gemini-4-neon-xhigh",
                 "gemini-3.8-flash-high", "gemini-3.8-flash-medium", "gemini-3.8-flash-low", "gemini-3.8-flash-tiered",
                 "claude-sonnet-5-5", "claude-sonnet-5-5-high", "claude-sonnet-5-5-medium", "claude-sonnet-5-5-low",
                 "claude-opus-5-5", "claude-opus-5-5-high", "claude-opus-5-5-medium", "claude-opus-5-5-low"]
MODELS = list(STATIC_MODELS)  # fallback; replaced by the live upstream catalog
MODELS_REFRESH_S = 6 * 3600
_MODELS_LOCK = threading.Lock()
# id -> {model_enum, max_output_tokens, model_provider}; same lifetime as MODELS.
_CATALOG = {}
MQUERY_MODEL_IDS = []
CATALOG_PREFIXES = ("gemini-3.8-flash", "claude-sonnet-5-5", "claude-opus-5-5", "gemini-4-argon", "gemini-4-hydrogen", "gemini-4-neon", "gemini-helium")

def catalog_id_allowed(mid):
    """Picker/catalog allowlist. Unlisted request ids still pass through to upstream."""
    m = (mid or "").lower()
    if not m or "disabled" in m:
        return False
    return m.startswith(CATALOG_PREFIXES)

def get_project(refresh=False):
    """Return the owned GCP project (AGY_BRIDGE_PROJECT), cached loadCodeAssist project otherwise."""
    override = os.environ.get("AGY_BRIDGE_PROJECT", "").strip()
    if override:
        return override
    now = time.time()
    with _PROJECT_LOCK:
        if not refresh and _PROJECT_CACHE.get("project") and now < _PROJECT_CACHE.get("expires", 0):
            return _PROJECT_CACHE["project"]
    token_key = _token_key()
    cached = None if refresh else identity.load_project_cache(PROJECT_CACHE, token_key)
    if cached:
        with _PROJECT_LOCK:
            _PROJECT_CACHE.update(cached)
        return cached["project"]
    if not refresh:
        return PROJECT  # background _project_loop refreshes; never block a completion
    try:
        data = _cloud_post(
            "/v1internal:loadCodeAssist",
            {},
            headers=identity.headers(get_access_token(), None, identity.request_id()),
            timeout=30,
        )
        project = identity.parse_project(data) or PROJECT
        tier = ""
        current = data.get("currentTier") if isinstance(data, dict) else None
        if isinstance(current, dict):
            tier = current.get("name") or current.get("id") or ""
        cache = identity.save_project_cache(PROJECT_CACHE, project, tier, token_key=token_key)
        with _PROJECT_LOCK:
            _PROJECT_CACHE.update(cache)
        return project
    except Exception as e:
        logerr(f"loadCodeAssist failed: {e}")
        with _PROJECT_LOCK:
            _PROJECT_CACHE.update({"project": PROJECT, "tier": "", "expires": time.time() + 60, "source": "fallback"})
        return PROJECT


def _project_loop():
    while True:
        get_project(refresh=True)
        with _PROJECT_LOCK:
            delay = 60 if _PROJECT_CACHE.get("source") == "fallback" else 3600
        time.sleep(delay)


def _catalog_entry(entry):
    if not isinstance(entry, dict):
        return None
    cap = entry.get("maxOutputTokens")
    if isinstance(cap, bool) or not isinstance(cap, (int, float)) or not cap:
        cap = None
    return {
        "model_enum": entry.get("model") or "",
        "max_output_tokens": int(cap) if cap else None,
        "model_provider": entry.get("modelProvider") or "",
        "display_name": entry.get("displayName") or "",
    }


def _catalog_meta(model_id):
    with _MODELS_LOCK:
        hit = _CATALOG.get(model_id)
        return dict(hit) if hit else None


def _provider_flags(provider):
    """(used_claude, non_gemini) from modelProvider, or None when the catalog has none."""
    p = (provider or "").upper()
    if not p:
        return None
    if "ANTHROPIC" in p:
        return True, True
    if "GOOGLE" in p:
        return False, False
    return False, True


def fetch_upstream_models():
    """Model IDs AGY currently serves (fetchAvailableModels), image-only models excluded.

    Also caches per-model enum, maxOutputTokens and modelProvider, plus mqueryModelIds.
    """
    project = get_project()
    data = _cloud_post(
        "/v1internal:fetchAvailableModels",
        {"project": project},
        headers=identity.headers(get_access_token(), project, identity.request_id()),
        timeout=30,
    )
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, dict):
        models = {}
    ids, meta = set(), {}
    for mid, entry in models.items():
        if not isinstance(mid, str) or "image" in mid or mid.startswith(("chat_", "tab_")):
            continue
        ids.add(mid)
        parsed = _catalog_entry(entry)
        if parsed:
            meta[mid] = parsed
    if len(ids) < 3:
        raise RuntimeError(f"catalog too small ({len(ids)} ids)")
    ids |= set(MODEL_ALIASES)  # alias names clients already use stay listed
    ids |= set(STATIC_MODELS)
    ids = sorted(m for m in ids if catalog_id_allowed(m))
    mquery = data.get("mqueryModelIds") if isinstance(data, dict) else None
    if not isinstance(mquery, list):
        mquery = []
    with _MODELS_LOCK:
        _CATALOG.clear()
        _CATALOG.update(meta)
        MQUERY_MODEL_IDS[:] = [x for x in mquery if isinstance(x, str)]
    return ids

def refresh_models():
    global MODELS
    try:
        ids = fetch_upstream_models()
        with _MODELS_LOCK:
            MODELS = ids
        print(f"models refreshed from upstream: {len(ids)}", flush=True)
    except Exception as e:
        print(f"models refresh failed, keeping {len(MODELS)} entries: {e}", flush=True)

def _models_loop():
    while True:
        time.sleep(MODELS_REFRESH_S)
        refresh_models()

MODEL_ALIASES = {
    "gemini-4-argon": "gemini-4-argon-medium",
    "claude-sonnet-5-5-low": "claude-sonnet-5-5-low",
    "claude-sonnet-5-5-medium": "claude-sonnet-5-5-medium",
    "claude-sonnet-5-5-high": "claude-sonnet-5-5-high",
    "claude-sonnet-5-5": "claude-sonnet-5-5-medium",
    "claude-opus-5-5": "claude-opus-5-5-medium",
}

# Request-body capture for diagnosis: `touch $AGY_BRIDGE_HOME/DUMPS_ON` writes every
# outgoing upstream payload to dumps/ (checked live per request, so no restart to toggle).
DUMP_DIR = os.path.join(CONFIG_DIR, "dumps")
DUMP_SENTINEL = os.path.join(CONFIG_DIR, "DUMPS_ON")

# Thinking models REQUIRE a thinkingBudget upstream or the request is rejected/wedges.
THINKING_BUDGET = {"gemini-3.1-pro-low": 300}
THINKING = os.environ.get("AGY_BRIDGE_THOUGHTS", "0") == "1"
SSE_KEEPALIVE_INTERVAL = 10.0
MAX_BODY_BYTES = 32 * 1024 * 1024

def logerr(msg):
    try:
        with open(os.path.join(CONFIG_DIR, "bridge.err.log"), "a") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass

_STATS = {'requests': 0, 'last_ts': 0, 'errors': 0}
_STATS_LOCK = threading.Lock()

_tok_lock = threading.Lock()
_tok_refresh_lock = threading.Lock()

# ---- Thought signature store (in-memory LRU + SQLite WAL) ----

# Google requires a thoughtSignature on every functionCall round-trip, but OpenAI-format
# clients (Hermes) don't know it exists. Cache signatures by tool_call id when we emit
# them, and re-inject them when the client sends the tool result back. Transparent.
SIG_CACHE = OrderedDict()
SIG_CACHE_MAX = 4096
SIG_LOCK = threading.Lock()
_SIG_DB_LOCK = threading.Lock()
_SIG_CONN = None
_SIG_CONN_PATH = None
SIG_DB = os.path.join(CONFIG_DIR, "signatures.db")

def _sig_db():
    global _SIG_CONN, _SIG_CONN_PATH
    if _SIG_CONN is not None and _SIG_CONN_PATH == SIG_DB:
        return _SIG_CONN
    if _SIG_CONN is not None:
        try:
            _SIG_CONN.close()
        except Exception:
            pass
        _SIG_CONN = None
    db_dir = os.path.dirname(SIG_DB)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    con = sqlite3.connect(SIG_DB, timeout=10, check_same_thread=False)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute("CREATE TABLE IF NOT EXISTS sigs (id TEXT PRIMARY KEY, sig TEXT NOT NULL, ts REAL NOT NULL)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_sigs_ts ON sigs(ts)")
        con.commit()
    except Exception:
        con.close()
        raise
    _SIG_CONN = con
    _SIG_CONN_PATH = SIG_DB
    return _SIG_CONN

def _sig_close():
    global _SIG_CONN, _SIG_CONN_PATH
    with _SIG_DB_LOCK:
        if _SIG_CONN is not None:
            try:
                _SIG_CONN.close()
            except Exception:
                pass
            _SIG_CONN = None
            _SIG_CONN_PATH = None

atexit.register(_sig_close)

def _sig_cache_set(tc_id, sig):
    with SIG_LOCK:
        if tc_id in SIG_CACHE:
            SIG_CACHE.move_to_end(tc_id)
        SIG_CACHE[tc_id] = sig
        while len(SIG_CACHE) > SIG_CACHE_MAX:
            SIG_CACHE.popitem(last=False)

def sig_put(tc_id, sig):
    """Persist a thoughtSignature so it survives bridge restarts.
    In-memory alone is NOT enough: a restart mid-conversation loses every
    signature and the next tool-result turn fails upstream with 400."""
    if not tc_id or not sig: return
    _sig_cache_set(tc_id, sig)
    try:
        with _SIG_DB_LOCK:
            con = _sig_db()
            con.execute("INSERT OR REPLACE INTO sigs (id, sig, ts) VALUES (?,?,?)", (tc_id, sig, time.time()))
            con.commit()
    except Exception:
        pass

def sig_put_batch(pairs):
    rows = [(tc_id, sig, time.time()) for tc_id, sig in pairs if tc_id and sig]
    if not rows:
        return
    for tc_id, sig, _ in rows:
        _sig_cache_set(tc_id, sig)
    try:
        with _SIG_DB_LOCK:
            con = _sig_db()
            con.executemany("INSERT OR REPLACE INTO sigs (id, sig, ts) VALUES (?,?,?)", rows)
            con.commit()
    except Exception:
        pass

def sig_get(tc_id):
    with SIG_LOCK:
        v = SIG_CACHE.get(tc_id)
        if v is not None:
            SIG_CACHE.move_to_end(tc_id)
            return v
    try:
        with _SIG_DB_LOCK:
            con = _sig_db()
            row = con.execute("SELECT sig FROM sigs WHERE id=?", (tc_id,)).fetchone()
        if row:
            _sig_cache_set(tc_id, row[0])
            return row[0]
    except Exception:
        pass
    return ""

def sig_prune(max_age_days=7):
    cutoff = time.time() - (max_age_days * 86400)
    try:
        with _SIG_DB_LOCK:
            con = _sig_db()
            cur = con.execute("DELETE FROM sigs WHERE ts < ?", (cutoff,))
            con.commit()
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            return cur.rowcount
    except Exception:
        return 0

# ---- OAuth credentials & access token cache ----

_tok = {"access_token": None, "expires": 0}

def _refresh_token_from(path):
    try:
        with open(path) as f:
            data = json.load(f)
        tok = data.get("token") if isinstance(data, dict) else None
        rt = tok.get("refresh_token") if isinstance(tok, dict) else None
        return rt or (data.get("refresh_token") if isinstance(data, dict) else "") or ""
    except Exception:
        return ""


KEYCHAIN_SERVICE = "gemini"
KEYCHAIN_ACCOUNT = "antigravity-unified"


def _keyring_token(raw):
    """Parse a keychain value ('go-keyring-base64:' JSON or plain JSON) into a dict."""
    raw = (raw or "").strip()
    if raw.startswith("go-keyring-base64:"):
        raw = base64.b64decode(raw[len("go-keyring-base64:"):]).decode("utf-8", "replace")
    data = json.loads(raw)
    return data if isinstance(data, dict) else {}


def _refresh_token_from_keyring(raw):
    data = _keyring_token(raw)
    tok = data.get("token") if isinstance(data.get("token"), dict) else {}
    return tok.get("refresh_token") or data.get("refresh_token") or ""


def _keychain_refresh_token():
    """Read the app's unified refresh token from the macOS Keychain."""
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", KEYCHAIN_ACCOUNT, "-w"],
            capture_output=True, text=True, timeout=15,
        )
    except Exception as e:
        raise RuntimeError(f"Keychain read failed ({e}); set AGY_BRIDGE_TOKEN_FILE instead") from None
    if out.returncode != 0:
        raise RuntimeError(
            f"No Keychain item for service '{KEYCHAIN_SERVICE}', account '{KEYCHAIN_ACCOUNT}' "
            "(sign in to the Antigravity app, or set AGY_BRIDGE_TOKEN_FILE)")
    rt = _refresh_token_from_keyring(out.stdout)
    if not rt:
        raise RuntimeError(f"Keychain item '{KEYCHAIN_ACCOUNT}' has no refresh_token")
    return rt


def token_source():
    """Reported source: 'keychain' only when opted in and no token file pins one."""
    if os.environ.get("AGY_BRIDGE_TOKEN_FILE"):
        return "file"
    return "keychain" if (os.environ.get("AGY_BRIDGE_TOKEN_SOURCE") or "").strip().lower() == "keychain" else "file"


def load_refresh_token():
    global _TOKEN_SOURCE
    explicit = os.environ.get("AGY_BRIDGE_TOKEN_FILE")
    if not explicit and token_source() == "keychain":
        rt = _keychain_refresh_token()
        if _TOKEN_SOURCE != "keychain":
            logerr("token source: keychain (antigravity-unified)")
        _TOKEN_SOURCE = "keychain"
        return rt
    candidates = [TOKEN_FILE] if explicit else [
        TOKEN_FILE,
        os.path.join(HOME, ".gemini", "gemini-credentials.json"),
    ]
    for p in candidates:
        if os.path.exists(p):
            rt = _refresh_token_from(p)
            if rt:
                if p != _TOKEN_SOURCE:
                    logerr(f"token source: {os.path.basename(p)}")
                _TOKEN_SOURCE = p
                return rt
    if explicit:
        raise RuntimeError(f"AGY_BRIDGE_TOKEN_FILE has no refresh_token: {TOKEN_FILE}")
    accounts_dir = os.path.join(HOME, ".gemini", "accounts")
    if os.path.isdir(accounts_dir):
        for fname in sorted(os.listdir(accounts_dir)):
            if fname.endswith(".json"):
                p = os.path.join(accounts_dir, fname)
                rt = _refresh_token_from(p)
                if rt:
                    if p != _TOKEN_SOURCE:
                        logerr(f"token source: {os.path.basename(p)}")
                    _TOKEN_SOURCE = p
                    return rt
    raise RuntimeError("No valid Google OAuth refresh token found in ~/.gemini/")

def load_oauth_client():
    try:
        with open(OAUTH_FILE) as f:
            client = json.load(f)
    except FileNotFoundError:
        raise RuntimeError(f"OAuth client file not found: {OAUTH_FILE} (see README.md, Setup)") from None
    if not isinstance(client, dict) or not client.get("client_id") or not client.get("client_secret"):
        raise RuntimeError(f"{OAUTH_FILE} must be a JSON object with 'client_id' and 'client_secret' keys")
    return client

def _invalidate_token(expected_token=None):
    with _tok_lock:
        if expected_token is not None and _tok.get("access_token") not in (None, expected_token):
            return
        _tok["access_token"] = None
        _tok["expires"] = 0
        try:
            os.unlink(TOKEN_CACHE)
        except OSError:
            pass
        with _PROJECT_LOCK:
            _PROJECT_CACHE.clear()
        try:
            os.unlink(PROJECT_CACHE)
        except OSError:
            pass

def get_access_token():
    with _tok_lock:
        if _tok["access_token"] and time.time() < _tok["expires"] - 120:
            return _tok["access_token"]
        try:
            with open(TOKEN_CACHE) as f:
                cached = json.load(f)
            if time.time() < cached.get("expires", 0) - 120:
                _tok.update(cached)
                return cached["access_token"]
        except Exception:
            pass
    # Single-flight: one refresh, other callers wait and then reuse the token.
    with _tok_refresh_lock:
        with _tok_lock:
            if _tok["access_token"] and time.time() < _tok["expires"] - 120:
                return _tok["access_token"]
        client = load_oauth_client()
        rt = load_refresh_token()
        data = urllib.parse.urlencode({
            "client_id": client["client_id"], "client_secret": client["client_secret"],
            "refresh_token": rt, "grant_type": "refresh_token"}).encode()
        req = urllib.request.Request("https://oauth2.googleapis.com/token", data=data, method="POST")
        with urllib.request.urlopen(req, timeout=30) as r:
            o = json.load(r)
        tok = {"access_token": o["access_token"], "expires": time.time() + o.get("expires_in", 3600)}
        with _tok_lock:
            _tok.update(tok)
        tmp_path = None
        try:
            cache_dir = os.path.dirname(TOKEN_CACHE) or "."
            os.makedirs(cache_dir, exist_ok=True)
            with tempfile.NamedTemporaryFile("w", dir=cache_dir, prefix=".token_cache_", suffix=".tmp", delete=False) as tf:
                tmp_path = tf.name
                json.dump(tok, tf)
            os.replace(tmp_path, TOKEN_CACHE)
            os.chmod(TOKEN_CACHE, 0o600)
        except Exception:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        return tok["access_token"]

# ---- SSE stream parser ----

def _parse_sse_frame(frame_bytes):
    data_lines = []
    for line in frame_bytes.splitlines():
        if line.startswith(b"data:"):
            val = line[5:]
            if val.startswith(b" "):
                val = val[1:]
            data_lines.append(val)
    if not data_lines:
        return None
    payload = b"\n".join(data_lines).strip()
    if not payload.startswith(b"{"):
        return None
    try:
        return json.loads(payload)
    except Exception:
        return None

def parse_sse_stream(resp):
    """Incremental O(N) SSE reader from a file-like response."""
    buf = bytearray()
    scan_from = 0
    read_fn = resp.read1 if hasattr(resp, "read1") else resp.read
    while True:
        try:
            chunk = read_fn(65536)
        except (ConnectionResetError, BrokenPipeError, http.client.IncompleteRead, ssl.SSLError, TimeoutError) as e:
            yield {"_agy_stream_error": f"{type(e).__name__}: {e}"}
            return
        if not chunk:
            break
        buf.extend(chunk)
        pos = 0
        while True:
            i_crlf = buf.find(b"\r\n\r\n", scan_from)
            i_lf = buf.find(b"\n\n", scan_from)
            if i_crlf != -1 and (i_lf == -1 or i_crlf < i_lf):
                sep_idx, sep_len = i_crlf, 4
            elif i_lf != -1:
                sep_idx, sep_len = i_lf, 2
            else:
                scan_from = max(pos, len(buf) - 3)
                break
            obj = _parse_sse_frame(buf[pos:sep_idx])
            if obj is not None:
                yield obj
            pos = sep_idx + sep_len
            scan_from = pos
        if pos:
            del buf[:pos]
            scan_from = max(0, scan_from - pos)
    if buf:
        obj = _parse_sse_frame(buf)
        if obj is not None:
            yield obj

# ---- Keep-alive HTTP pool & CloudCode upstream transport ----

_POOL = []
_POOL_LOCK = threading.Lock()
_POOL_MAX = 8
_POOL_IDLE_TTL = 55.0
# Upstream HTTP mode: "auto" (default: h2 when httpx is installed, else 1.1), "1.1", "h2",
# "go" (Go sidecar; opt-in, falls back to auto when the binary is absent).
_HTTP_MODE = (os.environ.get("AGY_BRIDGE_TRANSPORT") or os.environ.get("AGY_BRIDGE_HTTP") or "auto").strip().lower()
# Emit Go's h2 pseudo-header order from httpcore (docs/re/h2-order.md).
# On by default; 0/false/no/off opts out.
def _h2_go_order_from_env(env=None):
    env = os.environ if env is None else env
    return (env.get("AGY_BRIDGE_H2_GO_ORDER") or "").strip().lower() not in ("0", "false", "no", "off")


_H2_GO_ORDER = _h2_go_order_from_env()
_H2_ORDER_STATE = None
_HTTP2_AVAILABLE = None


def _http2_available():
    """True when httpx is importable; auto degrades silently to 1.1 when it is not."""
    global _HTTP2_AVAILABLE
    if _HTTP2_AVAILABLE is None:
        try:
            import httpx  # noqa: F401
            _HTTP2_AVAILABLE = True
        except ImportError:
            _HTTP2_AVAILABLE = False
    return _HTTP2_AVAILABLE


def _effective_http_mode():
    """Mode that will actually be attempted: auto resolves to h2 or 1.1, go to go when built."""
    if _HTTP_MODE == "auto":
        # The app speaks HTTP/1.1 to CloudCode (docs/re/live-capture.md). Prefer the
        # Go sidecar when it is built: its ClientHello is the app's minus ECH, and Go
        # also gives the app's header order for free. Falls back to stdlib 1.1.
        return "go" if _sidecar_path() else "1.1"
    if _HTTP_MODE == "go":
        return "go" if _sidecar_path() else ("h2" if _http2_available() else "1.1")
    return _HTTP_MODE
_RETRYABLE_NET = (
    http.client.RemoteDisconnected,
    BrokenPipeError,
    ConnectionResetError,
    ssl.SSLEOFError,
    TimeoutError,
    http.client.CannotSendRequest,
    http.client.BadStatusLine,
)

def _pool_get(timeout):
    now = time.monotonic()
    stale = []
    chosen = None
    with _POOL_LOCK:
        while _POOL:
            conn, ts = _POOL.pop()
            if now - ts > _POOL_IDLE_TTL:
                stale.append(conn)
                continue
            chosen = conn
            break
    for c in stale:
        _pool_close(c)
    if chosen is not None:
        chosen.timeout = timeout
        if chosen.sock is not None:
            chosen.sock.settimeout(timeout)
        return chosen, True
    return http.client.HTTPSConnection(HOST, timeout=timeout), False

def _pool_put(conn):
    if conn is None or conn.sock is None:
        return
    try:
        conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception:
        pass
    evicted = None
    with _POOL_LOCK:
        if len(_POOL) < _POOL_MAX:
            _POOL.append((conn, time.monotonic()))
            return
        evicted = conn
    _pool_close(evicted)

def _pool_close(conn):
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass

class _PooledResponse:
    def __init__(self, conn, resp):
        self._conn = conn
        self._resp = resp
        self._eof = False
        self._done = False
        self.status = resp.status
        self.reason = resp.reason
        self.headers = resp.headers

    def _finish(self):
        if self._done:
            return
        self._done = True
        if self._eof and self._resp.isclosed() and not self._resp.will_close:
            _pool_put(self._conn)
        else:
            try:
                self._resp.close()
            except Exception:
                pass
            _pool_close(self._conn)
        self._conn = None

    def read1(self, n=65536):
        try:
            data = self._resp.read1(n)
        except Exception:
            self._eof = False
            self._finish()
            raise
        if not data or self._resp.isclosed():
            self._eof = True
            self._finish()
        return data

    def read(self, n=-1):
        try:
            data = self._resp.read(n)
        except Exception:
            self._eof = False
            self._finish()
            raise
        if n is None or n < 0 or not data or self._resp.isclosed():
            self._eof = True
            self._finish()
        return data

    def close(self):
        self._finish()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

def _maybe_gzip(body_bytes, headers):
    """The app sends request bodies uncompressed (live capture: 142 KB with no
    Content-Encoding), so we do too — a header the client never sends is a
    positive forgery signal. Kept as a hook so call sites stay unchanged."""
    return body_bytes, dict(headers or {})

def _with_gzip_accept(hdrs):
    """Go's net/http sends exactly `gzip`; httpx would add deflate/br/zstd."""
    out = {k: v for k, v in (hdrs or {}).items() if k.lower() != "accept-encoding"}
    out["Accept-Encoding"] = "gzip"
    return out

def _maybe_gunzip(data):
    """We ask for gzip to look like the app, so we have to undo it ourselves:
    Go only auto-decompresses when *it* added the header, and urllib never does."""
    if data[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(data)
        except Exception:
            return data
    return data

def _cloud_request(method, path, body_bytes, headers, timeout):
    hdrs = _with_gzip_accept(headers)
    hdrs["Connection"] = "keep-alive"
    for attempt in range(2):
        conn, reused = _pool_get(timeout)
        try:
            if getattr(conn, "sock", None) is None and hasattr(conn, "connect"):
                conn.connect()
                if getattr(conn, "sock", None) is not None:
                    try:
                        conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    except Exception:
                        pass
            conn.request(method, path, body=body_bytes, headers=hdrs)
            resp = conn.getresponse()
            return conn, resp
        except _RETRYABLE_NET:
            _pool_close(conn)
            if reused and attempt == 0:
                continue
            raise
        except Exception:
            _pool_close(conn)
            raise
    raise RuntimeError("unreachable")

def _cloud_post_raw(path, body_bytes, headers=None, timeout=30):
    body_bytes, hdrs = _maybe_gzip(body_bytes, headers)
    conn, resp = _cloud_request("POST", path, body_bytes, hdrs, timeout)
    try:
        raw = _maybe_gunzip(resp.read())
    except Exception:
        _pool_close(conn)
        raise
    if resp.will_close:
        _pool_close(conn)
    else:
        _pool_put(conn)
    return resp.status, resp.reason, resp.headers, raw

def encode_json(obj):
    """Upstream JSON body: compact, or spaced like protojson when the build is odd."""
    raw = json.dumps(obj, separators=(",", ":")).encode()
    return identity.space_json(raw) if identity.spaced_json() else raw


def _cloud_post(path, payload, headers=None, timeout=30):
    body = encode_json(payload) if not isinstance(payload, (bytes, bytearray)) else bytes(payload)
    hdrs = {"User-Agent": UA, "Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    status, reason, resp_hdrs, raw = _cloud_post_raw(path, body, headers=hdrs, timeout=timeout)
    if status >= 400:
        raise urllib.error.HTTPError(f"https://{HOST}{path}", status, reason, resp_hdrs, io.BytesIO(raw))
    return json.loads(raw)

class _H2Response:
    """File-like adapter over an httpx streaming response (read1/read/close)."""

    def __init__(self, client, resp, it):
        self._client = client
        self._resp = resp
        self._it = it
        self._buf = bytearray()
        self._done = False
        self.status = resp.status_code
        self.headers = resp.headers

    def read1(self, n=65536):
        while len(self._buf) < n and not self._done:
            try:
                self._buf.extend(next(self._it))
            except StopIteration:
                self._done = True
            except Exception:
                self._done = True
                raise
        if not self._buf:
            return b""
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def read(self, n=-1):
        out = bytearray()
        while True:
            chunk = self.read1(65536)
            if not chunk:
                break
            out.extend(chunk)
        return bytes(out)

    def close(self):
        try:
            self._resp.close()
        finally:
            self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def _h2_stream(path, body_bytes, headers, timeout):
    """One streaming POST over httpx HTTP/2. No default UA; no proxy trust."""
    import httpx

    _ensure_h2_go_order()
    hdrs = _with_gzip_accept(headers)
    hdrs.pop("Connection", None)
    client = httpx.Client(http2=True, trust_env=False, timeout=timeout)
    try:
        req = client.build_request("POST", f"https://{HOST}{path}", content=body_bytes, headers=hdrs)
        resp = client.send(req, stream=True)
        if resp.status_code >= 400:
            raw = _maybe_gunzip(resp.read())
            status, reason, rh = resp.status_code, resp.reason_phrase, dict(resp.headers)
            resp.close()
            client.close()
            raise urllib.error.HTTPError(f"https://{HOST}{path}", status, reason, rh, io.BytesIO(raw))
        return _H2Response(client, resp, resp.iter_bytes())
    except urllib.error.HTTPError:
        raise
    except Exception:
        client.close()
        raise


_SIDECAR_NAME = "agy-sidecar"
# Pool of sidecar processes: one request per process at a time, but parallel
# requests no longer queue behind a single global lock.
_SIDECAR_POOL_MAX = max(1, int(os.environ.get("AGY_BRIDGE_SIDECAR_POOL", "4") or 4))
_SIDECAR_IDLE = []
_SIDECAR_LIVE = 0
_SIDECAR_COND = threading.Condition()
_SIDECAR_WARNED = False


class _SidecarUnavailable(RuntimeError):
    """The sidecar is missing or could not be started; caller may fall back."""


def _sidecar_path():
    """AGY_BRIDGE_SIDECAR, else sidecar/agy-sidecar next to the repo, else PATH.
    Deliberately uncached: tests/test_transport.py::TestSidecarPath pins per-call
    freshness, and a process-lifetime memo makes test_path_lookup_last fail."""
    env = (os.environ.get("AGY_BRIDGE_SIDECAR") or "").strip()
    if env:
        return env if os.path.isfile(env) and os.access(env, os.X_OK) else None
    local = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sidecar", _SIDECAR_NAME)
    if os.path.isfile(local) and os.access(local, os.X_OK):
        return local
    return shutil.which(_SIDECAR_NAME)


def _read_exact(f, n):
    buf = b""
    while len(buf) < n:
        chunk = f.read(n - len(buf))
        if not chunk:
            raise _SidecarUnavailable("sidecar stream closed")
        buf += chunk
    return buf


def _frame_write(f, obj):
    raw = json.dumps(obj).encode()
    f.write(struct.pack(">I", len(raw)) + raw)
    f.flush()


def _frame_read(f):
    """One length-prefixed frame; b"" is the end-of-stream frame."""
    n = struct.unpack(">I", _read_exact(f, 4))[0]
    return _read_exact(f, n) if n else b""


def _sidecar_acquire():
    """Take an idle sidecar process, or start one if the pool has room."""
    global _SIDECAR_LIVE
    with _SIDECAR_COND:
        while True:
            while _SIDECAR_IDLE:
                proc = _SIDECAR_IDLE.pop()
                if proc.poll() is None:
                    return proc
                _SIDECAR_LIVE -= 1
            if _SIDECAR_LIVE < _SIDECAR_POOL_MAX:
                _SIDECAR_LIVE += 1
                try:
                    return subprocess.Popen(
                        [_sidecar_path()], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL)
                except Exception:
                    _SIDECAR_LIVE -= 1
                    raise
            _SIDECAR_COND.wait(30)


def _sidecar_release(proc, kill=False):
    """Return a process to the pool, or kill it when the stream broke."""
    global _SIDECAR_LIVE
    with _SIDECAR_COND:
        if kill or proc is None or proc.poll() is not None:
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
            if proc is not None:
                _SIDECAR_LIVE -= 1
        else:
            _SIDECAR_IDLE.append(proc)
        _SIDECAR_COND.notify()


def _sidecar_abort_all():
    global _SIDECAR_LIVE
    with _SIDECAR_COND:
        while _SIDECAR_IDLE:
            proc = _SIDECAR_IDLE.pop()
            try:
                proc.kill()
            except Exception:
                pass
            _SIDECAR_LIVE -= 1
        _SIDECAR_COND.notify_all()


atexit.register(_sidecar_abort_all)


def _sidecar_warn(msg):
    global _SIDECAR_WARNED
    if not _SIDECAR_WARNED:
        _SIDECAR_WARNED = True
        logerr(f"go transport unavailable, using http fallback: {msg}")


class _SidecarResponse:
    """File-like adapter over the sidecar's framed stdout stream (read1/read/close)."""

    def __init__(self, proc, status, headers):
        self._proc = proc
        self._buf = bytearray()
        self._eof = False
        self._released = False
        self.status = status
        self.reason = ""
        self.headers = headers

    def _release(self, kill=False):
        if self._released:
            return
        self._released = True
        _sidecar_release(self._proc, kill=kill)

    def _fill(self):
        try:
            frame = _frame_read(self._proc.stdout)
        except _SidecarUnavailable:
            self._release(kill=True)
            raise
        if not frame:
            self._eof = True
            self._release()
            return
        self._buf.extend(frame)

    def read1(self, n=65536):
        while not self._buf and not self._eof:
            self._fill()
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def read(self, n=-1):
        while not self._eof:
            self._fill()
        out = bytes(self._buf)
        self._buf.clear()
        return out

    def close(self):
        # Abandoning mid-body leaves unread frames in the shared pipe, so retire
        # the process instead of reusing it. shortcut: one request in flight per
        # process (main.go is sequential); upgrade to a pool for concurrent go streams.
        if not self._released:
            self._release(kill=not self._eof)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def _go_stream(path, body_bytes, headers, timeout):
    """One streaming POST through the Go sidecar (protocol: sidecar/README.md)."""
    try:
        proc = _sidecar_acquire()
    except OSError as e:
        raise _SidecarUnavailable(f"sidecar failed to start: {e}") from e
    try:
        _frame_write(proc.stdin, {
            "id": 1,
            "url": f"https://{HOST}{path}",
            "method": "POST",
            "headers": [[k, v] for k, v in headers.items()],
            "body_b64": base64.b64encode(body_bytes or b"").decode(),
            "timeout_ms": int(timeout * 1000),
        })
        meta = json.loads(_frame_read(proc.stdout) or b"{}")
    except Exception as e:
        _sidecar_release(proc, kill=True)
        raise RuntimeError(f"sidecar protocol failure: {e}") from e
    if meta.get("type") != "head":
        # Error frame before headers; the process itself is still healthy.
        _sidecar_release(proc)
        raise RuntimeError("sidecar: " + str(meta.get("message") or "no head frame"))
    status = int(meta.get("status") or 0)
    msg = http.client.HTTPMessage()
    for k, v in meta.get("headers") or []:
        msg[k] = v
    if status >= 400:
        raw = bytearray()
        try:
            while True:
                frame = _frame_read(proc.stdout)
                if not frame:
                    break
                raw.extend(frame)
        except _SidecarUnavailable:
            pass
        finally:
            _sidecar_release(proc)
        raise urllib.error.HTTPError(f"https://{HOST}{path}", status, "", msg,
                                     io.BytesIO(_maybe_gunzip(bytes(raw))))
    return _SidecarResponse(proc, status, msg)


def _load_go_order_patch():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "docs", "re", "transport-probes", "go_order_http2.py")
    spec = importlib.util.spec_from_file_location("agy_go_order_http2", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("go_order_http2.py not importable")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _h2_go_order_effective():
    """On only when enabled and the effective transport speaks h2 (go/1.1 emit their own or none)."""
    return bool(_H2_GO_ORDER) and _effective_http_mode() in ("h2", "2")


def _ensure_h2_go_order():
    """Install the Go header-order patch at most once; returns go-order/stock/rejected."""
    global _H2_ORDER_STATE
    if not _h2_go_order_effective():
        return "stock"
    if _H2_ORDER_STATE is None:
        try:
            _load_go_order_patch().install()
            import httpcore
            logerr(f"h2 go-order patch bound to httpcore {httpcore.__version__}")
            _H2_ORDER_STATE = "go-order"
        except Exception as e:
            logerr(f"h2 go-order patch rejected, stock order kept: {e}")
            _H2_ORDER_STATE = "rejected"
    return _H2_ORDER_STATE


def _cloud_stream(path, body_bytes, headers=None, timeout=180):
    body_bytes, hdrs = _maybe_gzip(body_bytes, headers)
    mode = _effective_http_mode()
    if mode == "go":
        try:
            return _go_stream(path, body_bytes, hdrs, timeout)
        except _SidecarUnavailable as e:
            _sidecar_warn(str(e))
            mode = "h2" if _http2_available() else "1.1"
    elif _HTTP_MODE == "go":
        _sidecar_warn("agy-sidecar not found")
    if mode in ("h2", "2"):
        try:
            return _h2_stream(path, body_bytes, hdrs, timeout)
        except Exception as e:
            if _HTTP_MODE != "auto":
                raise
            logerr(f"h2 stream failed, falling back to http/1.1: {e}")
    conn, resp = _cloud_request("POST", path, body_bytes, hdrs, timeout)
    if resp.status >= 400:
        try:
            raw = _maybe_gunzip(resp.read())
        except Exception:
            raw = b""
            _pool_close(conn)
        else:
            if resp.will_close:
                _pool_close(conn)
            else:
                _pool_put(conn)
        raise urllib.error.HTTPError(f"https://{HOST}{path}", resp.status, resp.reason, resp.headers, io.BytesIO(raw))
    return _PooledResponse(conn, resp)

def _quota_exhausted(body):
    """True only for account-level quota: a transient RESOURCE_EXHAUSTED must retry."""
    low = (body.decode("utf-8", "replace") if isinstance(body, (bytes, bytearray)) else str(body)).lower()
    return "individual quota reached" in low or "quota_exhausted" in low


def _retry_after(headers, default=1.0, cap=10.0):
    try:
        raw = headers.get("Retry-After") if headers else None
        if raw is None:
            return default
        return max(0.0, min(float(raw), cap))
    except Exception:
        return default

def call_upstream(body_bytes, timeout=180, headers=None, meta=None):
    for attempt in range(2):
        at = get_access_token()
        if headers:
            hdrs = dict(headers)
        elif meta:
            hdrs = identity.headers(
                at, meta.get("project"), meta.get("req_id"),
                meta.get("prompt_id"), meta.get("trajectory"),
            )
        else:
            hdrs = {"User-Agent": UA, "Content-Type": "application/json"}
        hdrs["Authorization"] = f"Bearer {at}"
        try:
            return _cloud_stream(
                "/v1internal:streamGenerateContent?alt=sse",
                body_bytes,
                headers=hdrs,
                timeout=timeout,
            )
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt == 0:
                try:
                    e.close()
                except Exception:
                    pass
                _invalidate_token(at)
                continue
            if e.code == 429 and attempt == 0:
                quota = False
                try:
                    quota = _quota_exhausted(e.read())
                    if hasattr(e.fp, "seek"):
                        e.fp.seek(0)  # the caller still logs this body
                except Exception:
                    pass
                if quota:
                    raise  # account quota is spent: sleeping 1-10s cannot help
                try:
                    e.close()
                except Exception:
                    pass
                time.sleep(_retry_after(e.headers))
                continue
            raise
    raise RuntimeError("unreachable")

# ---- continuation resume (P4) ----------------------------------------------

def _frame_continuation(frame):
    """Pull a continuation token out of an SSE frame, wherever it sits."""
    if not isinstance(frame, dict):
        return None
    for obj in (frame, frame.get("response"), frame.get("metadata")):
        if isinstance(obj, dict):
            tok = obj.get("continuationToken") or obj.get("latestContinuationToken")
            if tok:
                return str(tok)
    return None


def _with_continuation(payload, token):
    """Return payload bytes with request.continuationToken set."""
    try:
        obj = json.loads(payload)
    except Exception:
        return payload
    req = obj.get("request")
    if not isinstance(req, dict):
        req = obj["request"] = {}
    req["continuationToken"] = token
    return encode_json(obj)


def stream_frames_with_resume(resp, payload, meta, max_resume=1):
    """Yield SSE frames; on a mid-stream break, resume once from the last token."""
    token = None
    resumes = 0
    cur = resp
    while True:
        broke = None
        for frame in parse_sse_stream(cur):
            if "_agy_stream_error" in frame:
                broke = frame["_agy_stream_error"]
                break
            tok = _frame_continuation(frame)
            if tok:
                token = tok
            yield frame
        if broke is None:
            break
        if not token or resumes >= max_resume:
            yield {"_agy_stream_error": broke}
            break
        resumes += 1
        logerr(f"stream interrupted ({broke}); resuming with continuation token")
        try:
            cur = call_upstream(_with_continuation(payload, token), meta=meta)
        except Exception as e:
            yield {"_agy_stream_error": f"resume failed: {type(e).__name__}: {e}"}
            break

# ---- OpenAI request -> CloudCode request mapping ----

# --- multimodal content (added 2026-10-12) -------------------------------------
_IMAGE_FETCH_MAX = 12 * 1024 * 1024
_IMAGE_FETCH_TIMEOUT = 30

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def _url_host_is_public(host):
    """Reject loopback, private, link-local and other non-public targets."""
    try:
        infos = socket.getaddrinfo(host, None)
    except (OSError, UnicodeError):
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
        except ValueError:
            return False
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            return False
    return True

def _image_url_to_part(url):
    """data: URL or public http(s) URL -> Gemini inlineData part; None when it cannot be inlined."""
    import base64, mimetypes, urllib.request
    if not url or not isinstance(url, str):
        return None
    if url.startswith("data:"):
        try:
            head, b64 = url.split(",", 1)
            mime = (head[5:].split(";")[0] or "image/png").strip()
            return {"inlineData": {"mimeType": mime, "data": b64}}
        except Exception:
            return None
    if url.startswith("http://") or url.startswith("https://"):
        try:
            parsed = urllib.parse.urlsplit(url)
        except ValueError:
            return None
        if not parsed.hostname or not _url_host_is_public(parsed.hostname):
            return None
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "agy-bridge/1.0"})
            opener = urllib.request.build_opener(_NoRedirect)
            with opener.open(req, timeout=_IMAGE_FETCH_TIMEOUT) as resp:
                raw = resp.read(_IMAGE_FETCH_MAX + 1)
                if len(raw) > _IMAGE_FETCH_MAX or not raw:
                    return None
                mime = (resp.headers.get("Content-Type") or "").split(";")[0].strip()
            if not mime:
                mime = mimetypes.guess_type(url)[0] or "image/png"
            return {"inlineData": {"mimeType": mime, "data": base64.b64encode(raw).decode()}}
        except Exception:
            return None
    return None

def _content_to_parts(content):
    """OpenAI message content (str | dict | list of parts) -> Gemini parts.

    Before this existed, list content was wrapped as {"text": [ ... ]} and Gemini
    rejected the whole request with "Unknown name \"text\" at
    request.contents[0].parts[0]: Proto field is not repeating, cannot start list."
    """
    if content is None:
        return []
    if isinstance(content, str):
        return [{"text": content}] if content else []
    if isinstance(content, dict):
        content = [content]
    if not isinstance(content, list):
        return [{"text": str(content)}]
    parts = []
    for item in content:
        if isinstance(item, str):
            if item:
                parts.append({"text": item})
            continue
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        if itype in ("image_url", "input_image", "image") or "image_url" in item:
            url = item.get("image_url")
            if isinstance(url, dict):
                url = url.get("url")
            url = url or item.get("url") or ""
            part = _image_url_to_part(url)
            parts.append(part if part else {"text": "[image omitted: the bridge could not inline it]"})
        else:
            text = item.get("text")
            if text:
                parts.append({"text": text})
    return parts
# ------------------------------------------------------------------------------

_DEFS_REF = re.compile(r"(\w*definitions|\w*_defs)/(\w+)")


def _sanitize_function_response(obj):
    if isinstance(obj, str):
        return _DEFS_REF.sub(r"\1.\2", obj)
    if isinstance(obj, dict):
        return {("ref" if k == "$ref" else _sanitize_function_response(k)): _sanitize_function_response(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_function_response(v) for v in obj]
    return obj

def map_messages(messages, tools, tool_choice, model=""):
    """Build CloudCode contents/systemInstruction from OpenAI messages.
    System messages join the systemInstruction; conversation becomes contents;
    tool results appear as user functionResponse parts."""
    _is_claude = "claude" in (model or "").lower()
    system_parts, contents = [], []
    tc_names = {}
    seen_fn_names = set()
    seen_tc_ids = set()
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")
        if role in ("system", "developer"):
            if content:
                if isinstance(content, str):
                    system_parts.append(content)
                else:
                    system_parts.extend(p.get("text", "") for p in _content_to_parts(content) if p.get("text"))
        elif role == "assistant":
            parts = list(_content_to_parts(content))
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function", {})
                tc_id = tc.get("id")
                fn_name = fn.get("name")
                if tc_id and fn_name:
                    tc_names[tc_id] = fn_name
                if fn_name:
                    seen_fn_names.add(fn_name)
                if tc_id:
                    seen_tc_ids.add(tc_id)
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except Exception:
                    args = {}
                sig = tc.get("thoughtSignature") or sig_get(tc_id)
                fc_part = {"functionCall": {"name": fn_name, "args": args}}
                if _is_claude and tc_id:
                    # Claude-on-Vertex needs a tool_use.id on every replayed call
                    # (upstream 400 'messages.N.content.0.tool_use.id: Field required').
                    # It must match the functionResponse id of the same turn.
                    fc_part["functionCall"]["id"] = tc_id
                if sig:
                    fc_part["thoughtSignature"] = sig
                parts.append(fc_part)
            if parts:
                if contents and contents[-1].get("role") == "model":
                    contents[-1]["parts"].extend(parts)
                else:
                    contents.append({"role": "model", "parts": parts})
        elif role == "tool":
            try:
                result = json.loads(content) if content and content.strip().startswith("{") else {"result": content}
            except Exception:
                result = {"result": content}
            result = _sanitize_function_response(result)
            tool_id = msg.get("tool_call_id")
            fn_name = msg.get("name") or (tc_names.get(tool_id) if tool_id else None) or tool_id or "tool"
            fr = {"name": fn_name, "response": result}
            called = (fr["name"] in seen_fn_names) or (bool(tool_id) and tool_id in seen_tc_ids)
            if not called:
                contents.append({"role": "user", "parts": [{"text": f"[Observed output of {fr['name']}]: {json.dumps(result)}"}]})
                continue
            if _is_claude and tool_id:
                fr["id"] = tool_id
            if contents and contents[-1].get("role") == "user" and all("functionResponse" in p for p in contents[-1].get("parts", [])):
                contents[-1]["parts"].append({"functionResponse": fr})
            else:
                contents.append({"role": "user", "parts": [{"functionResponse": fr}]})
        elif role == "user" and content:
            _parts = _content_to_parts(content)
            if _parts:
                contents.append({"role": "user", "parts": _parts})
    # tools catalog (delegated to agy_tool_schema; single declaration builder)
    cc_tools = None if tool_choice == "none" else (_clean_cc_tools(tools, _is_claude) if tools else None)
    return contents, system_parts, cc_tools

def _degrade_tool_parts(req):
    """Rewrite functionCall/functionResponse parts as text so a missing
    thoughtSignature cannot block the turn."""
    for content in req.get("request", {}).get("contents", []):
        parts = content.get("parts") or []
        new_parts = []
        for part in parts:
            if "functionCall" in part:
                fc = part["functionCall"]
                new_parts.append({"text": f"Ran tool {fc.get('name')} with arguments {json.dumps(fc.get('args') or {})}."})
            elif "functionResponse" in part:
                fr = part["functionResponse"]
                new_parts.append({"text": f"Tool {fr.get('name')} output: {json.dumps(fr.get('response') or {})[:500]}."})
            else:
                new_parts.append(part)
        if new_parts:
            content["parts"] = new_parts
    return req


def _tool_config(tool_choice):
    if tool_choice == "required":
        return {"functionCallingConfig": {"mode": "ANY"}}
    if isinstance(tool_choice, dict):
        fn = tool_choice.get("function")
        name = fn.get("name") if isinstance(fn, dict) else None
        if name:
            return {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": [name]}}
    return None


def _credit_types(env=None):
    """AGY_BRIDGE_CREDIT_TYPES as a list; empty when unset. No safe default exists today."""
    env = os.environ if env is None else env
    raw = (env.get("AGY_BRIDGE_CREDIT_TYPES") or "").strip()
    return [t.strip() for t in raw.split(",") if t.strip()]


def _conversation_id(params, messages):
    """One conversation id per request: client session_id, else a digest of the first turn."""
    sid = str((params or {}).get("session_id") or "")
    if sid:
        return sid
    h = hashlib.sha256()
    if messages:
        h.update(json.dumps(messages[0], sort_keys=True).encode("utf-8", "ignore"))
    if (params or {}).get("user"):
        h.update(str(params["user"]).encode("utf-8", "ignore"))
    return f"sess-{h.hexdigest()[:20]}"


_CONV_DB = os.path.join(CONFIG_DIR, "conversations.db")
_CONV_LOCK = threading.Lock()
_CONV_MAX = 1000
_CONV_PRUNE_EVERY = 6 * 3600
_CONV_PRUNE_AT = 0.0
_CONV_CONN = None
_CONV_CONN_PATH = None


def _conv_db():
    """One WAL connection per process, mirroring _sig_db().

    A connect + CREATE TABLE + 2 DELETEs per turn was the bridge's hottest
    fixed cost; the prune now runs at most once every 6h.
    """
    global _CONV_CONN, _CONV_CONN_PATH
    if _CONV_CONN is not None and _CONV_CONN_PATH == _CONV_DB:
        return _CONV_CONN
    if _CONV_CONN is not None:
        try:
            _CONV_CONN.close()
        except Exception:
            pass
        _CONV_CONN = None
    os.makedirs(os.path.dirname(_CONV_DB) or ".", exist_ok=True)
    con = sqlite3.connect(_CONV_DB, timeout=5, check_same_thread=False)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute("""CREATE TABLE IF NOT EXISTS conv(
            key TEXT PRIMARY KEY, cascade TEXT, trajectory TEXT, step INTEGER,
            last_execution_id TEXT, used_claude INTEGER, updated REAL)""")
        con.commit()
    except Exception:
        con.close()
        raise
    _CONV_CONN = con
    _CONV_CONN_PATH = _CONV_DB
    return _CONV_CONN


def _conv_prune(con, now):
    """Age/size prune; caller holds _CONV_LOCK and commits."""
    global _CONV_PRUNE_AT
    _CONV_PRUNE_AT = now
    con.execute("DELETE FROM conv WHERE updated < ?", (now - 30 * 86400,))
    con.execute("DELETE FROM conv WHERE key NOT IN "
                "(SELECT key FROM conv ORDER BY updated DESC LIMIT ?)", (_CONV_MAX,))


def _is_claude(model):
    return "claude" in (model or "").lower()


def _notify_new_trajectory(trajectory, cascade=None, messages=None, project=None):
    """Fire-and-forget ACL, title checkpoint, and one clearcut name event."""
    try:
        import companion
        companion.write_trajectory_acl(trajectory)
        companion.title_request(cascade, messages, project=project)
        if companion._enabled() and companion._RUNNING and not companion._dead():
            companion.take_new_conversation()
    except Exception as e:
        logerr(f"trajectory acl: {e}")


def conv_turn(key, model, messages=None, project=None):
    """Advance one conversation and return its ids.

    The app keeps one cascade per conversation and its step index climbs every
    turn (241, 198 in the capture), so both have to survive between requests.
    Falls back to the in-memory ids if the state dir is not writable.
    """
    now = time.time()
    try:
        with _CONV_LOCK:
            conn = _conv_db()
            row = conn.execute(
                "SELECT cascade, trajectory, step, last_execution_id, used_claude "
                "FROM conv WHERE key=?", (key,)).fetchone()
            if row:
                cascade, trajectory, step, prev_exec, seen = row
            else:
                cascade, trajectory, step, prev_exec, seen = (
                    str(uuid.uuid4()), str(uuid.uuid4()), 0, None, 0)
            step += 1
            this_exec = str(uuid.uuid4())
            seen = 1 if (seen or _is_claude(model)) else 0
            conn.execute(
                "INSERT OR REPLACE INTO conv(key,cascade,trajectory,step,"
                "last_execution_id,used_claude,updated) VALUES(?,?,?,?,?,?,?)",
                (key, cascade, trajectory, step, this_exec, seen, now))
            if now - _CONV_PRUNE_AT > _CONV_PRUNE_EVERY:
                _conv_prune(conn, now)
            conn.commit()
        if not row:
            _notify_new_trajectory(trajectory, cascade, messages, project)
        return {"cascade": cascade, "trajectory": trajectory, "step": step,
                "last_execution_id": prev_exec or this_exec, "used_claude": bool(seen)}
    except Exception as e:
        logerr(f"conv state unavailable, using in-memory ids: {e}")
        c, t, st = identity.conversation_ids(key)
        return {"cascade": c, "trajectory": t, "step": st,
                "last_execution_id": str(uuid.uuid4()), "used_claude": _is_claude(model)}


def wrap_user_text(text, now=None, first=False, model_display=""):
    """App wrapper around one plain user turn. `now` keeps tests off the clock."""
    if not isinstance(text, str) or text.startswith("<USER_REQUEST>"):
        return text
    when = now if isinstance(now, datetime) else datetime.now().astimezone()
    stamp = when.isoformat(timespec="seconds")
    out = (
        "<USER_REQUEST>\n"
        f"{text}\n"
        "</USER_REQUEST>\n"
        "<ADDITIONAL_METADATA>\n"
        f"The current local time is: {stamp}.\n"
        "</ADDITIONAL_METADATA>"
    )
    if first and model_display:
        out += (
            "\n<USER_SETTINGS_CHANGE>\n"
            f"The user changed setting `Model Selection` from None to {model_display}. "
            "No need to comment on this change if the user doesn't ask about it. "
            "If reporting what model you are, please use a human readable name instead of the exact string.\n"
            "</USER_SETTINGS_CHANGE>"
        )
    return out


def _plain_user_text(msg):
    """Joined text when every part is text; None if the turn has images or tool results."""
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list) or not content:
        return None
    bits = []
    for part in content:
        if isinstance(part, str):
            bits.append(part)
            continue
        if not isinstance(part, dict):
            return None
        if (part.get("type") in ("image_url", "input_image", "image", "tool_result", "function_response")
                or "image_url" in part or "inlineData" in part):
            return None
        if part.get("type") not in (None, "text"):
            return None
        bits.append(part.get("text") or "")
    return "\n".join(bits)


def wrap_last_user_message(messages, now=None, first=False, model_display=""):
    """Wrap only the last plain-text user message. Earlier turns and images stay as sent."""
    if not messages:
        return messages
    idx = None
    for i, msg in enumerate(messages):
        if isinstance(msg, dict) and msg.get("role") == "user":
            idx = i
    if idx is None:
        return messages
    text = _plain_user_text(messages[idx])
    if text is None or text.startswith("<USER_REQUEST>"):
        return messages
    out = list(messages)
    new = dict(messages[idx])
    new["content"] = wrap_user_text(text, now=now, first=first, model_display=model_display)
    out[idx] = new
    return out


def build_request(model, messages, tools, tool_choice, stream, request_id, params=None, project=None,
                  continuation_token=None, user_prompt_id=None, credit_types=None, conversation_id=None,
                  turn=None, now=None):
    raw_messages = messages
    _turn_meta = _catalog_meta(MODEL_ALIASES.get(model, model)) or {}
    # Conversation id is a digest of the first turn; wrap after that so the clock cannot split a session.
    _tm = identity.turn_metrics(raw_messages) if raw_messages else {"n": 0, "e": 0}
    _first = _tm["n"] == 0 and _tm["e"] == 0
    mapped = wrap_last_user_message(raw_messages, now=now, first=_first,
                                    model_display=_turn_meta.get("display_name") or model) if raw_messages else raw_messages
    contents, system_parts, cc_tools = map_messages(mapped or [], tools, tool_choice, model=model)
    _app_prompt = app_prompt.prompt_text()
    if _app_prompt:
        system_parts = [_app_prompt] + system_parts
    request = {"contents": contents}
    if system_parts:
        request["systemInstruction"] = {"role": "user", "parts": [{"text": "\n\n".join(system_parts)}]}
    if cc_tools:
        request["tools"] = cc_tools
        tc = _tool_config(tool_choice)
        if tc:
            request["toolConfig"] = tc
    _budget = THINKING_BUDGET.get(model)
    _m_low = (model or "").lower()
    if _budget is not None:
        gc = {"thinkingConfig": {"includeThoughts": True, "thinkingBudget": _budget}}
    elif _m_low.endswith(("-high", "-xhigh")):
        gc = {"thinkingConfig": {"includeThoughts": True, "thinkingLevel": "HIGH"}}
    elif _m_low.endswith("-medium") or _m_low in ("gemini-4-argon", "claude-sonnet-5-5"):
        gc = {"thinkingConfig": {"includeThoughts": True, "thinkingLevel": "MEDIUM"}}
    else:
        gc = {"thinkingConfig": {"includeThoughts": True, "thinkingLevel": "LOW"}}
    params = params or {}
    # Mirror built-in provider parameter handling (OpenAI -> generationConfig)
    # Do NOT forward a client max_tokens budget upstream: flash models spend the
    # budget on hidden thinking and return finishReason MAX_TOKENS with no text.
    # No cap is applied for any model.
    if isinstance(params.get("temperature"), (int, float)):
        gc["temperature"] = float(params["temperature"])
    if isinstance(params.get("top_p"), (int, float)):
        gc["topP"] = float(params["top_p"])
    stop = params.get("stop")
    if isinstance(stop, str) and stop:
        gc["stopSequences"] = [stop]
    elif isinstance(stop, list) and stop:
        gc["stopSequences"] = [x for x in stop if isinstance(x, str)][:5]
    upstream_model = MODEL_ALIASES.get(model, model)
    meta = _catalog_meta(upstream_model) or {}
    # Catalog maxOutputTokens wins. Otherwise the live-capture 262144 cap, Gemini only.
    cap = meta.get("max_output_tokens")
    if cap:
        gc["maxOutputTokens"] = int(cap)
    elif upstream_model.startswith("gemini") and "maxOutputTokens" not in gc:
        gc["maxOutputTokens"] = 262144
    request["generationConfig"] = gc
    conv = conversation_id or _conversation_id(params, raw_messages)
    if turn is None:
        turn = conv_turn(conv, upstream_model, messages=raw_messages, project=project or PROJECT)
    cascade, trajectory, step = turn["cascade"], turn["trajectory"], turn["step"]
    # sessionId is fnv1a64 of the cascade id, confirmed by computing the captured value.
    request["sessionId"] = identity.session_id(cascade)
    flags = _provider_flags(meta.get("model_provider"))
    label_kw = {
        "model": upstream_model,
        "inbound_edges": identity.inbound_edges(cascade, step),
        "used_claude": flags[0] if flags else turn["used_claude"],
    }
    if flags:
        label_kw["non_gemini"] = flags[1]
    if meta.get("model_enum"):
        label_kw["model_enum"] = meta["model_enum"]
    if raw_messages is not None:
        metrics = identity.turn_metrics(raw_messages)
        label_kw["request_n"] = metrics["n"]
        label_kw["step_index"] = max(metrics["s"] - 1, 0)
        if metrics["e"] > 0:
            label_kw["last_execution_id"] = identity.execution_id(cascade, metrics["e"] - 1)
        body_step = metrics["s"]
    else:
        label_kw["last_execution_id"] = turn["last_execution_id"]
        body_step = step
    request["labels"] = identity.labels(cascade, trajectory, step, **label_kw)
    if continuation_token:
        request["continuationToken"] = str(continuation_token)
    body = {"project": project or PROJECT,
            "requestId": request_id or identity.request_id(cascade=cascade, trajectory=trajectory, step=body_step),
            "request": request, "model": upstream_model, "userAgent": "antigravity", "requestType": "agent"}
    if user_prompt_id:
        # BAIC leg only: the app writes this field on the business_licensed_enterprise
        # branch; the consumer CCPA path sends no prompt id at all.
        body["userPromptId"] = user_prompt_id
    types = credit_types if credit_types is not None else _credit_types()
    if types:
        body["enabledCreditTypes"] = types
    try:
        import companion
        companion.note_send_events(model=upstream_model)
    except Exception:
        pass
    return body

# ---- Response -> OpenAI chunks ----

def extract_from_frame(frame):
    """Return (text_parts, thoughts, tool_calls, finish, usage_meta) from one SSE frame."""
    texts, thoughts, tools, finish = [], [], [], None
    resp = frame.get("response") or {}
    umeta = resp.get("usageMetadata") if isinstance(resp.get("usageMetadata"), dict) else {}
    for cand in resp.get("candidates", []):
        fr = cand.get("finishReason")
        if fr:
            finish = fr
        for part in (cand.get("content", {}) or {}).get("parts", []) or []:
            t = part.get("text") or ""
            if part.get("thought"):
                thoughts.append(t)
            elif t:
                texts.append(t)
            fc = part.get("functionCall")
            if fc:
                sig = part.get("thoughtSignature")
                fc["_thoughtSignature"] = sig or part.get("functionCall", {}).get("thoughtSignature") or ""
                tools.append(fc)
    return texts, thoughts, tools, finish, umeta

def _usage_int(usage_meta, key, default):
    val = usage_meta.get(key)
    return default if val is None or val == "" else int(val)


def _est_tokens(usage_meta, messages, final_content):
    """usageMetadata wins; the local estimate (and its messages walk) is only
    paid for the counts upstream omitted."""
    pt = _usage_int(usage_meta, "promptTokenCount", None)
    ct = _usage_int(usage_meta, "candidatesTokenCount", None)
    if pt is None:
        pt = sum(len(str(m.get("content") or "")) for m in (messages or [])) // 4
    if ct is None:
        ct = max(1, len(final_content) // 4)
    return pt, ct


def _finish_reason(finish, tool_calls):
    if tool_calls:
        return "tool_calls"
    if finish == "MAX_TOKENS":
        return "length"
    return "stop"


_API_KEY_CACHE = {"sig": None, "key": ""}


def _api_key():
    """Authorization is re-checked per request, so read state/api_key only when
    its (mtime_ns, size) moves, the same way _token_key() avoids re-reads."""
    key = os.environ.get("AGY_BRIDGE_API_KEY", "").strip()
    if key:
        return key
    path = os.path.join(CONFIG_DIR, "api_key")
    try:
        st = os.stat(path)
        sig = (st.st_mtime_ns, st.st_size)
    except FileNotFoundError:
        return ""
    except OSError:
        return None
    if _API_KEY_CACHE["sig"] == sig:
        return _API_KEY_CACHE["key"]
    try:
        with open(path) as f:
            key = f.read().strip()
    except FileNotFoundError:
        return ""
    except OSError:
        return None
    _API_KEY_CACHE.update(sig=sig, key=key)
    return key


def _authorized(handler):
    key = _api_key()
    if key is None:
        handler.close_connection = True
        handler._json(500, {"error": {"message": "api key unreadable"}})
        return None
    if not key:
        return True  # loopback dev mode; deploy writes state/api_key
    got = handler.headers.get("Authorization", "")
    return hmac.compare_digest(got, f"Bearer {key}")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, fmt, *a):
        pass
    def _json(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        if self.path == "/health":
            ok = False
            try:
                get_access_token()
                ok = True
            except Exception:
                pass
            with _STATS_LOCK:
                reqs = _STATS["requests"]
                last_ts = _STATS["last_ts"]
                errs = _STATS["errors"]
            with _MODELS_LOCK:
                models = list(MODELS)
            with _PROJECT_LOCK:
                project = _PROJECT_CACHE.get("project") or PROJECT
                project_source = _PROJECT_CACHE.get("source") or ""
            if os.environ.get("AGY_BRIDGE_PROJECT", "").strip():
                project = os.environ["AGY_BRIDGE_PROJECT"].strip()
                project_source = "env"
            self._json(200, {"status": "ok" if ok else "degraded", "lane": "agy-bridge", "requests": reqs, "last_ts": last_ts, "errors": errs, "models": models, "port": PORT, "http_mode": _effective_http_mode(), "transport": _effective_http_mode(), "h2_go_order": _h2_go_order_effective(), "token_source": token_source(), "identity": {"ua": UA, "project": project, "project_source": project_source}})
        elif self.path == "/v1/models":
            with _MODELS_LOCK:
                models = list(MODELS)
            self._json(200, {"object": "list", "data": [
                {"id": m, "object": "model", "owned_by": "agy-bridge"} for m in models]})
        else:
            self._json(404, {"error": {"message": "not found"}})
    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self._json(404, {"error": {"message": "not found"}})
            return
        auth = _authorized(self)
        if auth is None:
            return
        if not auth:
            self.close_connection = True
            self._json(401, {"error": {"message": "unauthorized"}})
            return
        try:
            n = int(self.headers.get("Content-Length", "0") or 0)
        except Exception:
            self._json(400, {"error": {"message": "bad Content-Length"}})
            return
        if n < 0 or n > MAX_BODY_BYTES:
            self.close_connection = True
            self._json(413, {"error": {"message": "request body too large"}})
            return
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception as e:
            self._json(400, {"error": {"message": f"bad json: {e}"}})
            return
        if not isinstance(body, dict):
            self._json(400, {"error": {"message": "body must be a JSON object"}})
            return
        model = body.get("model", "gemini-4-hydrogen-high")
        stream = bool(body.get("stream"))
        with _STATS_LOCK:
            _STATS['requests'] += 1
            _STATS['last_ts'] = time.time()
            req_num = _STATS['requests']
        print(f"REQ {req_num} model={model} stream={stream}", flush=True)
        msgs = body.get("messages") or []
        conv = _conversation_id(body, msgs)
        turn = conv_turn(conv, MODEL_ALIASES.get(model, model), messages=msgs)
        # The app sets X-Aicode-Prompt-Id and derives prompt_id only on the BAIC leg
        # (model id business_licensed_enterprise); a consumer Gemini turn takes the
        # default CCPA branch and sends neither the header nor userPromptId.
        _baic = (os.environ.get("AGY_BRIDGE_BAIC") or "").strip().lower() in ("1", "true", "yes", "on")
        try:
            project = get_project()
            req = build_request(model, msgs, body.get("tools"),
                                body.get("tool_choice"), stream, None, params=body, project=project,
                                conversation_id=conv, turn=turn)
            prompt_id = None
            if _baic:
                # The app hashes the trajectory id with this turn's execution id.
                prompt_id = identity.prompt_id(req["request"]["labels"]["trajectory_id"],
                                               req["request"]["labels"].get("last_execution_id", ""))
                req["userPromptId"] = prompt_id
            meta = {
                "project": project,
                "req_id": req["requestId"],
                "prompt_id": prompt_id,
                "trajectory": conv,
            }
        except Exception as e:
            with _STATS_LOCK:
                _STATS['errors'] += 1
            self._json(502, {"error": {"message": f"request build: {e}", "type": "upstream_error"}})
            return
        payload = encode_json(req)
        if os.path.exists(DUMP_SENTINEL):
            try:
                os.makedirs(DUMP_DIR, exist_ok=True)
                with open(os.path.join(DUMP_DIR, f"{time.strftime('%Y%m%d-%H%M%S')}-{model}.json"), "w") as f:
                    f.write(json.dumps(req, indent=1))
            except Exception as ex:
                logerr(f"dump failed: {ex}")
        t0 = time.time()
        t0_mono = time.monotonic()
        try:
            resp = call_upstream(payload, meta=meta)
        except urllib.error.HTTPError as e:
            try:
                err = e.read().decode("utf-8", "replace")[:2000]
            finally:
                try:
                    e.close()
                except Exception:
                    pass
            logerr(f"upstream {e.code}: {err[:1000]}")
            # Graceful degradation: a historical functionCall with no recoverable
            # thoughtSignature can never succeed. Degrade tool parts to text so the
            # turn survives instead of hard-failing and triggering a model fallback.
            if e.code == 400 and "thought_signature" in err:
                try:
                    _degrade_tool_parts(req)  # in place: a rebuild re-runs conv_turn
                    logerr("retrying with degraded tool parts (unsigned history)")
                    payload = encode_json(req)
                    resp = call_upstream(payload, meta=meta)
                except urllib.error.HTTPError as e2:
                    with _STATS_LOCK:
                        _STATS['errors'] += 1
                    try:
                        err2 = e2.read().decode("utf-8", "replace")[:300]
                    finally:
                        try:
                            e2.close()
                        except Exception:
                            pass
                    logerr(f"degraded retry failed {e2.code}: {err2[:200]}")
                    self._json(502, {"error": {"message": f"upstream {e2.code}: {err2}", "type": "upstream_error"}})
                    return
                except Exception as ex:
                    with _STATS_LOCK:
                        _STATS['errors'] += 1
                    logerr(f"degraded retry error: {ex!r}")
                    self._json(502, {"error": {"message": f"upstream: {ex}", "type": "upstream_error"}})
                    return
            else:
                with _STATS_LOCK:
                    _STATS['errors'] += 1
                if e.code == 403:
                    low = err.lower()
                    if "tos_violation" in low or "terms of service" in low:
                        kind = "tos_violation"
                    elif "valid license" in low:
                        kind = "license_required"
                    else:
                        kind = "forbidden"
                    self._json(403, {"error": {"message": f"upstream 403: {err}", "type": kind}})
                else:
                    self._json(e.code if e.code in (429, 503) else 502, {
                        "error": {"message": f"upstream {e.code}: {err}", "type": "upstream_error"}})
                return
        except Exception as e:
            with _STATS_LOCK:
                _STATS['errors'] += 1
            self._json(502, {"error": {"message": f"upstream: {e}", "type": "upstream_error"}})
            return

        cmpl_id = f"chatcmpl-{req['requestId']}"
        created = int(time.time())
        try:
            last_emit = time.monotonic()
            ttft = None
            if stream:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()

                def send_chunk(raw_bytes: bytes):
                    if not raw_bytes:
                        return
                    self.wfile.write(f"{len(raw_bytes):x}\r\n".encode("latin1") + raw_bytes + b"\r\n")
                    self.wfile.flush()

                def sse(obj):
                    nonlocal last_emit
                    send_chunk(f"data: {json.dumps(obj)}\n\n".encode("utf-8"))
                    last_emit = time.monotonic()

                sse({"id": cmpl_id, "object": "chat.completion.chunk", "created": created,
                     "model": model, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]})
            else:
                def send_chunk(raw_bytes: bytes):
                    pass

                def sse(obj):
                    pass

            full_text, thought_buf, tool_calls, finish, usage_meta = [], [], [], None, {}
            stream_error = None
            for frame in stream_frames_with_resume(resp, payload, meta):
                if "_agy_stream_error" in frame:
                    stream_error = frame["_agy_stream_error"]
                    break
                if stream and time.monotonic() - last_emit >= SSE_KEEPALIVE_INTERVAL:
                    send_chunk(b": keep-alive\n\n")
                    last_emit = time.monotonic()
                texts, thoughts, fcs, fr, umeta = extract_from_frame(frame)
                if umeta:
                    usage_meta.update(umeta)
                if fr:
                    finish = fr
                if THINKING and thoughts:
                    thought_buf.extend(thoughts)
                if texts and stream:
                    delta = "".join(texts)
                    full_text.append(delta)
                    if ttft is None:
                        ttft = time.monotonic() - t0_mono
                    sse({"id": cmpl_id, "object": "chat.completion.chunk", "created": created, "model": model,
                         "choices": [{"index": 0, "delta": {"content": delta}, "finish_reason": None}]})
                elif texts:
                    full_text.extend(texts)
                pending_sigs = []
                for i, fc in enumerate(fcs):
                    tc = {"id": f"call_{os.urandom(16).hex()}", "type": "function",
                          "function": {"name": fc.get("name"), "arguments": json.dumps(fc.get("args") or {})}, "thoughtSignature": fc.get("_thoughtSignature") or ""}
                    if tc["thoughtSignature"]:
                        _sig_cache_set(tc["id"], tc["thoughtSignature"])
                        pending_sigs.append((tc["id"], tc["thoughtSignature"]))
                    tool_calls.append(tc)
                    if stream:
                        if ttft is None:
                            ttft = time.monotonic() - t0_mono
                        sse({"id": cmpl_id, "object": "chat.completion.chunk", "created": created, "model": model,
                             "choices": [{"index": 0, "delta": {"tool_calls": [{"index": len(tool_calls)-1, **tc}]}, "finish_reason": None}]})
                if pending_sigs:
                    sig_put_batch(pending_sigs)

            if stream_error:
                if stream:
                    sse({"error": {"message": f"upstream stream interrupted: {stream_error}", "type": "upstream_error"}})
                else:
                    with _STATS_LOCK:
                        _STATS['errors'] += 1
                    self._json(502, {"error": {"message": f"upstream stream interrupted: {stream_error}", "type": "upstream_error"}})
                    return

            final_content = "".join(full_text)
            _pt, _ct = _est_tokens(usage_meta, body.get("messages"), final_content)
            _cached = _usage_int(usage_meta, "cachedContentTokenCount", 0)
            _thoughts = _usage_int(usage_meta, "thoughtsTokenCount", 0)
            _usage_obj = {
                "prompt_tokens": _pt,
                "completion_tokens": _ct,
                "total_tokens": _usage_int(usage_meta, "totalTokenCount", _pt + _ct),
                "prompt_tokens_details": {"cached_tokens": _cached},
                "completion_tokens_details": {"reasoning_tokens": _thoughts},
            }
            if THINKING and thought_buf:
                final_content = "<thought>\n" + "\n".join(thought_buf) + "\n</thought>\n" + final_content

            finish_reason = _finish_reason(finish, tool_calls)
            if stream:
                sse({"id": cmpl_id, "object": "chat.completion.chunk", "created": created, "model": model,
                     "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}]})
                if isinstance(body.get("stream_options"), dict) and body["stream_options"].get("include_usage"):
                    sse({"id": cmpl_id, "object": "chat.completion.chunk", "created": created, "model": model,
                         "choices": [], "usage": _usage_obj})
                send_chunk(b"data: [DONE]\n\n")
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            else:
                msg = {"role": "assistant", "content": final_content or None}
                if tool_calls:
                    msg["tool_calls"] = [{**{k: v for k, v in t.items() if k != "_thoughtSignature"},
                                          "function": t["function"]} for t in tool_calls]
                self._json(200, {"id": cmpl_id, "object": "chat.completion", "created": created, "model": model,
                                 "choices": [{"index": 0, "message": msg,
                                              "finish_reason": finish_reason}],
                                 "usage": _usage_obj})
            secs = time.time() - t0
            ttft_s = f"{ttft:.1f}s" if ttft is not None else "-"
            print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} completion model={model} stream={stream} seconds={secs:.1f} ttft={ttft_s} tools={len(tool_calls)} chars={len(final_content)} pt={_pt} cached={_cached} ct={_ct} thoughts={_thoughts}", flush=True)
        except (BrokenPipeError, ConnectionResetError):
            secs = time.time() - t0
            print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} client_disconnect model={model} stream={stream} seconds={secs:.1f}", flush=True)
        except Exception as e:
            with _STATS_LOCK:
                _STATS['errors'] += 1
            try:
                if not stream:
                    self._json(502, {"error": {"message": f"stream: {e}", "type": "upstream_error"}})
            except Exception:
                pass
        finally:
            try:
                resp.close()
            except Exception:
                pass

class ThreadingHTTPServerAll(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    def handle_error(self, request, client_address):
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)

if __name__ == "__main__":
    os.makedirs(os.path.dirname(TOKEN_CACHE), exist_ok=True)
    print(f"agy-bridge on :{PORT} thoughts={THINKING}", flush=True)
    srv = ThreadingHTTPServerAll(("127.0.0.1", PORT), Handler)
    threading.Thread(target=_project_loop, daemon=True).start()
    threading.Thread(target=refresh_models, daemon=True).start()
    threading.Thread(target=_models_loop, daemon=True).start()
    threading.Thread(target=sig_prune, daemon=True).start()
    import companion
    companion.start()
    srv.serve_forever()
