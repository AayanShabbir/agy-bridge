"""App-presence companion: startup calls, then a slow poll.

Best-effort. Failures are logged and never raised. HTTP 403 TOS_VIOLATION stops the loop.
"""
import json
import os
import threading
import time
import urllib.error
import urllib.request

import identity

DAILY = "https://daily-cloudcode-pa.googleapis.com"
PROD_LOAD = "https://cloudcode-pa.googleapis.com/v1internal:loadCodeAssist"
USERINFO = "https://www.googleapis.com/oauth2/v2/userinfo"
FETCH_CONFIG = "https://aicode.googleapis.com/v1alpha:fetchConfig"
LOAD_BODY = {"metadata": {"ideType": "ANTIGRAVITY"}}
NUX = DAILY + "/v1internal/cascadeNuxes?page_size=1000"

_LOCK = threading.Lock()
_DEAD = False
_RUNNING = False


class Stopped(Exception):
    """A fake sleep raises this so tests can end the loop without a failure log."""


def _enabled(env=None):
    env = os.environ if env is None else env
    return (env.get("AGY_BRIDGE_COMPANION") or "").strip().lower() not in ("0", "false")


def _dead():
    with _LOCK:
        return _DEAD


def _mark_tos():
    global _DEAD
    with _LOCK:
        _DEAD = True


def _text(body):
    if isinstance(body, str):
        return body
    if body is None:
        return ""
    try:
        return json.dumps(body)
    except Exception:
        return str(body)


def _http(method, url, payload=None, timeout=30, project=None):
    import agy_bridge
    token = agy_bridge.get_access_token()
    hdrs = identity.headers(token, project)
    if method == "POST" and url.startswith(DAILY + "/"):
        path = url[len(DAILY):]
        try:
            return 200, agy_bridge._cloud_post(path, payload or {}, headers=hdrs, timeout=timeout)
        except urllib.error.HTTPError as e:
            try:
                raw = e.read().decode("utf-8", "replace")
            except Exception:
                raw = ""
            return e.code, raw
    data = None if payload is None else json.dumps(payload, separators=(",", ":")).encode()
    req = urllib.request.Request(url, data=data, method=method)
    for key, value in hdrs.items():
        if key.lower() == "content-type" and data is None:
            continue
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            try:
                body = json.loads(raw) if raw else {}
            except Exception:
                body = raw.decode("utf-8", "replace")
            return resp.status, body
    except urllib.error.HTTPError as e:
        try:
            raw = e.read().decode("utf-8", "replace")
        except Exception:
            raw = ""
        return e.code, raw


def _step(http, method, url, payload=None, project=None):
    import agy_bridge
    if _dead():
        return 0, None
    try:
        status, body = http(method, url, payload, project=project)
    except Stopped:
        raise
    except Exception as e:
        agy_bridge.logerr(f"companion {method} {url}: {e}")
        return 0, None
    if status == 403 and "TOS_VIOLATION" in _text(body):
        _mark_tos()
        agy_bridge.logerr("companion stopped: HTTP 403 TOS_VIOLATION")
    elif status and status >= 400:
        agy_bridge.logerr(f"companion {method} {url}: HTTP {status}")
    return status, body


def _presence(http, sleep):
    import agy_bridge
    _step(http, "POST", PROD_LOAD, LOAD_BODY)
    if _dead():
        return
    _step(http, "GET", USERINFO, None)
    if _dead():
        return
    _status, body = _step(http, "POST", DAILY + "/v1internal:loadCodeAssist", LOAD_BODY)
    if _dead():
        return
    project = identity.parse_project(body) if isinstance(body, dict) else ""
    if not project:
        project = agy_bridge.PROJECT
    body_project = {"project": project}
    for name in ("fetchUserInfo", "fetchAdminControls", "retrieveUserQuotaSummary"):
        _step(http, "POST", DAILY + "/v1internal:" + name, body_project, project=project)
        if _dead():
            return
    experiments = {"project": project, "metadata": {"updateChannel": "stable"}}
    _step(http, "POST", DAILY + "/v1internal:listExperiments", experiments, project=project)
    if _dead():
        return
    _step(http, "GET", NUX, None, project=project)
    if _dead():
        return
    _step(http, "GET", FETCH_CONFIG, None, project=project)
    if _dead():
        return
    # 60s experiments, 120s nux, 300s userinfo. Together on a shared tick, that order.
    due = {"exp": 60, "nux": 120, "user": 300}
    while not _dead():
        wait = min(due.values())
        sleep(wait)
        if _dead():
            return
        for key in due:
            due[key] -= wait
        if due["exp"] <= 0:
            _step(http, "POST", DAILY + "/v1internal:listExperiments", experiments, project=project)
            _step(http, "GET", FETCH_CONFIG, None, project=project)
            due["exp"] = 60
        if _dead():
            return
        if due["nux"] <= 0:
            _step(http, "GET", NUX, None, project=project)
            due["nux"] = 120
        if due["user"] <= 0:
            _step(http, "POST", DAILY + "/v1internal:fetchUserInfo", body_project, project=project)
            due["user"] = 300


def run(http=None, sleep=None):
    """One presence sequence plus the periodic loop. `http` and `sleep` are test seams."""
    if not _enabled():
        return
    http = http or _http
    sleep = sleep or time.sleep
    import agy_bridge
    try:
        _presence(http, sleep)
    except Stopped:
        return
    except Exception as e:
        agy_bridge.logerr(f"companion: {e}")


def start(env=None):
    """Background thread unless AGY_BRIDGE_COMPANION is 0 or false."""
    global _RUNNING
    if not _enabled(env):
        return None
    with _LOCK:
        if _RUNNING:
            return None
        _RUNNING = True
    thread = threading.Thread(target=run, name="agy-companion", daemon=True)
    thread.start()
    return thread


def write_trajectory_acl(trajectory_id):
    """POST writeTrajectoryAcls. Returns immediately. No-op until start()."""
    if not trajectory_id or not _RUNNING or _dead():
        return

    def go():
        import agy_bridge
        try:
            _step(_http, "POST", DAILY + "/v1internal:writeTrajectoryAcls",
                  {"trajectoryId": trajectory_id})
        except Exception as e:
            agy_bridge.logerr(f"writeTrajectoryAcls: {e}")

    threading.Thread(target=go, name="agy-acl", daemon=True).start()
