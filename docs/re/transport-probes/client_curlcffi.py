#!/usr/bin/env python3
"""curl_cffi client: emits its impersonated BoringSSL ClientHello."""
import sys

from curl_cffi import requests

port = int(sys.argv[1])
impersonate = sys.argv[2] if len(sys.argv) > 2 else "safari15_5"
try:
    requests.get(f"https://localhost:{port}/", impersonate=impersonate,
                 verify=False, timeout=4)
except Exception:
    pass
