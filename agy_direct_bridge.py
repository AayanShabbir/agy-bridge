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
import hashlib, json, os, time, threading, queue, re, sys, urllib.request, urllib.parse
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
# restricted to Gemini 3.8 Flash, Claude Sonnet 5.5, and Gemini 4 Argon.
STATIC_MODELS = ["gemini-4-argon", "gemini-4-argon-high", "gemini-4-argon-medium", "gemini-4-argon-low",
                 "gemini-3.8-flash-high", "gemini-3.8-flash-medium", "gemini-3.8-flash-low",
                 "claude-sonnet-5-5", "claude-sonnet-5-5-high", "claude-sonnet-5-5-medium", "claude-sonnet-5-5-low"]
MODELS = list(STATIC_MODELS)  # fallback; replaced by the live upstream catalog
MODELS_REFRESH_S = 6 * 3600
_MODELS_LOCK = threading.Lock()
CATALOG_PREFIXES = ("gemini-3.8-flash", "claude-sonnet-5-5", "gemini-4-argon")

def catalog_id_allowed(mid):
    """Picker/catalog allowlist. Unlisted request ids still pass through to upstream."""
    m = (mid or "").lower()
    if not m or "disabled" in m:
        return False
    return m.startswith(CATALOG_PREFIXES)

def fetch_upstream_models():
    """Model IDs AGY currently serves (fetchAvailableModels), image-only models excluded."""
    req = urllib.request.Request(
        f"https://{HOST}/v1internal:fetchAvailableModels",
        data=json.dumps({"project": PROJECT}).encode(),
        headers={"Authorization": f"Bearer {get_access_token()}", "User-Agent": UA,
                 "Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.load(r)
    ids = {m for m in (data.get("models") or {})
           if "image" not in m and not m.startswith(("chat_", "tab_"))}
    ids |= set(MODEL_ALIASES)  # alias names clients already use stay listed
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
SIG_CACHE = {}
SIG_LOCK = threading.Lock()
SIG_DB = os.path.join(CONFIG_DIR, "signatures.db")

def _sig_db():
    import sqlite3
    con = sqlite3.connect(SIG_DB, timeout=10)
    con.execute("CREATE TABLE IF NOT EXISTS sigs (id TEXT PRIMARY KEY, sig TEXT NOT NULL, ts REAL NOT NULL)")
    return con

def sig_put(tc_id, sig):
    """Persist a thoughtSignature so it survives bridge restarts.
    In-memory alone is NOT enough: a restart mid-conversation loses every
    signature and the next tool-result turn fails upstream with 400."""
    if not tc_id or not sig: return
    with SIG_LOCK:
        SIG_CACHE[tc_id] = sig
    try:
        con = _sig_db()
        con.execute("INSERT OR REPLACE INTO sigs (id, sig, ts) VALUES (?,?,?)", (tc_id, sig, time.time()))
        con.commit(); con.close()
    except Exception:
        pass

def sig_get(tc_id):
    with SIG_LOCK:
        v = SIG_CACHE.get(tc_id)
    if v: return v
    try:
        con = _sig_db()
        row = con.execute("SELECT sig FROM sigs WHERE id=?", (tc_id,)).fetchone()
        if row:
            with SIG_LOCK:
                SIG_CACHE[tc_id] = row[0]
            con.close()
            return row[0]
        con.close()
    except Exception:
        pass
    return ""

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

def get_access_token():
    with _tok_lock:
        if _tok["access_token"] and time.time() < _tok["expires"] - 120:
            return _tok["access_token"]
        try:
            cached = json.load(open(TOKEN_CACHE))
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
        r = urllib.request.urlopen(urllib.request.Request(
            "https://oauth2.googleapis.com/token", data=data, method="POST"), timeout=30)
        o = json.load(r)
        tok = {"access_token": o["access_token"], "expires": time.time() + o.get("expires_in", 3600)}
        _tok.update(tok)
        try:
            json.dump(tok, open(TOKEN_CACHE, "w"))
        except Exception:
            pass
        return tok["access_token"]

def sse_frames(resp_bytes):
    for m in re.finditer(rb"data: (\{.*?\})\r?\n\r?\n", resp_bytes, re.S):
        try:
            yield json.loads(m.group(1))
        except Exception:
            continue

def parse_sse_stream(resp):
    """Incremental SSE reader from a file-like response."""
    buf = b""
    while True:
        chunk = resp.read(4096)
        if not chunk:
            break
        buf += chunk
        while True:
            m = re.search(rb"data: (\{.*?\})\r?\n\r?\n", buf, re.S)
            if not m:
                break
            try:
                yield json.loads(m.group(1))
            except Exception:
                pass
            buf = buf[m.end():]

def call_upstream(body_bytes, timeout=180):
    at = get_access_token()
    req = urllib.request.Request(URL, data=body_bytes, headers={
        "Authorization": f"Bearer {at}", "User-Agent": UA,
        "Content-Type": "application/json"}, method="POST")
    return urllib.request.urlopen(req, timeout=timeout)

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
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except Exception:
                    args = {}
                sig = tc.get("thoughtSignature") or sig_get(tc.get("id"))
                fc_part = {"functionCall": {"name": fn.get("name"), "args": args}}
                if _is_claude and tc.get("id"):
                    # Claude-on-Vertex needs a tool_use.id on every replayed call
                    # (upstream 400 'messages.N.content.0.tool_use.id: Field required').
                    # It must match the functionResponse id of the same turn.
                    fc_part["functionCall"]["id"] = tc.get("id")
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
            fr = {"name": msg.get("name") or msg.get("tool_call_id") or "tool", "response": result}
            tool_id = msg.get("tool_call_id")
            called = any(
                part.get("functionCall", {}).get("name") == fr["name"]
                or (tool_id and part.get("functionCall", {}).get("id") == tool_id)
                for turn in reversed(contents) if turn.get("role") == "model"
                for part in turn.get("parts", [])
            )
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


def build_request(model, messages, tools, tool_choice, stream, request_id, params=None):
    contents, system_parts, cc_tools = map_messages(messages, tools, tool_choice, model=model)
    if cc_tools and "claude" in (model or "").lower():
        for decl in cc_tools[0].get("functionDeclarations", []):
            decl["parameters"] = _clean_schema(_claude_safe_schema(decl.get("parameters") or {}))
    elif cc_tools:
        for decl in cc_tools[0].get("functionDeclarations", []):
            decl["parameters"] = _clean_schema(decl.get("parameters") or {"type": "object"})
    request = {"contents": contents}
    if system_parts:
        request["systemInstruction"] = {"role": "user", "parts": [{"text": "\n\n".join(system_parts)}]}
    if cc_tools:
        request["tools"] = cc_tools
    _budget = THINKING_BUDGET.get(model)
    _m_low = (model or "").lower()
    if _budget is not None:
        gc = {"thinkingConfig": {"includeThoughts": True, "thinkingBudget": _budget}}
    elif _m_low.endswith("-high"):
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
            self._json(200, {"status": "ok" if ok else "degraded", "lane": "agy-direct", "requests": _STATS["requests"], "last_ts": _STATS["last_ts"], "errors": _STATS["errors"],                              "models": MODELS, "port": PORT})
        elif self.path == "/v1/models":
            self._json(200, {"object": "list", "data": [
                {"id": m, "object": "model", "owned_by": "agy-direct"} for m in MODELS]})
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
        print(f"REQ {_STATS['requests']} model={model} stream={stream}", flush=True)
        rid = f"direct-{int(time.time()*1000)}-{os.getpid()}"
        req = build_request(model, body.get("messages") or [], body.get("tools"),
                            body.get("tool_choice"), stream, rid, params=body)
        payload = json.dumps(req).encode()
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
            err = e.read().decode("utf-8", "replace")[:2000]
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
                    resp = call_upstream(json.dumps(req2).encode())
                except urllib.error.HTTPError as e2:
                    err2 = e2.read().decode("utf-8", "replace")[:300]
                    logerr(f"degraded retry failed {e2.code}: {err2[:200]}")
                    self._json(502, {"error": {"message": f"upstream {e2.code}: {err2}", "type": "upstream_error"}})
                    return
                except Exception as ex:
                    logerr(f"degraded retry error: {ex!r}")
                    self._json(502, {"error": {"message": f"upstream: {ex}", "type": "upstream_error"}})
                    return
            else:
                self._json(e.code if e.code in (429, 503) else 502, {
                    "error": {"message": f"upstream {e.code}: {err}", "type": "upstream_error"}})
                return
        except Exception as e:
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
                for i, fc in enumerate(fcs):
                    tc = {"id": f"call_{os.urandom(16).hex()}", "type": "function",
                          "function": {"name": fc.get("name"), "arguments": json.dumps(fc.get("args") or {})}, "thoughtSignature": fc.get("_thoughtSignature") or ""}
                    sig_put(tc["id"], tc["thoughtSignature"])
                    tool_calls.append(tc)
                    if stream:
                        sse({"id": cmpl_id, "object": "chat.completion.chunk", "created": created, "model": model,
                             "choices": [{"index": 0, "delta": {"tool_calls": [{"index": len(tool_calls)-1, **tc}]}, "finish_reason": None}]})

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
            try:
                if not stream:
                    self._json(502, {"error": {"message": f"stream: {e}", "type": "upstream_error"}})
            except Exception:
                pass

class ThreadingHTTPServerAll(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

if __name__ == "__main__":
    os.makedirs(os.path.dirname(TOKEN_CACHE), exist_ok=True)
    print(f"agy-direct bridge on :{PORT} thoughts={THINKING}", flush=True)
    refresh_models()
    threading.Thread(target=_models_loop, daemon=True).start()
    ThreadingHTTPServerAll(("127.0.0.1", PORT), Handler).serve_forever()
