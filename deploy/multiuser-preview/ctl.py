"""Operator for an isolated, disposable two-account Ear preview (Python stdlib only)."""

import argparse
import fcntl
import json
import os
import re
import secrets
import shlex
import socket
import stat
import subprocess
import sys
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
ACCOUNTS = ("a", "b")


class Refused(Exception):
    pass


def require(ok, message):
    if not ok:
        raise Refused(message)


def private_dir(path):
    info = path.lstat()
    require(
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.getuid()
        and stat.S_IMODE(info.st_mode) == 0o700,
        "state directory must be owned by the operator with mode 0700",
    )


def save(path, obj):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(obj, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def load(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as stream:
        info = os.fstat(stream.fileno())
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_size <= 65536,
            "state/config file must be a private operator-owned 0600 regular file",
        )
        return json.load(stream)


def run(cmd, *, stdin=None, env=None, failure):
    result = subprocess.run(cmd, input=stdin, text=True, capture_output=True, env=env)
    require(result.returncode == 0, failure)
    return result.stdout.strip()


def docker(*argv):
    return run(
        ["docker", *argv], failure=f"docker {argv[0]} failed; check the local preview daemon"
    )


def image_pin(ref):
    info = json.loads(docker("image", "inspect", ref))[0]
    image = info["Id"]
    require(re.fullmatch(r"sha256:[a-f0-9]{64}", image) is not None, "invalid local image ID")
    return image


def compose(
    meta,
    secret_env,
    *args,
    stdin=None,
    api_spec=None,
    api_config=None,
    probe=None,
    interaction_volumes=None,
    interaction_secrets=None,
):
    # No implicit repository/host dotenv. Keep values out of argv and Compose YAML.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PREVIEW_", "COMPOSE_"))}
    env.update(secret_env)
    if probe is not None:
        env["PREVIEW_PROBE_JSON"] = json.dumps(probe)
    env.update(PREVIEW_STORAGE_IMAGE=meta["storage"], PREVIEW_PG_IMAGE=meta["pg"])
    binary = shlex.split(os.environ.get("PREVIEW_COMPOSE", "docker compose"))
    cmd = [
        *binary,
        "--env-file",
        "/dev/null",
        "-p",
        meta["project"],
        "-f",
        str(HERE / "compose.yaml"),
    ]
    if api_spec is not None:
        cmd += ["-f", str(HERE / "compose.api.yaml"), "--profile", "api"]
        env.update(
            PREVIEW_API_IMAGE=api_spec["image"],
            PREVIEW_PORT=str(api_spec["port"]),
            PREVIEW_API_CONFIG_JSON=json.dumps(api_config),
        )
    if interaction_volumes is not None:
        require(
            api_spec is not None and interaction_secrets is not None,
            "interactions require the preview API overlay and worker secrets",
        )
        cmd += ["-f", str(HERE / "compose.interactions.yaml"), "--profile", "interactions"]
        env.update(
            PREVIEW_INTERACTIONS_A=interaction_volumes["a"],
            PREVIEW_INTERACTIONS_B=interaction_volumes["b"],
            PREVIEW_INTERACTION_SECRET_A=str(interaction_secrets["a"]),
            PREVIEW_INTERACTION_SECRET_B=str(interaction_secrets["b"]),
        )
    # Never echo Compose's output on a credentials-bearing failure.
    return run(
        cmd + list(args),
        stdin=stdin,
        env=env,
        failure=f"Compose {args[0]} failed; inspect only this preview project",
    )


def ensure_empty(project):
    label = f"label=com.docker.compose.project={project}"
    for resource in ("container", "network", "volume"):
        args = [resource, "ls", "-q", "--filter", label]
        if resource == "container":
            args.insert(2, "-a")
        require(not docker(*args), "preview project already has Docker resources")
    # Also reject unlabelled volume/network name collisions before Compose can reuse them.
    require(
        not any(
            line.startswith(project + "_")
            for line in (
                docker("volume", "ls", "--format", "{{.Name}}")
                + "\n"
                + docker("network", "ls", "--format", "{{.Name}}")
            ).splitlines()
        ),
        "preview volume/network name already exists",
    )


def init(path, args):
    daemon = docker("info", "--format", "{{.ID}}")
    require(bool(daemon), "unable to identify local Docker daemon")
    project = "ear-preview-" + secrets.token_hex(8)
    meta = {
        "daemon": daemon,
        "project": project,
        "storage": image_pin(args.storage_image),
        "pg": image_pin(args.pg_image),
        "date": args.date.isoformat(),
    }
    ensure_empty(project)
    path.mkdir(mode=0o700)  # Refuse existing directories, including partial state.
    save(path / "meta.json", meta)
    save(
        path / "pg.secret",
        {
            key: secrets.token_hex(32)
            for key in (
                "PREVIEW_PG_ADMIN_PASSWORD",
                "PREVIEW_OWNER_A_PASSWORD",
                "PREVIEW_OWNER_B_PASSWORD",
            )
        },
    )
    print(f"Created preview project {project}; fixture date {meta['date']}; private state: {path}")


def provision_pg(dc, pg):
    sql = """DO $$ BEGIN
  IF (SELECT array_agg(datname::text ORDER BY datname) FROM pg_database)
       <> ARRAY['postgres','template0','template1'] THEN
    RAISE EXCEPTION 'not a fresh preview cluster';
  END IF;
END $$;
REVOKE ALL ON DATABASE postgres, template0, template1 FROM PUBLIC;
"""
    for name in ACCOUNTS:
        db = "ear_preview_" + name
        password = pg[f"PREVIEW_OWNER_{name.upper()}_PASSWORD"]
        require(re.fullmatch(r"[a-f0-9]{64}", password) is not None, "invalid preview owner secret")
        sql += f"""
SET log_statement = 'none';
SET log_min_error_statement = 'panic';
SET password_encryption = 'scram-sha-256';
CREATE ROLE {db}_owner LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION
  NOBYPASSRLS PASSWORD '{password}';
CREATE DATABASE {db} OWNER {db}_owner ALLOW_CONNECTIONS false;
REVOKE ALL ON DATABASE {db} FROM PUBLIC;
ALTER DATABASE {db} ALLOW_CONNECTIONS true;
\\connect {db}
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
\\connect postgres
"""
    # Local peer auth: no DB admin password on argv, stdin, or in the Storage/API containers.
    dc(
        "exec",
        "-T",
        "--user",
        "postgres",
        "postgres",
        "psql",
        "-Xq",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "postgres",
        "-d",
        "postgres",
        stdin=sql,
    )


def start(path, meta, pg, dc):
    marker = path / "initialized.json"
    if not marker.exists():
        require(
            not (path / "init-in-progress.json").exists(),
            "incomplete initialization; preserve state, see README",
        )
        ensure_empty(meta["project"])
        save(path / "init-in-progress.json", {"project": meta["project"]})
        dc("up", "-d", "--wait", "--wait-timeout", "90", "postgres")
        provision_pg(dc, pg)
        for name in ACCOUNTS:
            service = "storage-" + name
            out = dc("run", "--rm", "-T", "--no-deps", "--interactive=false", "bootstrap-" + name)
            identity = json.loads(out)
            require(
                set(identity) == {"api", "seed", "EAR_ADMIN_TOKEN", "EAR_MANAGEMENT_WORKER_TOKEN"}
                and all(re.fullmatch(r"[A-Za-z0-9_-]{43}", value) for value in identity.values()),
                "storage bootstrap returned an invalid private receipt",
            )
            directory = path / name / "deploy"
            directory.parent.mkdir(mode=0o700)
            directory.mkdir(mode=0o700)
            save(
                directory / "api-binding.json",
                {"storage_url": f"http://{service}:8000", "storage_token": identity["api"]},
            )
            save(directory / "seed.json", {"token": identity["seed"]})
            save(
                directory / "bootstrap.secret",
                {key: value for key, value in identity.items() if key.startswith("EAR_")},
            )
        save(marker, {"project": meta["project"]})
        (path / "init-in-progress.json").unlink()
    # A deleted/replaced DB volume is not a recovery procedure; fail health without reissuing.
    require(load(marker) == {"project": meta["project"]}, "bootstrap state mismatch")
    dc("up", "-d", "--wait", "--wait-timeout", "90", "postgres")
    for name in ACCOUNTS:
        print(dc("run", "--rm", "-T", "--no-deps", "storage-" + name, "verify-db"))
    dc("up", "-d", "--wait", "--wait-timeout", "90", "storage-a", "storage-b")
    fixtures(path, meta, dc, "seed")


def fixtures(path, meta, dc, command):
    inputs = {"date": meta["date"]}
    for name in ACCOUNTS:
        directory = path / name / "deploy"
        inputs[name] = {
            "api": load(directory / "api-binding.json")["storage_token"],
            "seed": load(directory / "seed.json")["token"],
        }
    print(
        dc("run", "--rm", "-T", "--no-deps", "--interactive=false", "probe", command, probe=inputs)
    )


def api_settings(path, port):
    accounts = []
    for name in ACCOUNTS:
        binding = load(path / name / "deploy" / "api-binding.json")
        accounts.append(
            {
                "storage_url": binding["storage_url"],
                "public_origin": f"http://127.0.0.1:{port}",
                "bindings": [
                    {
                        "subject": f"synthetic-{name}",
                        "role": "user",
                        "token": secrets.token_urlsafe(32),
                        "storage_token": binding["storage_token"],
                    }
                ],
            }
        )
    save(path / "api-config.json", {"accounts": accounts})
    print("Created private API config with synthetic login tokens; keep it private")


def locked(path, args, endpoint):
    meta = load(path / "meta.json")
    require(
        re.fullmatch(r"ear-preview-[a-f0-9]{16}", meta["project"]) is not None,
        "invalid preview project",
    )
    require(
        docker("info", "--format", "{{.ID}}") == meta["daemon"],
        "Docker daemon changed; refusing to continue",
    )
    if args.action.startswith("interactions-"):
        from interactions import operate

        operate(sys.modules[__name__], path, meta, args, endpoint)
        return
    if args.action in {"start", "api", "make-api-config", "down"}:
        require(
            not (path / "interactions-upgrade.json").exists(),
            "interaction upgrade recorded; use interactions-rollback first",
        )
    pg = load(path / "pg.secret")

    def dc(*argv, **kwargs):
        return compose(meta, pg, *argv, **kwargs)

    if args.action == "start":
        start(path, meta, pg, dc)
    elif args.action == "verify":
        for name in ACCOUNTS:
            print(dc("run", "--rm", "-T", "--no-deps", "storage-" + name, "verify-db"))
        fixtures(path, meta, dc, "verify-http")
    elif args.action == "make-api-config":
        api_settings(path, args.port)
    elif args.action == "api":
        fixtures(path, meta, dc, "verify-http")
        version = docker("version", "--format", "{{.Server.Version}}")
        require(
            int(version.split(".", 1)[0]) >= 28, "Engine 28+ required for loopback-only publication"
        )
        config = load(path / "api-config.json")
        spec = {"image": image_pin(args.api_image), "port": args.port}
        spec_file = path / "api-spec.json"
        if spec_file.exists():
            require(
                load(spec_file) == spec,
                "API image or port changed; take API down before a new deployment",
            )
        else:
            # Wrapper is intended for Docker on the same host, so test the actual bind locally.
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", args.port))
            save(spec_file, spec)
        opts = {"api_spec": spec, "api_config": config}
        try:
            dc("up", "-d", "--wait", "--wait-timeout", "90", "api", **opts)
            for service in ("postgres", "storage-a", "storage-b", "api"):
                container = dc("ps", "-q", service, **opts)
                require(
                    re.fullmatch(r"[0-9a-f]{12,64}", container) is not None,
                    "expected one container per preview runtime service",
                )
                expected = f"8086/tcp -> 127.0.0.1:{args.port}" if service == "api" else ""
                require(docker("port", container) == expected, "unexpected host port publication")
        except Exception:
            dc("stop", "api", **opts)
            raise
        print(f"Preview API published on 127.0.0.1:{args.port}; run parent acceptance checks")
    elif args.action == "down":
        spec_file = path / "api-spec.json"
        opts = {"api_spec": load(spec_file), "api_config": {}} if spec_file.exists() else {}
        dc("down", *(["--volumes"] if args.destroy_disposable_volume else []), **opts)
        if spec_file.exists():
            spec_file.unlink()
        print("Stopped only the named preview project; private state retained")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "state", type=Path, help="absolute operator-only state path, outside the checkout"
    )
    actions = parser.add_subparsers(dest="action", required=True)
    create = actions.add_parser("init")
    create.add_argument("--storage-image", required=True)
    create.add_argument("--pg-image", required=True)
    create.add_argument("--date", type=date.fromisoformat, default=date.today())
    actions.add_parser("start")
    actions.add_parser("verify")
    config = actions.add_parser("make-api-config")
    api = actions.add_parser("api")
    api.add_argument("--api-image", required=True)
    for action in (config, api):
        action.add_argument("--port", type=int, default=18286)
    down = actions.add_parser("down")
    down.add_argument("--destroy-disposable-volume", action="store_true")
    upgrade = actions.add_parser(
        "interactions-upgrade", help="upgrade the existing preview API and check synthetic jobs"
    )
    upgrade.add_argument("--api-image", required=True, help="approved new local API image")
    actions.add_parser(
        "interactions-verify", help="submit synthetic isolated jobs to both accounts"
    )
    actions.add_parser("interactions-rollback", help="restore the original pinned preview API")
    args = parser.parse_args()
    path = args.state.expanduser()
    require(
        path.is_absolute() and path.resolve() == path and not path.is_relative_to(REPO),
        "choose a canonical absolute state path outside the checkout",
    )
    endpoint = os.environ.get("DOCKER_HOST")
    if not endpoint or os.environ.get("DOCKER_CONTEXT"):
        endpoint = docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    require(
        endpoint.startswith("unix://"), "run on the target host with its local Docker Unix socket"
    )
    if hasattr(args, "port"):
        require(1024 <= args.port <= 65535, "choose a non-privileged loopback port")
    os.umask(0o077)
    if args.action == "init":
        init(path, args)
    else:
        private_dir(path)
        lock = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked(path, args, endpoint)
        finally:
            os.close(lock)


if __name__ == "__main__":
    try:
        main()
    except Refused as exc:
        sys.exit(f"preview refused: {exc}")
    except Exception as exc:
        sys.exit(
            f"preview failed ({type(exc).__name__}); preserve the private state and "
            "inspect only the preview project"
        )
