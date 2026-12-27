"""Clearcut telemetry (play.googleapis.com/log) for one bridge process.

Hand-rolled protobuf, no dependencies. Failures are logged and never raised.
A 403 TOS_VIOLATION on the companion stops this loop too (companion._DEAD).
"""
import threading
import time

import identity

URL = "https://play.googleapis.com/log"
_CAP = 1000  # doc queue cap; drop newest
_BATCH = 200
# shortcut: fixed stand-in, replace when startup timings are measured per event
_STARTUP_MS = 30

_LOCK = threading.Lock()
_QUEUE = []
_TIER = ""
_REGION = ""
_STARTED = False


def _varint(n):
    n = int(n) & ((1 << 64) - 1)
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        if n:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _key(field, wire):
    return _varint((field << 3) | wire)


def _svar(field, n):
    return _key(field, 0) + _varint(n)


def _sbytes(field, raw):
    return _key(field, 2) + _varint(len(raw)) + raw


def _sstr(field, text):
    return _sbytes(field, str(text).encode("utf-8"))


def _extra(key, value):
    # bool is a subclass of int; only real ints take int_value (doc: counts and milliseconds).
    raw = _sstr(1, key)
    if isinstance(value, bool) or not isinstance(value, int):
        shown = "true" if value is True else "false" if value is False else str(value)
        raw += _sstr(2, shown)
    else:
        raw += _sstr(2, str(value)) + _svar(3, value)
    return _sbytes(2, raw)


def _runtime():
    raw = b"".join((
        _sstr(1, "electron"),
        _sstr(3, "desktop"),
        _sstr(4, "external"),
        _sstr(5, "darwin"),
        _sstr(7, "unknown"),
    ))
    return _sbytes(4, raw)


def _metadata(event_type, extra):
    raw = _sstr(1, event_type)
    for key, value in (extra or {}).items():
        if value is None:
            continue
        raw += _extra(key, value)
    raw += _runtime()
    return raw


def _extension(event_type, extra, tier, region):
    # Field 6 is last: the app writes this message in documented order, not numeric order.
    return b"".join((
        _sstr(16, "antigravity"),
        _sstr(17, identity.app_version()),
        _sstr(18, "darwin"),
        _sstr(19, "arm64"),
        _sstr(22, tier or ""),
        _svar(24, 1),
        _sstr(25, region or ""),
        _sstr(27, "hub"),
        _sbytes(6, _metadata(event_type, extra)),
    ))


def _log_event(event, tier, region):
    ext = _extension(event["type"], event.get("extra"), tier, region)
    return _svar(1, event["time_ms"]) + _sbytes(6, ext) + _svar(11, 5)


def encode_log_request(events, request_time_ms, tier="", region=""):
    """One LogRequest. `events` are {type, extra, time_ms}."""
    raw = _sbytes(1, _svar(1, 16)) + _svar(2, 2747)
    for event in events:
        raw += _sbytes(3, _log_event(event, tier, region))
    return raw + _svar(4, int(request_time_ms))


def _headers(token):
    return {
        "Content-Type": "application/octet-stream",
        "Authorization": f"Bearer {token}",
        "User-Agent": "Go-http-client/2.0",
        "Accept-Encoding": "gzip",
    }


def reset():
    """Test seam. Clears the queue and lets start() run again."""
    global _TIER, _REGION, _STARTED
    with _LOCK:
        _QUEUE.clear()
        _TIER = ""
        _REGION = ""
        _STARTED = False


def pending():
    with _LOCK:
        return len(_QUEUE)


def enqueue(event_type, extra=None, time_ms=None):
    event = {
        "type": event_type,
        "extra": dict(extra or {}),
        "time_ms": int(time.time() * 1000) if time_ms is None else int(time_ms),
    }
    with _LOCK:
        if len(_QUEUE) >= _CAP:
            return False
        _QUEUE.append(event)
    return True


def note_account(body):
    """paidTier.id, else currentTier.id; regionCode from fetchUserInfo."""
    global _TIER, _REGION
    if not isinstance(body, dict):
        return
    paid = body.get("paidTier") if isinstance(body.get("paidTier"), dict) else {}
    current = body.get("currentTier") if isinstance(body.get("currentTier"), dict) else {}
    tier = str(paid.get("id") or current.get("id") or "")
    region = body.get("regionCode")
    with _LOCK:
        if tier:
            _TIER = tier
        if isinstance(region, str) and region:
            _REGION = region


def note_startup():
    """Cold-start names from the capture: three store loads, then LS and subscribe."""
    enqueue("hub_store_load_succeeded", {"file_type": "app_state"})
    enqueue("hub_store_load_succeeded", {"file_type": "user_config"})
    enqueue("hub_store_load_succeeded")
    enqueue("LS_BINARY_STARTUP", {"durationMs": _STARTUP_MS})
    enqueue("summaries_store_subscribe_called")


def _take(n):
    with _LOCK:
        batch = _QUEUE[:n]
        del _QUEUE[:n]
        return batch, _TIER, _REGION


def _requeue(batch):
    with _LOCK:
        _QUEUE[:0] = batch
        if len(_QUEUE) > _CAP:
            del _QUEUE[_CAP:]


def _drop(status):
    if 200 <= status < 300:
        return True
    if status in (408, 429) or status >= 500:
        return False
    return True


def _log(msg):
    try:
        import agy_bridge
        agy_bridge.logerr(msg)
    except Exception:
        pass


def flush(post, token="test-token"):
    """Send one batch. Drop on 2xx and on 4xx other than 408/429. Keep otherwise."""
    batch, tier, region = _take(_BATCH)
    if not batch:
        return "empty"
    try:
        tok = token() if callable(token) else token
        body = encode_log_request(batch, int(time.time() * 1000), tier, region)
        status = int(post(body, _headers(tok)))
    except Exception as e:
        _requeue(batch)
        _log(f"clearcut: {e}")
        return "kept"
    if _drop(status):
        return "dropped"
    _requeue(batch)
    return "kept"


def _stopped():
    import companion
    return companion._dead()


def loop(sleep, post, rounds=None, token="test-token"):
    """Wait 5s, then flush every 5s. `rounds` stops after that many flushes (tests)."""
    sleep(5)
    n = 0
    while not _stopped():
        flush(post, token)
        n += 1
        if rounds is not None and n >= rounds:
            return
        sleep(5)


def _token():
    import agy_bridge
    return agy_bridge.get_access_token()


def _post(body, headers):
    import httpx
    with httpx.Client(http2=True, trust_env=False, timeout=30) as client:
        client.headers.clear()  # no python UA and no Accept: */*
        resp = client.post(URL, content=body, headers=headers)
        return resp.status_code


def start():
    """Daemon uploader. Idempotent."""
    global _STARTED
    with _LOCK:
        if _STARTED:
            return
        _STARTED = True

    def run():
        try:
            loop(time.sleep, _post, token=_token)
        except Exception as e:
            _log(f"clearcut: {e}")

    threading.Thread(target=run, name="agy-clearcut", daemon=True).start()
