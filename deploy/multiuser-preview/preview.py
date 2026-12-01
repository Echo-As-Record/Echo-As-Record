"""Container helpers for the synthetic preview; no implicit production settings."""

import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

import psycopg
from ear_storage.auth import AuthOperator, authenticate, token_digest
from ear_storage.deployment import read_identity_tokens
from ear_storage.schema import writer
from ear_storage_client import Context, Create, Query
from ear_storage_client.errors import PermissionDenied
from ear_storage_client.remote import RemoteStorageClient
from ear_storage_client.remote_errors import AuthenticationError
from psycopg.conninfo import make_conninfo

TYPES = frozenset({"activity", "artifact"})


class Refused(Exception):
    pass


def require(ok: bool, message: str) -> None:
    if not ok:
        raise Refused(message)


def db_name(account: str) -> str:
    return f"ear_preview_{account}"


def storage_url(account: str) -> str:
    return f"http://storage-{account}:8000"


def dsn(account: str) -> str:
    password = Path("/run/secrets/owner_password").read_text().strip()
    require(re.fullmatch(r"[a-f0-9]{64}", password) is not None, "owner secret invalid")
    return make_conninfo(
        host="postgres",
        dbname=db_name(account),
        user=f"{db_name(account)}_owner",
        password=password,
        connect_timeout=4,
    )


def bootstrap(conninfo: str) -> None:
    env = {**os.environ, "EAR_STORAGE_DSN": conninfo}
    # Default bootstrap registers the two fixture types without strict worker dependencies.
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "deploy" / ".env"
        path.parent.mkdir(mode=0o700)
        for args in (["migrate"], ["bootstrap"], ["init-identities", "--output", str(path)]):
            result = subprocess.run(["ear-storage", *args], env=env, capture_output=True)
            require(result.returncode == 0, f"ear-storage {args[0]} failed")
        admin = read_identity_tokens(path.read_text())
    operator = AuthOperator(conninfo)
    api = operator.issue_principal("api", read_types=TYPES)
    seed = operator.issue_principal("extraction", read_types=TYPES)
    creds = {"api": api.token, "seed": seed.token, **admin}
    with psycopg.connect(conninfo) as conn, writer(conn):
        for key, module in (("api", "api"), ("seed", "extraction")):
            principal = authenticate(conn, token_digest(creds[key]))
            require(
                not principal.admin
                and principal.module == module
                and principal.read_types == TYPES
                and not principal.subscribe_types,
                "scoped principal policy mismatch",
            )
    # Private IPC only: ctl.py captures this in memory and writes mode-0600 files.
    if sys.stdout.isatty():
        raise Refused("bootstrap requires private IPC")
    print(json.dumps(creds))


def verify_db(account: str, conninfo: str) -> None:
    other = "b" if account == "a" else "a"
    own, peer = db_name(account), db_name(other)
    with psycopg.connect(conninfo) as conn:
        row = conn.execute(
            """SELECT current_database(), current_user, pg_get_userbyid(datdba),
                      NOT EXISTS (SELECT 1 FROM aclexplode(datacl)
                                    WHERE grantee = 0 AND privilege_type = 'CONNECT')
                 FROM pg_database WHERE datname = current_database()"""
        ).fetchone()
        require(row == (own, own + "_owner", own + "_owner", True), "owner/PUBLIC ACL mismatch")
        row = conn.execute(
            """SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, rolreplication,
                      rolbypassrls, EXISTS (SELECT 1 FROM pg_auth_members
                                           WHERE member = pg_roles.oid)
                 FROM pg_roles WHERE rolname = current_user"""
        ).fetchone()
        require(
            row == (True, False, False, False, False, False, False),
            "owner role has extra privileges",
        )
        for name in (peer, "postgres", "template1"):
            require(
                conn.execute(
                    "SELECT has_database_privilege(current_user, %s, 'CONNECT')", (name,)
                ).fetchone()
                == (False,),
                "owner CONNECT privilege crosses boundary",
            )
            try:
                with psycopg.connect(conninfo, dbname=name):
                    raise Refused("unexpected cross-database login")
            except psycopg.OperationalError as exc:
                # libpq startup errors may not carry a SQLSTATE. Do not accept network errors.
                require(
                    exc.sqlstate == "42501" or "permission denied for database" in str(exc),
                    "expected PostgreSQL CONNECT denial, not a transport/authentication failure",
                )
    print(f"{account}: own DB login/owner OK; PUBLIC/peer/maintenance access denied")


