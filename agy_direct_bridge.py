#!/usr/bin/env python3
"""agy-direct-bridge.py — Standalone OpenAI-compatible bridge to Google's CloudCode
backend (Code Assist API), bypassing the Antigravity app entirely.

Request protocol (as observed against the CloudCode endpoint):
  POST https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse
  Headers:
    Authorization: Bearer <consumer OAuth access token>
    User-Agent: antigravity/hub/2.15.0 (aidev_client; os_type=darwin; arch=arm64; cl=983516863)
    Content-Type: application/json
  Body: {"project":"aicode-consumers","requestId":"...","request":{"contents":[...],
         "systemInstruction":{...},"tools":[...]?,"generationConfig":{"thinkingConfig":
         {"includeThoughts":true,"thinkingBudget":-1,"thinkingLevel":"LOW"}},"sessionId":...},
         "model":"gemini-3.8-flash-high","userAgent":"antigravity","requestType":"agent"}

Auth: refresh token read from ~/.gemini/jetski-standalone-oauth-token (override with
AGY_DIRECT_TOKEN_FILE), refreshed against oauth2.googleapis.com using the OAuth client
JSON at $AGY_DIRECT_HOME/oauth_client.json (chmod 600; you supply it, see README.md).

Serves: GET /health, GET /v1/models, POST /v1/chat/completions (stream + non-stream)
OpenAI-compatible, SSE chunked. Thinking frames are exposed as a separate <thought>
prefix only when asked (AGY_DIRECT_THOUGHTS=1), otherwise skipped.
"""
from collections import OrderedDict
import atexit, copy, gzip, hashlib, http.client, io, json, os, re, socket, sqlite3, ssl, sys, tempfile, threading, time, urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Config dir holds oauth_client.json, token_cache.json, signatures.db, logs and dumps.
def _config_dir(env=None):
    """Resolve the bridge state dir from AGY_DIRECT_HOME (default ~/.config/agy-direct)."""
    env = os.environ if env is None else env
    return os.path.expanduser(env.get("AGY_DIRECT_HOME") or os.path.join("~", ".config", "agy-direct"))

HOME = os.path.expanduser("~")
PORT = int(os.environ.get("AGY_DIRECT_PORT", "8794"))
CONFIG_DIR = _config_dir()
OAUTH_FILE = os.path.join(CONFIG_DIR, "oauth_client.json")
TOKEN_CACHE = os.path.join(CONFIG_DIR, "token_cache.json")
TOKEN_FILE = os.environ.get("AGY_DIRECT_TOKEN_FILE") or os.path.join(HOME, ".gemini", "jetski-standalone-oauth-token")
HOST = "daily-cloudcode-pa.googleapis.com"
URL = f"https://{HOST}/v1internal:streamGenerateContent?alt=sse"
PROJECT = "aicode-consumers"
UA = "antigravity/cli/1.4.0 (aidev_client; os_type=darwin; arch=arm64)"
# Fallback only, used if the live catalog fetch fails. Advertised catalog is
# restricted to Gemini 3.8 Flash, Claude Sonnet 5.5, Gemini 4 Argon, Hydrogen and Neon.
STATIC_MODELS = ["gemini-4-argon", "gemini-4-argon-high", "gemini-4-argon-medium", "gemini-4-argon-low",
                 "gemini-4-hydrogen-low", "gemini-4-hydrogen-medium", "gemini-4-hydrogen-high", "gemini-4-hydrogen-xhigh",
                 "gemini-4-hydrogen-tiered-high", "gemini-4-hydrogen-tiered-xhigh", "gemini-4-hydrogen-sonar",
                 "gemini-4-neon-low", "gemini-4-neon-medium", "gemini-4-neon-high", "gemini-4-neon-xhigh",
                 "gemini-3.8-flash-high", "gemini-3.8-flash-medium", "gemini-3.8-flash-low", "gemini-3.8-flash-tiered",
                 "claude-sonnet-5-5", "claude-sonnet-5-5-high", "claude-sonnet-5-5-medium", "claude-sonnet-5-5-low"]
