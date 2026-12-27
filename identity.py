"""Wire-identity helpers for the direct AGY lane.

No network, no secrets: only the public client identity values and the
request/trajectory correlation ids that the Antigravity client sends.
"""
import base64
import hashlib
import json
import os
import plistlib
import re
import sys
import tempfile
import threading
import time
import uuid

DEFAULT_APP_VERSION = "2.43.1"
# The 2.43.1 hub build token from language_server build metadata
# ("changelist 1051944599 with baseline 1049832763"); the literal appears 5x.
DEFAULT_BUILD = "1051944599"


APP_BUNDLE = "/Applications/Antigravity.app"
_CHANGELIST_RE = re.compile(rb"changelist (\d+) with baseline")


def _state_dir():
    env = os.environ.get("AGY_BRIDGE_HOME")
    return os.path.expanduser(env or os.path.join("~", ".config", "agy-bridge"))


def _scan_changelist(path):
    try:
        with open(path, "rb") as f:
            tail = b""
            while True:
                chunk = f.read(8 << 20)
                if not chunk:
                    return ""
                m = _CHANGELIST_RE.search(tail + chunk)
                if m:
                    return m.group(1).decode()
                tail = chunk[-64:]
    except OSError:
        return ""


def detect_installed_version(bundle=APP_BUNDLE):
    """Read the installed app's plist version and language_server changelist."""
    try:
        with open(os.path.join(bundle, "Contents", "Info.plist"), "rb") as f:
            version = str(plistlib.load(f).get("CFBundleShortVersionString") or "")
    except Exception:
        return {}
    if not version:
        return {}
    build = _scan_changelist(os.path.join(bundle, "Contents", "Resources", "bin", "language_server"))
    return {"version": version, "build": build}


def refresh_installed_version(bundle=APP_BUNDLE):
    """Detect the installed app and persist it for the next request/start."""
    found = detect_installed_version(bundle)
    if not found.get("version"):
        return None
    path = os.path.join(_state_dir(), "app_version.json")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(dict(found, checked_at=int(time.time())), f)
        os.replace(tmp, path)
    except OSError:
        pass
    return found


def cached_installed_version():
    try:
        with open(os.path.join(_state_dir(), "app_version.json")) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def app_version(env=None):
    """The app version used in the UA; installed-app cache wins when live."""
    live = env is None
    env = os.environ if env is None else env
    v = (env.get("AGY_BRIDGE_APP_VERSION") or "").strip()
    if v:
        return v
    if live:
        c = (cached_installed_version().get("version") or "").strip()
        if c:
            return c
    return DEFAULT_APP_VERSION


def app_build(env=None):
    live = env is None
    env = os.environ if env is None else env
    b = (env.get("AGY_BRIDGE_BUILD") or "").strip()
    if b:
        return b
    if live:
        c = (cached_installed_version().get("build") or "").strip()
        if c:
            return c
    return DEFAULT_BUILD


def spaced_json(env=None):
    """Go protojson space the build's changelist parity selects (detrand)."""
    build = app_build(env)
    return build.isdigit() and int(build) % 2 == 1


def space_json(data):
    """Insert a space after each structural comma, leaving string bytes untouched."""
    out = bytearray()
    quoted = escaped = False
    for b in data:
        out.append(b)
        if escaped:
            escaped = False
        elif quoted and b == 0x5C:
            escaped = True
        elif b == 0x22:
            quoted = not quoted
        elif not quoted and b == 0x2C:
            out.append(0x20)
    return bytes(out)


FALLBACK_UA = "antigravity/cli/1.4.0 (aidev_client; os_type=darwin; arch=arm64)"
PROMPT_ID_PREFIX = "antigravity/baic/prompt_id/v1"
LABEL_PRODUCT_ID = "48c6cd67-05ce-4112-a170-ad8e0c7c136c"
LABEL_SERVICE_ID = "a153-a454-6272"

# Headers that are provably not on the app's consumer CCPA path
# (docs/re/ccpa-headers.md §5). They are never in the default set; the
# AGY_BRIDGE_EXTRA_HEADERS allowlist is the only way to emit one.
NEVER_SENT = (
    "Accept",  # SSE Accept literals belong to the mcp/interactions packages
    "x-host-ide-version",  # inbound gRPC metadata from the host
    "x-host-browser-enabled",  # inbound gRPC metadata from the host
    "X-Aicode-Trajectory-Id",  # BAIC/AICode/Vertex legs only
    "X-Aicode-Request-Id",  # never originated here; metadata passthrough only
    "X-Cloudaicompanion-Trace-Id",  # response-only
)