def fixture_ids(account: str) -> tuple[str, str]:
    suffix = "a" if account == "a" else "b"
    return (
        f"019a0000-0000-7000-8000-0000000000{suffix}1",
        f"019a0000-0000-7000-8000-0000000000{suffix}2",
    )


def probe(mode: str) -> None:
    inputs = json.loads(Path("/run/secrets/probe.json").read_text())
    day = datetime.fromisoformat(inputs["date"]).date()
    for account, other in (("a", "b"), ("b", "a")):
        title, note = f"Synthetic {account.upper()} activity", f"Synthetic {account.upper()} note"
        aid, nid = fixture_ids(account)
        start = datetime.combine(day, time(18 if account == "a" else 19), UTC)
        end = start + timedelta(minutes=20)
        activity, artifact = (
            {"title_md": title},
            {"activity_id": aid, "body_md": f"# {note}\n\nFabricated preview data only."},
        )
        ops = [
            Create("activity", aid, activity, event_start=start, event_end=end),
            Create("artifact", nid, artifact, event_start=start, event_end=end),
        ]
        url = storage_url(account)
        if mode == "seed":
            with RemoteStorageClient(inputs[account]["seed"], url, module="extraction") as client:
                # One atomic write per DB; replay verifies the same fixed IDs and payloads below.
                existing = [client.get(oid) for oid in (aid, nid)]
                if all(record is None for record in existing):
                    client.write(ops, Context.system()).check()
                else:
                    require(all(record is not None for record in existing), "partial prior seed")
        with RemoteStorageClient(inputs[account]["api"], url, module="api") as client:
            for dtype, oid, payload in (("activity", aid, activity), ("artifact", nid, artifact)):
                rows = client.query(Query(dtype)).items
                exact = client.get(oid)
                require(
                    [row.id for row in rows] == [oid]
                    and exact is not None
                    and exact.version == 1
                    and exact.payload == payload
                    and exact.event_start == start
                    and exact.event_end == end,
                    "fixture mismatch or cross-account data",
                )
            require(
                all(client.get(oid) is None for oid in fixture_ids(other)), "foreign ID visible"
            )
            try:
                client.query(Query("audio_ref"))
            except PermissionDenied:
                pass
            else:
                raise Refused("unscoped API read allowed")
            # No mutation even if misconfigured: valid but already-existing ID.
            try:
                client.write([ops[0]], Context.system()).check()
            except PermissionDenied:
                pass
            else:
                raise Refused("API principal was not denied fixture writes")
        for key in ("api", "seed"):
            if key not in inputs[other]:
                continue
            try:
                with RemoteStorageClient(
                    inputs[other][key], url, module=("api" if key == "api" else "extraction")
                ):
                    raise Refused("foreign token accepted")
            except AuthenticationError:
                pass
        print(f"{account}: own fixture and credential scope OK; peer IDs/tokens rejected")


def main() -> None:
    mode = sys.argv[1]
    if mode in {"seed", "verify-http"}:
        probe(mode)
        return
    account = os.environ["PREVIEW_ACCOUNT"]
    require(account in {"a", "b"}, "invalid account")
    conninfo = dsn(account)
    if mode == "serve":
        # The stock image entrypoint hardcodes a single DSN; invoke the same CLI directly.
        require("EAR_NATS_SERVERS" not in os.environ, "broker not allowed in this preview")
        os.environ["EAR_STORAGE_DSN"] = conninfo
        os.execvp("ear-storage", ["ear-storage", "serve", "--host", "0.0.0.0", "--port", "8000"])
    if mode == "bootstrap":
        bootstrap(conninfo)
    elif mode == "verify-db":
        verify_db(account, conninfo)
    else:
        raise Refused("invalid command")


if __name__ == "__main__":
    try:
        main()
    except Refused as exc:
        sys.exit(f"preview check failed: {exc}")
    except Exception as exc:
        sys.exit(f"preview command failed ({type(exc).__name__}); inspect preview only")
