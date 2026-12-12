"""Wire-identity helpers for the direct AGY lane.

No network, no secrets: only the public client identity values and the
request/trajectory correlation ids that the Antigravity client sends.
"""
import hashlib
import json
import os
import secrets
import sys
import tempfile
import time

DEFAULT_APP_VERSION = "2.40.0"
DEFAULT_BUILD = "5902526466359296"
FALLBACK_UA = "antigravity/cli/1.4.0 (aidev_client; os_type=darwin; arch=arm64)"
_B62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"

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


def request_id():
    # App-shaped request id: req_vrtx_ + 24 base62 chars (see docs/AGY_CLIENT_RE_FINDINGS.md).
    return "req_vrtx_" + "".join(secrets.choice(_B62) for _ in range(24))


def trace_id():
    # App-shaped trace id: '0x' + 16 hex chars (language_server.log 'Trace: 0x...').
    return "0x" + os.urandom(8).hex()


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


def prompt_id(prompt_text):
    raw = (prompt_text or "").encode("utf-8", "ignore")
    return "p-" + hashlib.sha256(raw).hexdigest()[:24]


def headers(access_token, project, req_id=None, prompt=None, trajectory=None, ua=None,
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
    if prompt is not None:
        h["X-Aicode-Prompt-Id"] = prompt_id(prompt)
    if trajectory:
        h["X-Aicode-Trajectory-Id"] = str(trajectory)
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