# Runtime-computed app headers. Values are only sent when the operator supplies
# them in AGY_BRIDGE_EXTRA_HEADERS; nothing here is guessed.
EXTRA_HEADERS = (
    "X-Aicode-Account-Track",
    "x-goog-sherlog-Link",
    "X-Goog-Ext-525006001-bin",
    "X-Vertex-AI-LLM-Shared-Request-Type",
    "X-Vertex-AI-Labels",
    "goog-originating-logical-product-id",
    "goog-originating-service-id",
    "X-Jetski-Via-Remote-Control",
    "X-Jetski-Remote-Control-Transport",
    "X-Jetski-Remote-Control-User-Agent",
) + NEVER_SENT


def user_agent(env=None):
    """Return the app-shaped User-Agent, overridable by AGY_BRIDGE_UA."""
    env = os.environ if env is None else env
    override = (env.get("AGY_BRIDGE_UA") or "").strip()
    if override:
        return override
    version = app_version(env)
    if not version:
        return FALLBACK_UA
    build = app_build(env)
    suffix = f"; cl={build}" if build else ""
    return f"antigravity/hub/{version} (aidev_client; os_type=darwin; arch=arm64{suffix})"


_CASCADE_CACHE = {}
_CASCADE_CACHE_MAX = 256

# Model id -> the app's internal enum. Only the one pair a live capture showed;
# an unknown model omits the label rather than guessing another model's enum.
MODEL_ENUMS = {"gemini-4-neon-medium": "MODEL_PLACEHOLDER_M533"}
TRAJECTORY_SOURCE = "CORTEX_TRAJECTORY_SOURCE_CASCADE_CLIENT"


def conversation_ids(conversation_id):
    """Per-conversation (cascade id, trajectory id, request counter).

    The app keeps one cascade per conversation for its whole life and one
    trajectory per client run, so both ids must stay stable while the counter
    advances on each request. Bounded cache: oldest conversation is dropped.
    """
    key = conversation_id or ""
    entry = _CASCADE_CACHE.get(key)
    if entry is None:
        if len(_CASCADE_CACHE) >= _CASCADE_CACHE_MAX:
            _CASCADE_CACHE.pop(next(iter(_CASCADE_CACHE)))
        entry = (str(uuid.uuid4()), str(uuid.uuid4()), 0)
    cascade, trajectory, count = entry
    _CASCADE_CACHE[key] = (cascade, trajectory, count + 1)
    return cascade, trajectory, count + 1


_MS_LOCK = threading.Lock()
_MS_LAST = 0


def _epoch_ms():
    """Unix milliseconds, bumped so two turns in the same millisecond stay distinct.

    The last requestId segment is the message step S, which does not move when
    the same turn is retried, so the clock field has to.
    """
    global _MS_LAST
    ms = int(time.time() * 1000)
    with _MS_LOCK:
        if ms <= _MS_LAST:
            ms = _MS_LAST + 1
        _MS_LAST = ms
    return ms


def request_id(conversation_id=None, cascade=None, trajectory=None, step=None):
    """Body requestId: `agent/<cascade>/<epoch_ms>/<trajectory>/<step>`.

    Measured from a live capture (docs/re/live-capture.md). The app sends no
    request-id header at all; this value only ever travels inside the body.
    """
    if cascade is None or trajectory is None:
        cascade, trajectory, step = conversation_ids(conversation_id)
    return f"agent/{cascade}/{_epoch_ms()}/{trajectory}/{step if step is not None else 0}"


def inbound_edges(cascade, step):
    """The app's edge list grammar: `1=<cascade>@<parent_step>|<cascade>`.

    One linear edge for a bridge conversation; empty until there is a previous
    turn. The app's value is a pipe/semicolon list, never JSON.
    """
    if not step or int(step) <= 1:
        return ""
    return f"1={cascade}@{int(step) - 1}|{cascade}"


def _message_text(msg):
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        bits = []
        for part in content:
            if isinstance(part, str):
                bits.append(part)
            elif isinstance(part, dict) and (part.get("type") in (None, "text")) and "text" in part:
                bits.append(part.get("text") or "")
        return "".join(bits)
    return ""


def _user_has_tool_result(msg):
    content = msg.get("content")
    if not isinstance(content, list):
        return False
    return any(isinstance(p, dict) and p.get("type") in ("tool_result", "function_response") for p in content)


def _user_has_payload(msg):
    content = msg.get("content")
    if isinstance(content, str):
        return bool(content)
    return isinstance(content, list) and bool(content)