MODELS = list(STATIC_MODELS)  # fallback; replaced by the live upstream catalog
MODELS_REFRESH_S = 6 * 3600
_MODELS_LOCK = threading.Lock()
CATALOG_PREFIXES = ("gemini-3.8-flash", "claude-sonnet-5-5", "gemini-4-argon", "gemini-4-hydrogen", "gemini-4-neon")

def catalog_id_allowed(mid):
    """Picker/catalog allowlist. Unlisted request ids still pass through to upstream."""
    m = (mid or "").lower()
    if not m or "disabled" in m:
        return False
    return m.startswith(CATALOG_PREFIXES)

def fetch_upstream_models():
    """Model IDs AGY currently serves (fetchAvailableModels), image-only models excluded."""
    data = _cloud_post(
        "/v1internal:fetchAvailableModels",
        {"project": PROJECT},
        headers={"Authorization": f"Bearer {get_access_token()}", "User-Agent": UA, "Content-Type": "application/json"},
        timeout=30,
    )
    ids = {m for m in (data.get("models") or {})
           if "image" not in m and not m.startswith(("chat_", "tab_"))}
    ids |= set(MODEL_ALIASES)  # alias names clients already use stay listed
    ids |= set(STATIC_MODELS)
    ids = sorted(m for m in ids if catalog_id_allowed(m))
    if len(ids) < 3:
        raise RuntimeError(f"catalog too small ({len(ids)} ids)")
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
}

# Request-body capture for diagnosis: `touch $AGY_DIRECT_HOME/DUMPS_ON` writes every
# outgoing upstream payload to dumps/ (checked live per request, so no restart to toggle).
DUMP_DIR = os.path.join(CONFIG_DIR, "dumps")
DUMP_SENTINEL = os.path.join(CONFIG_DIR, "DUMPS_ON")

# Thinking models REQUIRE a thinkingBudget upstream or the request is rejected/wedges.
THINKING_BUDGET = {"gemini-3.1-pro-low": 300}
THINKING = os.environ.get("AGY_DIRECT_THOUGHTS", "0") == "1"

def logerr(msg):
    try:
        with open(os.path.join(CONFIG_DIR, "bridge.err.log"), "a") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass

_STATS = {'requests': 0, 'last_ts': 0, 'errors': 0}
_STATS_LOCK = threading.Lock()

_tok_lock = threading.Lock()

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
            return cur.rowcount
    except Exception:
        return 0

def _sig_touch_mem(tc_id, sig):
    """Record a signature SEEN in an upstream response (so restarts don't matter)."""
    sig_put(tc_id, sig)

_tok = {"access_token": None, "expires": 0}

TOKEN_CANDIDATES = [
    TOKEN_FILE,
    os.path.join(HOME, ".gemini", "gemini-credentials.json"),
]

