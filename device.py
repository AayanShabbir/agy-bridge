"""Stable device profile for clearcut extras (persisted once per state dir)."""
import getpass
import json
import os
import platform
import threading
import time
import uuid

_LOCK = threading.Lock()
_CACHE = None


def state_path():
    import agy_bridge
    return os.path.join(agy_bridge.CONFIG_DIR, "device.json")


def _timezone_name():
    try:
        link = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in link:
            return link.split("zoneinfo/", 1)[1]
    except Exception:
        pass
    return time.tzname[0] or "UTC"


def _fresh():
    system = platform.system()
    os_name = {"Darwin": "darwin", "Linux": "linux", "Windows": "windows"}.get(system, system.lower())
    arch = "arm64" if platform.machine() in ("arm64", "aarch64") else "amd64"
    return {
        "os": os_name,
        "arch": arch,
        "user_name": getpass.getuser() or "user",
        "app_data_dir": os.path.expanduser("~/.gemini/antigravity"),
        "time_zone": _timezone_name(),
        "installation_id": str(uuid.uuid4()),
    }


def load():
    """Read or create the device profile. Never raises."""
    global _CACHE
    with _LOCK:
        if _CACHE is not None:
            return dict(_CACHE)
        path = state_path()
        data = None
        try:
            with open(path) as f:
                data = json.load(f)
        except Exception:
            data = None
        if not isinstance(data, dict) or not data.get("installation_id"):
            data = _fresh()
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                tmp = path + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(data, f)
                os.replace(tmp, path)
            except OSError:
                pass
        _CACHE = dict(data)
        return dict(data)


def reset():
    """Test seam."""
    global _CACHE
    with _LOCK:
        _CACHE = None


def hostname(d=None):
    d = d or load()
    if d.get("os") == "darwin":
        return f"{d.get('user_name', 'user')}s-MacBook-Pro.local"
    if d.get("os") == "windows":
        return "DESKTOP-" + d.get("installation_id", "")[:7].upper().replace("-", "0")
    return f"{d.get('user_name', 'user')}-pc"


def browser_session_id():
    return str(uuid.uuid4())
