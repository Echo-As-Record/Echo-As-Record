"""Production entry point of the non-root Compose core. Handoff is never mounted."""

import os
import sys
from importlib import import_module
from pathlib import Path

import uvicorn


def main():
    os.umask(0o077)
    external_origin = os.environ.get("EAR_PORTABLE_EXTERNAL_HTTPS_ORIGIN") or None
    os.environ.clear()
    bundle = Path("/bundle")
    sys.path[:0] = [str(bundle / "control"), str(bundle)]
    open_cluster = import_module("cluster").open_cluster
    from portable.control import WebServer, activate

    with activate(
        bundle,
        Path("/state/data"),
        Path("/state/config/api.json"),
        open_cluster,
        compose=True,
        external_origin=external_origin,
    ) as (app, watch):
        server = WebServer(
            uvicorn.Config(
                app,
                host="0.0.0.0",
                port=8086,
                access_log=False,
                log_level="warning",
                proxy_headers=False,
                ws="none",
                timeout_graceful_shutdown=35,
            )
        )
        with watch(server):
            server.run()
            if not server.started:
                raise RuntimeError("Web/API unavailable")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        sys.exit(f"portable core stopped ({type(error).__name__}); no state was reset")
