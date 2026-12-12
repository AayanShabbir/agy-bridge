#!/usr/bin/env python3
"""httpx HTTP/2 client with the same headers as the Go probe."""
import sys

import httpx

port = int(sys.argv[1])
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
