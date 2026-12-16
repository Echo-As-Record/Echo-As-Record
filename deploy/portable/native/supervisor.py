"""Manage a private EAR instance on Linux. Default: run in the foreground."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import stat
import subprocess
import sys
from pathlib import Path

APP = "ear-portable"
BUNDLE = Path(__file__).resolve().parent


def private_root(base: Path, leaf: str, *, create: bool) -> Path:
    root = base / APP / leaf
    if not root.is_absolute() or ".." in root.parts:
        raise ValueError("absolute XDG paths without '..' required")
    for path in (*reversed(root.parents), root):
        try:
            s = path.lstat()
        except FileNotFoundError:
            if not create:
                raise
            path.mkdir(mode=0o700, exist_ok=True)
            s = path.lstat()
        # A root-owned sticky tmp is safe as an ancestor of a private user directory.
        if (
            not stat.S_ISDIR(s.st_mode)
            or s.st_uid not in (0, os.getuid())
            or (s.st_mode & 0o022 and not (s.st_uid == 0 and s.st_mode & stat.S_ISVTX))
        ):
            raise ValueError("untrusted XDG directory")
        if path in (root, root.parent) and (
            s.st_uid != os.getuid() or stat.S_IMODE(s.st_mode) != 0o700
        ):
            raise ValueError("portable directories must be private (0700)")
    return root


def layout(env, *, create):
    home = Path(env["HOME"])
    return tuple(
        private_root(Path(env.get(key) or home / default), leaf, create=create)
        for key, default, leaf in (
            ("XDG_DATA_HOME", ".local/share", "data"),
            ("XDG_CONFIG_HOME", ".config", "config"),
            ("XDG_STATE_HOME", ".local/state", "handoff"),
        )
    )


def diagnostic(exc):
    # Never pass bootstrap output, configuration or application exception text to logs.
    trace = exc.__traceback__
    while trace and trace.tb_next:
        trace = trace.tb_next
    line = trace.tb_lineno if trace else 0
    stage = Path(trace.tb_frame.f_code.co_filename).name if trace else "unknown"
    return f"{type(exc).__name__} at {stage}:{line}"


def announce(settings, handoff):
    print(
        f"Web/API: {settings.url}/  |  owner handoff: {handoff / 'owner.json'}",
        flush=True,
    )


def run(paths, settings, control, contexts, read_site):
    from cluster import open_cluster
    from ear_api.portable_bootstrap import installation_port
    from portable.control import activate
    from web_listener import WebLoop, bind_web

    data, config, handoff = paths
    from ear_api.official_apps import activate as activate_apps

    restricted = None
    apps = None
    if (BUNDLE / "restricted.py").is_file():
        from ear_instance import installed

        restricted = installed().base
        if os.path.lexists(restricted / "official"):
            apps = restricted / "official"
    elif os.path.lexists(data.with_name("official")):
        apps = private_root(data.parent.parent, "official", create=False)
    if (BUNDLE / "native-processor.json").is_file():
        from ear_native_pack import activate as activate_processor

        activate_processor(BUNDLE, restricted or data.parent)
    activate_apps(apps, BUNDLE, restricted=restricted is not None)
    control.check_starting()
    intake = data if restricted is None else restricted / "device/state/data"
    with bind_web(settings) as web:
        cfg = config / "api.json"
        control.log.write("checking bootstrap and instance binding")
        subprocess.run(
            [
                sys.executable,
                "-IBm",
                "ear_api.portable_bootstrap",
                "--data",
                str(intake),
                "--config",
                str(cfg),
                "--handoff",
                str(handoff / "owner.json"),
                "--port",
                str(installation_port(cfg, settings.port)),
            ],
            check=True,
            stdin=subprocess.DEVNULL,
        )
        control.check_starting()
        control.log.write("activating isolation, database and account runtimes")
        with activate(
            BUNDLE,
            data,
            cfg,
            open_cluster,
            compose=False,
            restricted=restricted,
            external_origin=settings.origin,
            listener_origin=settings.url,
            device_bind=settings.device_bind,
            check_starting=control.check_starting,
        ) as (app, watch, make_app):
            control.check_starting()
            loop = WebLoop(control, read_site, make_app)
            with watch(loop) as inspect_runtime:
                control.runtime = loop, inspect_runtime
                control.check_starting()
                if control.notify is None:
                    announce(settings, handoff)
                loop.run(settings, contexts, web, app)


def report(snapshot, as_json):
    if as_json:
        print(json.dumps(snapshot))
    else:
        print(snapshot["status"])
        if "port" in snapshot:
            url = snapshot.get("url", f"http://127.0.0.1:{snapshot['port']}")
            print(f"{url}/  uptime: {snapshot['uptime_seconds']}s")
        if "accounts" in snapshot:
            for key in ("web", "postgresql", "provisioner"):
                print(f"{key}: {'ok' if snapshot[key] else 'unavailable'}")
            print("active accounts:", *(f"{k}={v}" for k, v in snapshot["accounts"].items()))
    return {"running": 0, "listening": 0, "stopped": 3}.get(snapshot["status"], 1)


def manage(args, settings, contexts, read_site):
    import events
    import lifecycle as lc

    env = settings.env
    action = args.action
    state = Path(env["XDG_STATE_HOME"])
    if action == "logs":
        try:
            logs = private_root(state, "logs", create=False)
        except FileNotFoundError:
            print("no logs yet", file=sys.stderr)
            return 0
        events.show(logs, args.tail, args.follow)
        return 0
    paths = None
    if action in ("status", "stop", "reload"):
        try:
            data = private_root(Path(env["XDG_DATA_HOME"]), "data", create=False)
        except FileNotFoundError:
            if action == "reload":
                raise lc.LifecycleError("no running instance") from None
            if action == "status":
                return report({"status": "stopped"}, args.json)
            print("stopped")
            return 0
    else:
        paths = layout(env, create=action != "restart")
        data = paths[0]
    if (BUNDLE / "restricted.py").is_file():
        # Only the container parent owns lifetime. Do not expose an abstract
        # owner socket to a networked device runtime sharing the application UID.
        assert paths is not None and action == "run"
        logs = private_root(state, "logs", create=True)
        log = events.EventLog(logs, settings.max_size_mb, settings.keep_files, settings.level)
        control = lc.Control(settings.port, log, None)
        with control.signals():
            run(paths, settings, control, contexts, read_site)
        return 0
    address = lc.control_address(data)
    if action == "status":
        return report(lc.status(address), args.json)

    # Serialize competing mutations across the stop/start gap, not for the server lifetime.
    with lc.channel() as operation:
        try:
            operation.bind(address + "-operation")
        except OSError as exc:
            raise lc.LifecycleError("another lifecycle command is in progress") from exc
        if action in ("module", "processor"):
            from ear_api.official_apps import InstallationError
            from ear_api.official_apps import manage as manage_apps

            with lc.channel() as stopped:
                if args.operation not in {"list", "info"}:
                    try:
                        stopped.bind(address)
                    except OSError as exc:
                        raise lc.LifecycleError(
                            "stop this instance before changing applications"
                        ) from exc
                if action == "processor":
                    if not (BUNDLE / "native-processor.json").is_file():
                        raise lc.LifecycleError("not a split processor release")
                    from ear_native_pack import Slot

                    try:
                        print(Slot(BUNDLE, data.parent).manage([args.operation, args.target]))
                    except (ValueError, OSError, subprocess.SubprocessError) as exc:
                        raise lc.LifecycleError("offline processor command rejected") from exc
                    return 0
                root = private_root(data.parent.parent, "official", create=True)
                try:
                    print(manage_apps(root, BUNDLE, args.operation, args.target))
                except InstallationError as exc:
                    raise lc.LifecycleError(str(exc)) from exc
            return 0
        if action == "reload":
            if lc.request(address, b"reload") != b"requested":
                raise lc.LifecycleError("Web reload not requested; check status")
            print("Web reload requested; check status and logs")
            return 0
        if action == "stop":
            lc.stop(address)
            print("stopped")
            return 0
        assert paths is not None
        _, config, handoff = paths
        logs = private_root(state, "logs", create=True)
        log = events.EventLog(logs, settings.max_size_mb, settings.keep_files, settings.level)
        if action == "restart":
            # Verify the immutable identity, all three original roots and login directory before
            # stopping a healthy instance. Never use restart to create a new installation.
            from ear_api.portable_bootstrap import initialize, installation_port
            from web_listener import bind_web

            if not (data / ".ear-portable-instance-v1").is_file():
                raise lc.LifecycleError("no existing instance; use start")
            cfg = config / "api.json"
            initialize(data, cfg, handoff / "owner.json", installation_port(cfg, settings.port))
            if lc.status(address).get("port") != settings.port:
                with bind_web(settings):
                    pass
            log.write("restart requested")
            if not lc.stop(address):
                raise lc.LifecycleError("no running instance; use start")

        def launch(notify):
            control = lc.Control(settings.port, log, notify)
            try:
                with control.signals(), control.listen(address, operation):
                    log.write(f"starting Web on port {settings.port}")
                    run(paths, settings, control, contexts, read_site)
            except (Exception, SystemExit) as exc:
                with contextlib.suppress(OSError, ValueError):
                    log.write(f"service failed ({diagnostic(exc)})", "error")
                raise

        if action == "run":
            launch(None)
        else:
            lc.detach(operation, launch)
            announce(settings, handoff)
    return 0


def main():
    sys.path[:0] = [str(BUNDLE / "control"), str(BUNDLE)]
    import lifecycle
    import site_config

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "action",
        choices=(
            "run",
            "start",
            "restart",
            "reload",
            "stop",
            "status",
            "logs",
            "module",
            "processor",
        ),
        default="run",
        nargs="?",
    )
    if sys.argv[1:2] == ["processor"]:
        parser.add_argument(
            "operation", choices=("info", "install", "enable", "disable", "uninstall")
        )
        parser.add_argument("target", help="absolute .earpack for install, otherwise processor ID")
    if sys.argv[1:2] == ["module"]:
        parser.add_argument(
            "operation", choices=("list", "info", "install", "enable", "disable", "uninstall")
        )
        parser.add_argument("target", nargs="?", help="archive to install, otherwise module ID")
    parser.add_argument("--config", type=Path, help="absolute path to private site TOML")
    parser.add_argument("--bind", help="Web IPv4 or IPv6 address (non-loopback requires TLS)")
    parser.add_argument("--port", type=int, help="Web TCP port")
    parser.add_argument("--external-origin", help="canonical HTTPS origin, or empty to disable")
    parser.add_argument("--json", action="store_true", help="machine-readable status")
    parser.add_argument("--tail", type=int, help="last N events (default 50)")
    parser.add_argument("-f", "--follow", action="store_true", help="follow logs")
    args = parser.parse_args()
    if args.action == "processor" and not hasattr(args, "operation"):
        parser.error("use ear processor OPERATION TARGET")
    if args.action == "module" and (
        not hasattr(args, "operation") or (args.operation == "list") != (args.target is None)
    ):
        parser.error("use ear module list, ear module install ARCHIVE, or ear module OPERATION ID")
    if sys.platform != "linux" or os.getuid() == 0:
        parser.error("requires non-root Linux user")
    default_port = 18186
    if (BUNDLE / "restricted.py").is_file():
        from ear_instance import installed

        profile = installed()
        default_port += profile.slot
        if args.action != "run" or (os.getuid(), os.getgid()) != (profile.user, profile.user):
            parser.error("restricted releases require the dedicated foreground launcher")
    if args.action == "reload" and any(
        item is not None for item in (args.bind, args.port, args.external_origin)
    ):
        parser.error("reload reads the running service's configuration, not new CLI overrides")
    if args.action != "logs" and (args.follow or args.tail is not None):
        parser.error("--tail and --follow require logs")
    if args.json and args.action != "status":
        parser.error("--json requires status")
    if args.tail is None:
        args.tail = 50
    if not 0 <= args.tail <= 10000:
        parser.error("--tail must be 0..10000")
    os.umask(0o077)
    try:
        # Preserve only explicit launch overrides, never the full parent environment.
        keys = {
            "HOME",
            "XDG_CONFIG_HOME",
            "XDG_STATE_HOME",
            "XDG_DATA_HOME",
            "EAR_PORT",
            "EAR_BIND",
            "EAR_PORTABLE_EXTERNAL_HTTPS_ORIGIN",
        }
        overrides = {k: v for k, v in os.environ.items() if k in keys}

        def read_site():
            from web_listener import verify_tls

            site = site_config.load(
                overrides,
                args.config,
                args.port,
                args.external_origin,
                default_port=default_port,
                bind=args.bind,
            )
            if args.action not in ("run", "start", "restart"):
                return site, None
            if site.origin:
                from ear_api.multiuser import ManagedServerSettings

                try:
                    ManagedServerSettings(
                        public_origin="http://127.0.0.1",
                        external_https_origin=site.origin,
                    )
                except ValueError:
                    raise site_config.ConfigError("invalid HTTPS origin") from None
            contexts = site.contexts()
            if contexts:
                verify_tls(contexts, site.url)
            return site, contexts

        os.environ.clear()
        settings, contexts = read_site()
        os.environ.update(settings.env)
        return manage(args, settings, contexts, read_site)
    except (site_config.ConfigError, lifecycle.LifecycleError) as exc:
        print(f"portable {args.action} failed: {exc}", file=sys.stderr)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(
            f"portable {args.action} failed ({diagnostic(exc)}); no state was reset",
            file=sys.stderr,
        )
    return 1


if __name__ == "__main__":
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    raise SystemExit(main())
