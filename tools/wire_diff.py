#!/usr/bin/env python3
"""Diff the app's proven request against the bridge's actual request.

No network, no credentials: the four transport funnels are stubbed with
recorders and the request is built with a placeholder token. A difference is
not an error; only a harness failure exits non-zero.

    ~/.hermes/cache/scratch/.venv_pytest/bin/python tools/wire_diff.py
    ~/.hermes/cache/scratch/.venv_pytest/bin/python tools/wire_diff.py --write
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import agy_bridge as bridge  # noqa: E402
import identity  # noqa: E402

SPEC_PATH = os.path.join(ROOT, "docs", "re", "app-request-spec.json")
DOC_PATH = os.path.join(ROOT, "docs", "WIRE-PARITY-MATRIX.md")
PATH = "/v1internal:streamGenerateContent?alt=sse"
TOKEN = "test-token"  # placeholder, never a real credential
PROJECT = "aicode-consumers"  # bridge.PROJECT; no project lookup, no disk state
CONV = "sess-fixture"  # conversation id stand-in
EXEC_ID = "exec-fixture"
MODEL = "gemini-4-hydrogen-high"
MESSAGES = [{"role": "system", "content": "be terse"},
            {"role": "user", "content": "hello"}]
TOOLS = [{"type": "function", "function": {"name": "ping", "description": "p",
                                           "parameters": {"type": "object", "properties": {}}}}]
FUNNELS = ("_cloud_stream", "_cloud_request", "_h2_stream", "_go_stream")
VERDICTS = ("EXACT", "VALUE_ONLY", "SHAPE_ONLY", "EXTRA_IN_BRIDGE",
            "MISSING_IN_BRIDGE", "UNVERIFIED")


class _Captured(Exception):
    pass


def _final_headers(funnel, hdrs):
    """Headers the transport would put on the wire, gzip-accept and Connection included."""
    h = dict(hdrs or {})
    # All three transports end up sending gzip accept: http.client gets it from
    # _with_gzip_accept, and Go's transport adds it when the header is absent.
    if funnel in ("_cloud_request", "_h2_stream", "_go_stream"):
        h = bridge._with_gzip_accept(h)
    if funnel == "_cloud_request":
        h["Connection"] = "keep-alive"
    if funnel == "_h2_stream":
        h.pop("Connection", None)
    return h


def _record(funnel, args, kwargs):
    if funnel == "_cloud_request":
        method, path, body, headers, timeout = args
    elif funnel == "_cloud_stream":
        path, body = args[0], args[1]
        headers = kwargs.get("headers", args[2] if len(args) > 2 else None)
    else:
        path, body, headers = args[0], args[1], args[2]
    raise _Captured({"funnel": funnel, "path": path, "body": body,
                     "headers": _final_headers(funnel, headers)})


def _configs():
    return [
        ("default", {}),
        ("AGY_BRIDGE_BAIC=1", {"AGY_BRIDGE_BAIC": "1"}),
        ("VERTEX_HEADERS=1 + SERVICE_TIER=flex",
         {"AGY_BRIDGE_VERTEX_HEADERS": "1", "AGY_BRIDGE_SERVICE_TIER": "flex"}),
        ("TRANSPORT=go", {"TRANSPORT": "go"}),
    ]


def _apply_env(env, old):
    for k, v in env.items():
        old.setdefault(k, os.environ.get(k))
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def _restore_env(old):
    for k, v in old.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def capture(name, env):
    """Build the real outbound request for one config and record the funnel it hits."""
    old_env, old_mode, old_sidecar = {}, bridge._HTTP_MODE, None
    originals = {f: getattr(bridge, f) for f in FUNNELS}
    try:
        _apply_env(env, old_env)
        if env.get("TRANSPORT") == "go":
            bridge._HTTP_MODE = "go"
            old_sidecar = bridge._sidecar_path
            bridge._sidecar_path = lambda: "/bin/true"  # slot check only, never spawned
        baic = (os.environ.get("AGY_BRIDGE_BAIC") or "").strip().lower() in ("1", "true", "yes", "on")
        # build_request derives the app-shaped ids from the conversation; nothing to pass in.
        prompt_id = identity.prompt_id(identity.conversation_ids(CONV)[1], EXEC_ID) if baic else None
        body = bridge.build_request(MODEL, MESSAGES, TOOLS, None, True, None,
                                    params={}, project=PROJECT,
                                    user_prompt_id=prompt_id, conversation_id=CONV)
        hdrs = identity.headers(TOKEN, PROJECT, None,
                                prompt_id_value=prompt_id, trajectory=CONV)
        body_bytes = json.dumps(body, separators=(",", ":")).encode()
        for f in FUNNELS:
            setattr(bridge, f, (lambda fn: lambda *a, **kw: _record(fn, a, kw))(f))
        mode = bridge._effective_http_mode()
        funnel = {"go": "_go_stream", "h2": "_h2_stream", "2": "_h2_stream",
                  "1.1": "_cloud_request"}.get(mode, "_cloud_request")
        try:
            if funnel == "_cloud_request":
                bridge._cloud_request("POST", PATH, body_bytes, hdrs, 180)
            else:
                getattr(bridge, funnel)(PATH, body_bytes, hdrs, 180)
        except _Captured as hit:
            return hit.args[0]
        raise RuntimeError("no transport funnel recorded")
    finally:
        for f, fn in originals.items():
            setattr(bridge, f, fn)
        if old_sidecar is not None:
            bridge._sidecar_path = old_sidecar
        bridge._HTTP_MODE = old_mode
        _restore_env(old_env)


def _observations(rec):
    body = json.loads(rec["body"])
    req = body.get("request") or {}
    gc = req.get("generationConfig") or {}
    hdrs = rec["headers"]
    return {
        "headers": hdrs,
        "body": body,
        "request": req,
        "generationConfig": gc,
        "identifiers": {
            "request_id": body.get("requestId"),
            "request.labels": req.get("labels"),
            "generationConfig": gc,
            "session_id_value": req.get("sessionId"),
            "prompt_id": hdrs.get("X-Aicode-Prompt-Id"),
        },
        "transport": {
            "tls_fingerprint": "python ssl/OpenSSL (stdlib or httpx)",
            "h2_pseudo_header_order": [":method", ":authority", ":scheme", ":path"],
            "h2_regular_header_order": "dict insertion order, accept-encoding last",
            "alpn": "h2, http/1.1 (httpx)" if rec["funnel"] == "_h2_stream"
            else "http/1.1 only, no ALPN offer (stdlib)",
            "content_length": str(len(rec["body"])) if rec["body"] else "0",
            "connection_header": hdrs.get("Connection"),
            "header_casing": "canonical Title-Case in the dict; h2 lowercases",
            "compression_request_body": hdrs.get("Content-Encoding"),
            "transport_retry": "2 attempts; 401 token refresh; 429 backoff",
            "token_refresh_margin": "refreshes at expiry; margin not modelled",
            "streaming_cadence": "SSE as read; keep-alive every %.0fs" % bridge.SSE_KEEPALIVE_INTERVAL,
        },
    }


def _ci_get(hdrs, name):
    for k, v in hdrs.items():
        if k.lower() == name.lower():
            return v
    return None


def _lookup(entry, obs):
    kind, name = entry["kind"], entry["name"]
    if kind == "header":
        return _ci_get(obs["headers"], name)
    if kind == "wrapper":
        return obs["body"].get(name)
    if kind == "inner":
        return obs["request"].get(name)
    if kind == "generation":
        node = obs["generationConfig"]
        for part in name.split("."):
            if not isinstance(node, dict):
                return None
            node = node.get(part)
        return node
    if kind == "identifier":
        return obs["identifiers"].get(name)
    if kind == "transport":
        return obs["transport"].get(name)
    raise RuntimeError("unknown kind " + kind)


def _verdict(entry, value):
    match = entry.get("match", "exact")
    expect = entry.get("expect", "present")
    present = value is not None
    if match == "unverifiable":
        return "UNVERIFIED"
    if expect == "absent":
        return "EXTRA_IN_BRIDGE" if present else "EXACT"
    if expect == "conditional" and not present:
        return "UNVERIFIED"
    if not present:
        return "MISSING_IN_BRIDGE"
    return {"exact": "EXACT", "value": "VALUE_ONLY", "shape": "SHAPE_ONLY"}[match]


def _cell(value):
    if value is None:
        return "(absent)"
    if isinstance(value, str) and len(value) > 90:
        value = value[:87] + "..."
    return str(value).replace("|", "\\|").replace("\n", " ")


def diff(spec=None, rec=None):
    """Return the matrix rows: one per spec entry, verdict computed against the default request."""
    with open(SPEC_PATH) as f:
        spec = spec or json.load(f)
    rec = rec or capture("default", {})
    obs = _observations(rec)
    rows = []
    for e in spec["entries"]:
        value = _lookup(e, obs)
        rows.append({
            "section": e["section"],
            "item": e["name"],
            "app_rule": e["app_rule"],
            "evidence": e["evidence"],
            "knowability": e["knowability"],
            "bridge": value,
            "verdict": _verdict(e, value),
            "note": e.get("note", ""),
        })
    return rows


def _config_report():
    lines = []
    for name, env in _configs():
        rec = capture(name, env)
        body = json.loads(rec["body"])
        inner = body.get("request") or {}
        gc = inner.get("generationConfig") or {}
        lines.append("")
        lines.append("== %s ==" % name)
        lines.append("funnel: %s  path: %s" % (rec["funnel"], rec["path"]))
        lines.append("headers (%d):" % len(rec["headers"]))
        for k in sorted(rec["headers"], key=str.lower):
            lines.append("  %s: %s" % (k, rec["headers"][k]))
        lines.append("body keys (%d): %s" % (len(body), ", ".join(sorted(body))))
        lines.append("request keys (%d): %s" % (len(inner), ", ".join(sorted(inner))))
        lines.append("generationConfig keys (%d): %s" % (len(gc), ", ".join(sorted(gc))))
        tc = gc.get("thinkingConfig") if isinstance(gc.get("thinkingConfig"), dict) else {}
        if tc:
            lines.append("thinkingConfig keys (%d): %s" % (len(tc), ", ".join(sorted(tc))))
    return "\n".join(lines)


SECTIONS = ("HTTP headers", "body wrapper", "inner request",
            "generationConfig / thinking", "identifiers", "transport", "behaviour")


def _render(rows, config_text=""):
    counts = {v: 0 for v in VERDICTS}
    for r in rows:
        counts[r["verdict"]] += 1
    unverified = [r["item"] for r in rows if r["verdict"] == "UNVERIFIED"]
    out = []
    out.append("# Wire parity matrix — app request vs bridge request")
    out.append("")
    out.append("Generated by `python tools/wire_diff.py --write`. Do not hand-edit rows.")
    out.append("")
    out.append("- Total rows: **%d**" % len(rows))
    out.append("- Verdicts: " + ", ".join("%s=%d" % (v, counts[v]) for v in VERDICTS))
    out.append("- What one capture of the real app build settles:")
    for item in unverified:
        out.append("  - `%s`" % item)
    out.append("")
    out.append("Verdict vocabulary: EXACT, VALUE_ONLY, SHAPE_ONLY, EXTRA_IN_BRIDGE, "
               "MISSING_IN_BRIDGE, UNVERIFIED.")
    out.append("")
    if config_text:
        out.append("## Captured configurations")
        out.append("")
        out.append("```")
        out.append(config_text.strip())
        out.append("```")
        out.append("")
    for sec in SECTIONS:
        group = [r for r in rows if r["section"] == sec]
        if not group:
            continue
        out.append("## " + sec)
        out.append("")
        out.append("| item | app rule + evidence | bridge value | verdict | note |")
        out.append("|---|---|---|---|---|")
        for r in group:
            out.append("| `%s` | %s — *%s* | %s | %s | %s |" % (
                r["item"], _cell(r["app_rule"]), _cell(r["evidence"]),
                _cell(r["bridge"]), r["verdict"], _cell(r["note"])))
        out.append("")
    return "\n".join(out), counts


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    config_text = _config_report()
    print(config_text)
    print("")
    rows = diff()
    text, counts = _render(rows, config_text)
    print("verdict counts (%d rows):" % len(rows))
    for v in VERDICTS:
        print("  %-17s %d" % (v, counts[v]))
    print("")
    print("| section | item | app rule + evidence | bridge | verdict | note |")
    print("|---|---|---|---|---|---|")
    for r in rows:
        print("| %s | %s | %s — %s | %s | %s | %s |" % (
            r["section"], r["item"], _cell(r["app_rule"]), _cell(r["evidence"]),
            _cell(r["bridge"]), r["verdict"], _cell(r["note"])))
    if "--write" in argv:
        with open(DOC_PATH, "w") as f:
            f.write(text + "\n")
        print("\nwrote " + DOC_PATH)
    return 0


if __name__ == "__main__":
    sys.exit(main())
