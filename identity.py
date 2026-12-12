"""Wire-identity helpers for the direct AGY lane.

No network, no secrets: only the public client identity values and the
request/trajectory correlation ids that the Antigravity client sends.
"""
import base64
import hashlib
import json
import os
import sys
import tempfile
import time
import uuid

DEFAULT_APP_VERSION = "2.40.0"
DEFAULT_BUILD = "5902526466359296"
FALLBACK_UA = "antigravity/cli/1.4.0 (aidev_client; os_type=darwin; arch=arm64)"
PROMPT_ID_PREFIX = "antigravity/baic/prompt_id/v1"
LABEL_PRODUCT_ID = "48c6cd67-05ce-4112-a170-ad8e0c7c136c"
LABEL_SERVICE_ID = "a153-a454-6272"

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
)


def app_version(env=None):
    """The app version used in the UA, also reported as x-host-ide-version."""
    env = os.environ if env is None else env
    return (env.get("AGY_BRIDGE_APP_VERSION") or DEFAULT_APP_VERSION).strip()


def user_agent(env=None):
    """Return the app-shaped User-Agent, overridable by AGY_BRIDGE_UA."""
    env = os.environ if env is None else env
    override = (env.get("AGY_BRIDGE_UA") or "").strip()
    if override:
        return override
    version = (env.get("AGY_BRIDGE_APP_VERSION") or DEFAULT_APP_VERSION).strip()
    if not version:
        return FALLBACK_UA
    build = (env.get("AGY_BRIDGE_BUILD") or DEFAULT_BUILD).strip()
    suffix = f"; cl={build}" if build else ""
    return f"antigravity/hub/{version} (aidev_client; os_type=darwin; arch=arm64{suffix})"


def request_id(conversation_id=None):
    """App-shaped request id: `<conversation_id>/<uuid4>`.

    Matches ccpa.ComputeRequestID's first branch. The `req_vrtx_` shape is a
    server-generated response id and is never emitted here.
    """
    return f"{conversation_id or 'unknown'}/{uuid.uuid4()}"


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
    """Body sessionId: decimal FNV-1a-64 of the conversation id.

    The app hashes a string at requestOptions+0x60 whose identity (cascade vs
    trajectory id) is unverified; this keeps the value opaque.
    """
    # shortcut: unsigned decimal; the app's FormatInt(int64) form would carry a
    # leading '-' for half of hashes, upgrade if a capture shows one.
    return str(fnv1a64(conversation_id))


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


def headers(access_token, project, req_id=None, prompt_id_value=None, trajectory=None, ua=None,
            browser_enabled="true", env=None):
    """Build the upstream header set. Unknown values are omitted, not guessed."""
    env = os.environ if env is None else env
    h = {
        "Authorization": f"Bearer {access_token}",
        "User-Agent": ua or user_agent(env),
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "X-Cloudaicompanion-Trace-Id": trace_id(),
        "x-host-ide-version": app_version(env),
        "x-host-browser-enabled": browser_enabled,
    }
    if req_id:
        h["X-Aicode-Request-Id"] = str(req_id)
    if prompt_id_value is not None:
        h["X-Aicode-Prompt-Id"] = prompt_id_value
    if trajectory:
        h["X-Aicode-Trajectory-Id"] = str(trajectory)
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
    # Opt-in only: live testing showed body-only project works and this header can
    # trigger SERVICE_DISABLED. Enable with AGY_BRIDGE_QUOTA_HEADER=1.
    if (project and project != "aicode-consumers"
            and env.get("AGY_BRIDGE_QUOTA_HEADER", "").strip().lower() in ("1", "true", "yes", "on")):
        h["X-Goog-User-Project"] = str(project)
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