def turn_metrics(messages):
    """N assistant count, S user-non-tool + assistant + tool steps, E user-request index.

    E is the 0-based index of the latest user message that carries text and no
    tool result. System and developer messages are not steps.
    """
    n = s = requests = 0
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role in ("system", "developer"):
            continue
        if role == "assistant":
            n += 1
            s += 1
        elif role == "tool":
            s += 1
        elif role == "user":
            if _user_has_tool_result(msg):
                s += 1
            elif _message_text(msg).strip() or _user_has_payload(msg):
                s += 1
                if _message_text(msg).strip():
                    requests += 1
    return {"n": n, "s": s, "e": max(requests - 1, 0)}


def execution_id(cascade, e):
    """uuidOf('execution:'+cascade+':'+e): sha256 prefix with UUIDv4 version bits."""
    raw = hashlib.sha256(f"execution:{cascade}:{e}".encode("utf-8")).digest()[:16]
    blob = bytearray(raw)
    blob[6] = (blob[6] & 0x0F) | 0x40
    blob[8] = (blob[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(blob)))


def labels(cascade, trajectory, step, model="", last_execution_id=None,
           inbound_edges=None, used_claude=None, model_enum=None, non_gemini=None,
           request_n=None, step_index=None):
    """request.labels: the app's label block, including trajectory_source and inbound_edges.

    `request_n` / `step_index` override the store step when the caller counted
    the message history. The execution id is omitted when `request_n` is set and
    no id is supplied (first user request, E == 0).
    """
    low = (model or "").lower()
    if used_claude is None:
        used_claude = "claude" in low
    if non_gemini is None:
        non_gemini = not low.startswith("gemini")
    n = step if request_n is None else request_n
    idx = step if step_index is None else step_index
    # Every label is a string on the wire (the app sends "241" and "true"): the
    # field is a proto map<string,string>, and an int here is a 400.
    def flag(b):
        return "true" if b else "false"
    out = {
        "cascade_id": cascade,
        "root_cascade_id": cascade,
        "trajectory_id": trajectory,
        "trajectory_source": TRAJECTORY_SOURCE,
        "request_id": f"{trajectory}-{n}",
        "last_step_index": str(idx),
        "inbound_edges": "[]" if inbound_edges is None else inbound_edges,
        "used_claude": flag(used_claude),
        "used_claude_conservative": flag(used_claude),
        "used_non_gemini_model": flag(non_gemini),
    }
    if request_n is None:
        out["last_execution_id"] = last_execution_id or str(uuid.uuid4())
    elif last_execution_id:
        out["last_execution_id"] = last_execution_id
    enum = model_enum or MODEL_ENUMS.get(model)
    if enum:
        out["model_enum"] = enum
    return out


def trace_id():
    # App-shaped trace id: '0x' + 16 hex chars (language_server.log 'Trace: 0x...').
    return "0x" + os.urandom(8).hex()


