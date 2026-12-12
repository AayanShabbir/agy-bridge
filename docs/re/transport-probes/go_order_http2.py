#!/usr/bin/env python3
"""Emit Go's HTTP/2 header order from httpx/httpcore.

Verified against: httpx 0.28.1, httpcore 1.0.9, h2 4.3.0, CPython 3.9.6.

FRAGILE: depends on httpcore private internals
  httpcore/_sync/http2.py :: HTTP2Connection._send_request_headers
which hardcodes [":method", ":authority", ":scheme", ":path"]. `install()`
reads that function's source first and raises if the literal block is gone,
so an httpcore upgrade fails loudly instead of silently reverting order.

Pseudo order emitted: :authority, :method, :path, :scheme  (Go net/http)
Regular order: caller order with accept-encoding forced last (Go appends it),
value defaulting to "gzip" (Go's http2 transport sends gzip only).

Usage: go_order_http2.py <port>            # same request as client_h2_httpx.py
       go_order_http2.py --selftest       # offline order assertion
"""
import inspect
import sys

import httpcore
import httpx
from httpcore._sync.http2 import HTTP2Connection

PSEUDO = (b":authority", b":method", b":path", b":scheme")
_HOST_LIKE = (b"host", b"transfer-encoding")
_ORIGINAL = HTTP2Connection._send_request_headers


def go_header_block(request, accept_encoding=b"gzip"):
    """Return the header list in Go's order; pure, testable."""
    authority = [v for k, v in request.headers if k.lower() == b"host"][0]
    regular = [(k.lower(), v) for k, v in request.headers if k.lower() not in _HOST_LIKE]
    regular = [h for h in regular if h[0] != b"accept-encoding"]
    if accept_encoding is not None:
        regular.append((b"accept-encoding", accept_encoding))
    return [
        (b":authority", authority),
        (b":method", request.method),
        (b":path", request.url.target),
        (b":scheme", request.url.scheme),
    ] + regular


def install(accept_encoding=b"gzip"):
    try:
        src = inspect.getsource(_ORIGINAL)
    except OSError:
        raise RuntimeError("cannot read httpcore source; patch guard inactive")
    if 'b":method", request.method' not in src or 'b":authority", authority' not in src:
        raise RuntimeError(
            "httpcore %s _send_request_headers changed; re-derive the patch"
            % httpcore.__version__
        )

    def _patched(self, request, stream_id):
        end_stream = not httpcore._sync.http2.has_body_headers(request)
        self._h2_state.send_headers(
            stream_id, go_header_block(request, accept_encoding), end_stream=end_stream
        )
        self._h2_state.increment_flow_control_window(2**24, stream_id=stream_id)
        self._write_outgoing_data(request)

    HTTP2Connection._send_request_headers = _patched
    return lambda: setattr(HTTP2Connection, "_send_request_headers", _ORIGINAL)


def _selftest():
    req = httpcore.Request(
        "POST",
        httpcore.URL("https://127.0.0.1:1/v1internal:streamGenerateContent?alt=sse"),
        headers=[
            (b"host", b"127.0.0.1:1"),
            (b"accept-encoding", b"gzip, deflate"),
            (b"content-type", b"application/json"),
            (b"accept", b"application/json, text/event-stream"),
            (b"user-agent", b"probe"),
            (b"content-length", b"14"),
        ],
        content=b'{"probe":true}',
    )
    names = [n.decode() for n, _ in go_header_block(req)]
    assert names == [
        ":authority", ":method", ":path", ":scheme",
        "content-type", "accept", "user-agent", "content-length", "accept-encoding",
    ], names
    assert go_header_block(req)[-1][1] == b"gzip"
    print("selftest ok")


def main():
    if sys.argv[1:2] == ["--selftest"]:
        return _selftest()
    port = int(sys.argv[1])
    install()
    with httpx.Client(http2=True, verify=False, timeout=5) as c:
        c.post(
            f"https://127.0.0.1:{port}/v1internal:streamGenerateContent?alt=sse",
            content=b'{"probe":true}',
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "User-Agent": "antigravity/hub/2.40.0 (aidev_client; os_type=darwin; arch=arm64)",
                "X-Goog-Api-Client": "gl-go/1.27.1",
            },
        )


if __name__ == "__main__":
    main()
