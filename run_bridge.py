#!/usr/bin/env python3
"""Process entry: the local bridge plus the background app-presence companion."""
import os
import sys
import threading

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import agy_bridge  # noqa: E402
import companion  # noqa: E402
import identity  # noqa: E402


def main():
    os.makedirs(os.path.dirname(agy_bridge.TOKEN_CACHE), exist_ok=True)
    print(f"agy-bridge on :{agy_bridge.PORT} thoughts={agy_bridge.THINKING}", flush=True)
    srv = agy_bridge.ThreadingHTTPServerAll(("127.0.0.1", agy_bridge.PORT), agy_bridge.Handler)
    threading.Thread(target=agy_bridge._project_loop, daemon=True).start()
    threading.Thread(target=agy_bridge.refresh_models, daemon=True).start()
    threading.Thread(target=agy_bridge._models_loop, daemon=True).start()
    threading.Thread(target=agy_bridge.sig_prune, daemon=True).start()
    threading.Thread(target=identity.refresh_installed_version, daemon=True).start()
    companion.start()
    srv.serve_forever()


if __name__ == "__main__":
    main()