def fnv1a64(text):
    h = 0xCBF29CE484222325
    for b in (text or "").encode("utf-8", "ignore"):
        h ^= b
        h = (h * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return h


def session_id(conversation_id):
    """Body sessionId: signed decimal FNV-1a-64 of the cascade id.

    Verified against a live capture: fnv1a64(cascade_id) equalled the app's
    sessionId exactly (docs/re/live-capture.md), so callers pass the cascade id.
    """
    h = fnv1a64(conversation_id)
    # strconv.FormatInt(int64(h), 10): same bits, so half of hashes print negative.
    return str(h - (1 << 64) if h >> 63 else h)


def account_track(env=None):
    """X-Aicode-Account-Track value; set AGY_BRIDGE_ACCOUNT_TRACK="" to drop it."""
    env = os.environ if env is None else env
    if "AGY_BRIDGE_ACCOUNT_TRACK" not in env:
        return "consumer"
    return (env.get("AGY_BRIDGE_ACCOUNT_TRACK") or "").strip()


def service_tier(env=None):
    """Normalised tier: only `flex` or `priority` survive; anything else omits."""
    env = os.environ if env is None else env
    tier = (env.get("AGY_BRIDGE_SERVICE_TIER") or "").strip().lower()
    return tier if tier in ("flex", "priority") else ""


def envkind(env=None):
    env = os.environ if env is None else env
    return "nonprod" if (env.get("AGY_BRIDGE_ENV") or "").strip().lower() == "nonprod" else "prod"


def vertex_labels(product=None):
    """X-Vertex-AI-Labels: base64url-nopad of the three-key label JSON."""
    labels = {
        "client": f"antigravity-{product}" if product else "antigravity",
        "goog-originating-logical-product-id": LABEL_PRODUCT_ID,
        "goog-originating-service-id": LABEL_SERVICE_ID,
    }
    raw = json.dumps(labels, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def stream_id_metadata(product=None, envkind="prod"):
    """X-Goog-Ext-525006001-bin: std-base64 of 0x0a || byte(len) || stream id."""
    sid = f"antigravity.{product or 'antigravity'}.env_{envkind}.tier_paid".encode("utf-8")
    # Copied from the app: single-byte length, no varint, truncates above 127 bytes.
    return base64.b64encode(bytes([0x0A, len(sid) & 0xFF]) + sid).decode("ascii")


def _extra_headers(env):
    """Parse AGY_BRIDGE_EXTRA_HEADERS: a JSON object of app header name -> value."""
    raw = (env.get("AGY_BRIDGE_EXTRA_HEADERS") or "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        print("AGY_BRIDGE_EXTRA_HEADERS ignored: not valid JSON", file=sys.stderr)
        return {}
    if not isinstance(data, dict):
        print("AGY_BRIDGE_EXTRA_HEADERS ignored: not a JSON object", file=sys.stderr)
        return {}
    # Allowlist only: the map supplies values for the app's runtime headers, it
    # cannot inject Authorization or anything else.
    return {k: str(v) for k, v in data.items() if k in EXTRA_HEADERS}


def prompt_id(trajectory_id, execution_id):
    """hex(sha256("antigravity/baic/prompt_id/v1" + trajectory + "/" + exec)[:16])."""
    raw = f"{PROMPT_ID_PREFIX}{trajectory_id or ''}/{execution_id or ''}".encode("utf-8", "ignore")
    return hashlib.sha256(raw).hexdigest()[:32]


def _quota_header_enabled(env):
    """X-Goog-User-Project is on by default; AGY_BRIDGE_QUOTA_HEADER=0 is the escape hatch."""
    return (env.get("AGY_BRIDGE_QUOTA_HEADER") or "").strip().lower() not in ("0", "false", "no", "off")


def headers(access_token, project, req_id=None, prompt_id_value=None, trajectory=None, ua=None, env=None):
    """Build the upstream header set: the fixed names the app writes on the CCPA path.

    The app sends seven headers including Host and Content-Length and nothing
    else; there is no request-id header (a live capture settled that), so
    `req_id` is accepted for call-site compatibility and ignored.
    prompt_id_value and trajectory are body-only inputs kept for the
    body-building call sites.
    """
    env = os.environ if env is None else env
    # Insertion order is the wire order for http.client; the app writes User-Agent
    # before Authorization (docs/re/live-capture.md), so this dict starts that way.
    h = {
        "User-Agent": ua or user_agent(env),
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    if prompt_id_value is not None:
        # BAIC leg only (AGY_BRIDGE_BAIC); a consumer Gemini turn sends neither
        # the header nor the body userPromptId.
        h["X-Aicode-Prompt-Id"] = prompt_id_value
    track = account_track(env)
    if track:
        h["X-Aicode-Account-Track"] = track
    if (env.get("AGY_BRIDGE_VERTEX_HEADERS") or "").strip().lower() in ("1", "true", "yes", "on"):
        # Opt-in: the app gates these on an unresolved enum (26) and an unresolved
        # interface predicate, and they are Vertex-only.
        h["X-Vertex-AI-Labels"] = vertex_labels()
        h["X-Goog-Ext-525006001-bin"] = stream_id_metadata(envkind=envkind(env))
    tier = service_tier(env)
    if tier:
        h["X-Vertex-AI-LLM-Shared-Request-Type"] = tier
    h.update(_extra_headers(env))
    # The app sends it whenever a project resolves (non-empty, cloudcode-pa,
    # consumer AI Code URL). Known risk: can 403 SERVICE_DISABLED.
    if project and project != "aicode-consumers" and _quota_header_enabled(env):
        h["X-Goog-User-Project"] = str(project)
    reason = env.get("AGY_BRIDGE_REQUEST_REASON") or ""
    if reason:
        h["X-Goog-Request-Reason"] = reason
    return h


def parse_project(payload):
    """Extract the project id from a loadCodeAssist response, or ''."""
    if not isinstance(payload, dict):
        return ""
    for key in ("cloudaicompanionProject", "project", "projectId"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, dict):
            for nested in ("id", "projectId", "name"):
                found = value.get(nested)
                if isinstance(found, str) and found:
                    return found
    return ""


def load_project_cache(path, token_key=None):
    try:
        with open(path) as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get("project") and time.time() < float(data.get("expires", 0)):
            if token_key is not None and data.get("token_key") != token_key:
                return None
            return data
    except Exception:
        pass
    return None


def save_project_cache(path, project, tier="", ttl=3600, source="loadCodeAssist", token_key=""):
    data = {
        "project": project,
        "tier": tier or "",
        "source": source,
        "token_key": token_key,
        "fetched_at": time.time(),
        "expires": time.time() + ttl,
    }
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".project_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return data