def load_refresh_token():
    for p in TOKEN_CANDIDATES:
        if os.path.exists(p):
            try:
                with open(p) as f:
                    data = json.load(f)
                rt = data.get("token", {}).get("refresh_token") if isinstance(data.get("token"), dict) else None
                if not rt:
                    rt = data.get("refresh_token")
                if rt:
                    return rt
            except Exception:
                continue
    accounts_dir = os.path.join(HOME, ".gemini", "accounts")
    if os.path.isdir(accounts_dir):
        for fname in sorted(os.listdir(accounts_dir)):
            if fname.endswith(".json"):
                try:
                    with open(os.path.join(accounts_dir, fname)) as f:
                        data = json.load(f)
                    rt = data.get("token", {}).get("refresh_token") if isinstance(data.get("token"), dict) else None
                    if not rt:
                        rt = data.get("refresh_token")
                    if rt:
                        return rt
                except Exception:
                    continue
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
        client = load_oauth_client()
        rt = load_refresh_token()
        data = urllib.parse.urlencode({
            "client_id": client["client_id"], "client_secret": client["client_secret"],
            "refresh_token": rt, "grant_type": "refresh_token"}).encode()
        req = urllib.request.Request("https://oauth2.googleapis.com/token", data=data, method="POST")
        with urllib.request.urlopen(req, timeout=30) as r:
            o = json.load(r)
        tok = {"access_token": o["access_token"], "expires": time.time() + o.get("expires_in", 3600)}
        _tok.update(tok)
        tmp_path = None
        try:
            cache_dir = os.path.dirname(TOKEN_CACHE) or "."
            os.makedirs(cache_dir, exist_ok=True)
            with tempfile.NamedTemporaryFile("w", dir=cache_dir, prefix=".token_cache_", suffix=".tmp", delete=False) as tf:
                tmp_path = tf.name
                json.dump(tok, tf)
            os.replace(tmp_path, TOKEN_CACHE)
        except Exception:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        return tok["access_token"]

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
        chunk = read_fn(65536)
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

_POOL = []
_POOL_LOCK = threading.Lock()
_POOL_MAX = 8
_POOL_IDLE_TTL = 55.0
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
    hdrs = dict(headers or {})
    if body_bytes and len(body_bytes) >= 1024 and not any(k.lower() == "content-encoding" for k in hdrs):
        body_bytes = gzip.compress(body_bytes, compresslevel=1)
        hdrs["Content-Encoding"] = "gzip"
    return body_bytes, hdrs

def _cloud_request(method, path, body_bytes, headers, timeout):
    hdrs = dict(headers or {})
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
        raw = resp.read()
    except Exception:
        _pool_close(conn)
        raise
    if resp.will_close:
        _pool_close(conn)
    else:
        _pool_put(conn)
    return resp.status, resp.reason, resp.headers, raw

