"""Production entry point of the non-root Compose core. Handoff is never mounted."""

import os
import sys
from importlib import import_module
from pathlib import Path

import uvicorn


def _device_origin(origin: str | None) -> None:
    from ear_api.multiuser import ManagedServerSettings

    if not origin:
        raise ValueError("device exchange requires an HTTPS origin")
    ManagedServerSettings(public_origin="http://127.0.0.1", external_https_origin=origin)


def bootstrap_devices(state: Path, port: int, origin: str | None) -> None:
    """Run the standard, verify-only-on-restart installer before creating mount sources."""
    from ear_api.interaction_paths import require_private_settings_root
    from ear_api.portable_bootstrap import initialize

    _device_origin(origin)
    data, config, handoff = (state / name for name in ("data", "config", "handoff"))
    for root in (data, config, handoff):
        root.mkdir(mode=0o700, exist_ok=True)
    initialize(data, config / "api.json", handoff / "owner.json", port)
    devices = data / "devices"
    for root in (devices, *(devices / k for k in ("control", "rpc", "state", "materials"))):
        root.mkdir(mode=0o700, exist_ok=True)
        require_private_settings_root(root)


def main():
    os.umask(0o077)
    external_origin = os.environ.get("EAR_PORTABLE_EXTERNAL_HTTPS_ORIGIN") or None
    if sys.argv[1:] == ["bootstrap-devices"]:
        bootstrap_devices(Path("/state"), int(os.environ["EAR_PORT"]), external_origin)
        return
    device_flag = os.environ.get("EAR_PORTABLE_DEVICE_COMPOSE")
    if sys.argv[1:] or device_flag not in (None, "1"):
        raise ValueError("unexpected portable entry point configuration")
    if device_flag:
        _device_origin(external_origin)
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
        device_compose=device_flag == "1",
    ) as (app, watch, _):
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
        trace = error.__traceback__
        stage = "startup"
        while trace is not None:
            filename = trace.tb_frame.f_code.co_filename
            if filename.startswith("/bundle/"):
                stage = f"{Path(filename).name}:{trace.tb_lineno}"
            trace = trace.tb_next
        sys.exit(f"portable core stopped ({type(error).__name__} at {stage}); no state was reset")
