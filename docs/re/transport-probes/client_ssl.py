#!/usr/bin/env python3
"""Python ssl client, configured like http.client.HTTPSConnection (no ALPN)."""
import socket, ssl, sys

port = int(sys.argv[1])
ctx = ssl._create_unverified_context()
if len(sys.argv) > 2 and sys.argv[2] == "h2":
    ctx.set_alpn_protocols(["h2", "http/1.1"])
s = socket.create_connection(("127.0.0.1", port), timeout=5)
try:
    ctx.wrap_socket(s, server_hostname="localhost")
except Exception:
    pass