def _cloud_post(path, payload, headers=None, timeout=30):
    body = json.dumps(payload, separators=(",", ":")).encode() if not isinstance(payload, (bytes, bytearray)) else bytes(payload)
    hdrs = {"User-Agent": UA, "Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    status, reason, resp_hdrs, raw = _cloud_post_raw(path, body, headers=hdrs, timeout=timeout)
    if status >= 400:
        raise urllib.error.HTTPError(f"https://{HOST}{path}", status, reason, resp_hdrs, io.BytesIO(raw))
    return json.loads(raw)

def _cloud_stream(path, body_bytes, headers=None, timeout=180):
    body_bytes, hdrs = _maybe_gzip(body_bytes, headers)
    conn, resp = _cloud_request("POST", path, body_bytes, hdrs, timeout)
    if resp.status >= 400:
        try:
            raw = resp.read()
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

def call_upstream(body_bytes, timeout=180):
    for attempt in range(2):
        at = get_access_token()
        try:
            return _cloud_stream(
                "/v1internal:streamGenerateContent?alt=sse",
                body_bytes,
                headers={"Authorization": f"Bearer {at}", "User-Agent": UA, "Content-Type": "application/json"},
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
            raise
    raise RuntimeError("unreachable")

# ---- OpenAI request -> CloudCode request mapping ----

ROLE_MAP = {"user": "user", "assistant": "model", "system": None, "tool": "user"}

# --- multimodal content (added 2026-10-12) -------------------------------------
_IMAGE_FETCH_MAX = 12 * 1024 * 1024
_IMAGE_FETCH_TIMEOUT = 30

def _image_url_to_part(url):
    """data: URL or http(s) URL -> Gemini inlineData part; None when it cannot be inlined."""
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
            req = urllib.request.Request(url, headers={"User-Agent": "agy-direct-bridge/1.0"})
            with urllib.request.urlopen(req, timeout=_IMAGE_FETCH_TIMEOUT) as resp:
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
        if role == "system":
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
    # tools catalog
    cc_tools = None
    if tools:
        decls = []
        for t in tools:
            fn = t.get("function", t)
            decls.append({"name": fn.get("name"), "description": fn.get("description", ""),
                          "parameters": fn.get("parameters", {"type": "object", "properties": {}})})
        cc_tools = [{"functionDeclarations": decls}]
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

def _claude_safe_schema(node):
    """Anthropic-on-Vertex accepts exactly ONE concrete type per schema node. A union
    spec (JSON-Schema `anyOf`/`oneOf`, or a `type` list) is rejected with
    upstream 400 'input_schema: JSON schema is invalid. It must match JSON Schema
    draft 2020-12'. Gemini on the same lane accepts unions, Claude does not.
    Promote the first branch and drop the union; keep description and everything else.
    Applied to Claude models only, so what already works is untouched."""
    if isinstance(node, list):
        return [_claude_safe_schema(x) for x in node]
    if not isinstance(node, dict):
        return node
    t = node.get("type")
    if isinstance(t, list) and t:
        node["type"] = t[0]
    union = node.get("anyOf") or node.get("oneOf")
    if union:
        node.pop("anyOf", None); node.pop("oneOf", None)
        if "type" not in node:
            branch = next((b for b in union if isinstance(b, dict)), {})
            for k, v in _claude_safe_schema(dict(branch)).items():
                node.setdefault(k, v)
    for k in ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas"):
        if isinstance(node.get(k), dict):
            node[k] = {pk: _claude_safe_schema(pv) for pk, pv in node[k].items()}
    for k in ("items", "not", "contains", "propertyNames"):
        if isinstance(node.get(k), (dict, list)):
            node[k] = _claude_safe_schema(node[k])
    return node

# Gemini rejects JSON-Schema keywords such as $schema and propertyNames.
# Reduce every tool schema to the OpenAPI subset Gemini accepts (non-Claude path).
_SCHEMA_KEEP = {"type", "description", "properties", "required", "items", "enum", "format",
                "nullable", "minItems", "maxItems", "minimum", "maximum", "title"}


def _clean_schema(node):
    """Reduce a JSON Schema to the OpenAPI subset Gemini function declarations accept."""
    if isinstance(node, list):
        return [_clean_schema(item) for item in node]
    if not isinstance(node, dict):
        return node
    out = {}
    if "const" in node and "enum" not in node and not isinstance(node["const"], (bool, type(None))):
        out["enum"] = [str(node["const"])]
    for key, value in node.items():
        if key == "properties" and isinstance(value, dict):
            out[key] = {name: _clean_schema(sub) for name, sub in value.items()}
        elif key == "anyOf" and isinstance(value, list):
            variants = [_clean_schema(v) for v in value if not (isinstance(v, dict) and v.get("type") == "null")]
            if len(variants) == 1:
                out.update(variants[0])
                out.setdefault("nullable", True)
            elif variants:
                out["anyOf"] = variants
        elif key == "type" and isinstance(value, list):
            kinds = [k for k in value if k != "null"]
            out["type"] = kinds[0] if kinds else "string"
            if "null" in value:
                out["nullable"] = True
        elif key == "enum" and isinstance(value, list):
            values = [v for v in value if not isinstance(v, (bool, type(None)))]
            if values:
                out["enum"] = [str(v) for v in values]
        elif key in _SCHEMA_KEEP:
            out[key] = _clean_schema(value) if key == "items" else value
    required = out.get("required")
    if isinstance(required, list) and isinstance(out.get("properties"), dict):
        out["required"] = [r for r in required if r in out["properties"]]
    return out


_TOOL_SCHEMA_CACHE = OrderedDict()
_TOOL_SCHEMA_CACHE_MAX = 32
_TOOL_SCHEMA_LOCK = threading.Lock()


def _clean_cc_tools(tools, is_claude):
    if not tools:
        return None
    key = (
        bool(is_claude),
        hashlib.blake2b(
            json.dumps(tools, sort_keys=True, separators=(",", ":")).encode(),
            digest_size=16,
        ).digest(),
    )
    with _TOOL_SCHEMA_LOCK:
        cached = _TOOL_SCHEMA_CACHE.get(key)
        if cached is not None:
            _TOOL_SCHEMA_CACHE.move_to_end(key)
            return copy.deepcopy(cached)
    decls = []
    for t in tools:
        fn = t.get("function", t)
        raw_params = fn.get("parameters", {"type": "object", "properties": {}})
        if is_claude:
            cleaned = _clean_schema(_claude_safe_schema(copy.deepcopy(raw_params or {})))
        else:
            cleaned = _clean_schema(raw_params or {"type": "object"})
        decls.append({
            "name": fn.get("name"),
            "description": fn.get("description", ""),
            "parameters": cleaned,
        })
    cc_tools = [{"functionDeclarations": decls}]
    with _TOOL_SCHEMA_LOCK:
        if key in _TOOL_SCHEMA_CACHE:
            _TOOL_SCHEMA_CACHE.move_to_end(key)
        _TOOL_SCHEMA_CACHE[key] = cc_tools
        while len(_TOOL_SCHEMA_CACHE) > _TOOL_SCHEMA_CACHE_MAX:
            _TOOL_SCHEMA_CACHE.popitem(last=False)
    return copy.deepcopy(cc_tools)


def build_request(model, messages, tools, tool_choice, stream, request_id, params=None):
    is_claude = "claude" in (model or "").lower()
    contents, system_parts, _ = map_messages(messages, None, tool_choice, model=model)
    cc_tools = _clean_cc_tools(tools, is_claude) if tools else None
    request = {"contents": contents}
    if system_parts:
        request["systemInstruction"] = {"role": "user", "parts": [{"text": "\n\n".join(system_parts)}]}
    if cc_tools:
        request["tools"] = cc_tools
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
    request["generationConfig"] = gc
    h = hashlib.sha256()
    if system_parts:
        h.update(system_parts[0].encode("utf-8", "ignore"))
    if contents:
        h.update(json.dumps(contents[0], sort_keys=True).encode("utf-8", "ignore"))
    sid = str(params.get("user") or params.get("session_id") or "")
    request["sessionId"] = sid if sid else f"sess-{h.hexdigest()[:20]}"
    upstream_model = MODEL_ALIASES.get(model, model)
    return {"project": PROJECT, "requestId": request_id, "request": request,
            "model": upstream_model, "userAgent": "antigravity", "requestType": "agent"}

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
            self._json(200, {"status": "ok" if ok else "degraded", "lane": "agy-direct", "requests": reqs, "last_ts": last_ts, "errors": errs, "models": models, "port": PORT})
        elif self.path == "/v1/models":
            with _MODELS_LOCK:
                models = list(MODELS)
            self._json(200, {"object": "list", "data": [
                {"id": m, "object": "model", "owned_by": "agy-direct"} for m in models]})
        else:
            self._json(404, {"error": {"message": "not found"}})
    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self._json(404, {"error": {"message": "not found"}})
            return
        try:
            n = int(self.headers.get("Content-Length", "0") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception as e:
            self._json(400, {"error": {"message": f"bad json: {e}"}})
            return
        model = body.get("model", "gemini-3.8-flash-high")
        stream = bool(body.get("stream"))
        with _STATS_LOCK:
            _STATS['requests'] += 1
            _STATS['last_ts'] = time.time()
            req_num = _STATS['requests']
        print(f"REQ {req_num} model={model} stream={stream}", flush=True)
        rid = f"direct-{int(time.time()*1000)}-{os.getpid()}-{req_num}"
        req = build_request(model, body.get("messages") or [], body.get("tools"),
                            body.get("tool_choice"), stream, rid, params=body)
        payload = json.dumps(req, separators=(",", ":")).encode()
        if os.path.exists(DUMP_SENTINEL):
            try:
                os.makedirs(DUMP_DIR, exist_ok=True)
                with open(os.path.join(DUMP_DIR, f"{time.strftime('%Y%m%d-%H%M%S')}-{model}.json"), "w") as f:
                    f.write(json.dumps(req, indent=1))
            except Exception as ex:
                logerr(f"dump failed: {ex}")
        t0 = time.time()
        try:
            resp = call_upstream(payload)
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
                    req2 = build_request(model, body.get("messages") or [], body.get("tools"),
                                         body.get("tool_choice"), stream, rid + "-degraded", params=body)
                    _degrade_tool_parts(req2)
                    logerr("retrying with degraded tool parts (unsigned history)")
                    resp = call_upstream(json.dumps(req2, separators=(",", ":")).encode())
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
                self._json(e.code if e.code in (429, 503) else 502, {
                    "error": {"message": f"upstream {e.code}: {err}", "type": "upstream_error"}})
                return
        except Exception as e:
            with _STATS_LOCK:
                _STATS['errors'] += 1
            self._json(502, {"error": {"message": f"upstream: {e}", "type": "upstream_error"}})
            return

        cmpl_id = f"chatcmpl-{rid}"
        created = int(time.time())
        try:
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
                    send_chunk(f"data: {json.dumps(obj)}\n\n".encode("utf-8"))

                sse({"id": cmpl_id, "object": "chat.completion.chunk", "created": created,
                     "model": model, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]})
            else:
                def sse(obj):
                    pass

            full_text, thought_buf, tool_calls, finish, usage_meta = [], [], [], None, {}
            for frame in parse_sse_stream(resp):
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
                        sse({"id": cmpl_id, "object": "chat.completion.chunk", "created": created, "model": model,
                             "choices": [{"index": 0, "delta": {"tool_calls": [{"index": len(tool_calls)-1, **tc}]}, "finish_reason": None}]})
                if pending_sigs:
                    sig_put_batch(pending_sigs)

            final_content = "".join(full_text)
            _est_pt = sum(len(str(m.get("content") or "")) for m in (body.get("messages") or [])) // 4
            _est_ct = max(1, len(final_content) // 4)
            _pt = int(usage_meta.get("promptTokenCount") or _est_pt)
            _ct = int(usage_meta.get("candidatesTokenCount") or _est_ct)
            _cached = int(usage_meta.get("cachedContentTokenCount") or 0)
            _thoughts = int(usage_meta.get("thoughtsTokenCount") or 0)
            _usage_obj = {
                "prompt_tokens": _pt,
                "completion_tokens": _ct,
                "total_tokens": int(usage_meta.get("totalTokenCount") or (_pt + _ct)),
                "prompt_tokens_details": {"cached_tokens": _cached},
                "completion_tokens_details": {"reasoning_tokens": _thoughts},
            }
            if THINKING and thought_buf:
                final_content = "<thought>\n" + "\n".join(thought_buf) + "\n</thought>\n" + final_content

            if stream:
                sse({"id": cmpl_id, "object": "chat.completion.chunk", "created": created, "model": model,
                     "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if tool_calls else "stop"}]})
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
                                              "finish_reason": "tool_calls" if tool_calls else "stop"}],
                                 "usage": _usage_obj})
            secs = time.time() - t0
            print(f"completion model={model} stream={stream} seconds={secs:.1f} tools={len(tool_calls)} chars={len(final_content)} pt={_pt} cached={_cached} ct={_ct}", flush=True)
        except (BrokenPipeError, ConnectionResetError):
            pass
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
    print(f"agy-direct bridge on :{PORT} thoughts={THINKING}", flush=True)
    srv = ThreadingHTTPServerAll(("127.0.0.1", PORT), Handler)
    threading.Thread(target=refresh_models, daemon=True).start()
    threading.Thread(target=_models_loop, daemon=True).start()
    threading.Thread(target=sig_prune, daemon=True).start()
    srv.serve_forever()
