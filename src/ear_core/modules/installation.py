"""离线、显式批准的应用与处理器交付。Core 运行时不从包目录读取资源。"""

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import struct
import tomllib
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid7

from psycopg import Connection
from psycopg.rows import DictRow
from psycopg.types.json import Json

from modules.speech import speech_contract

from ..config import load_config
from ..database import Database, open_database
from ..gateway.ui import read_json, validate_pages
from ..processing import grants
from ..processing.declarations import (
    STATIC_SERVICES,
    DeclaredProcessor,
    parse_processor,
)
from ..processing.registry import (
    ADAPTERS,
    RETIRED,
    SPEECH,
    TRANSCRIPTION,
    task_delivery,
)
from ..processing.tasks import audio_delivery
from ..records.storage import read_format, register_format
from .models import Definition, Object

STAMP = "ear-delivery.json"


@dataclass(frozen=True)
class Delivery:
    definition: Definition
    pages: dict[str, Object]
    icon: bytes | None


def pair(text: str) -> tuple[int, int]:
    if not re.fullmatch(r"(0|[1-9][0-9]{0,9})\.(0|[1-9][0-9]{0,9})", text):
        raise ValueError("invalid service version")
    a, b = map(int, text.split("."))
    if max(a, b) >= 2**32:
        raise ValueError("service version overflow")
    return a, b


def resource(root: Path, name: str) -> Path:
    if not name or Path(name).name != name or "\\" in name or name in (".", ".."):
        raise ValueError("resources must be direct children")
    file = root / name
    info = file.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_size > 128 * 1024
    ):
        raise ValueError("invalid resource")
    return file


def png(file: Path) -> bytes:
    data = file.read_bytes()
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("expected PNG")
    offset = 8
    pixels = False
    while offset + 12 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, offset)
        end = offset + 8 + size
        if end + 4 > len(data) or zlib.crc32(data[offset + 4 : end]) != int.from_bytes(
            data[end : end + 4]
        ):
            raise ValueError("bad PNG chunk")
        if offset == 8:
            if (
                kind != b"IHDR"
                or size != 13
                or not all(1 <= n <= 512 for n in struct.unpack_from(">II", data, 16))
            ):
                raise ValueError("bad icon header")
        elif kind == b"IDAT":
            pixels = True
        elif kind == b"IEND" and size == 0 and end + 4 == len(data) and pixels:
            return data
        elif kind not in (b"PLTE", b"tRNS", b"sRGB", b"gAMA"):
            raise ValueError("unsupported PNG chunk")
        offset = end + 4
    raise ValueError("incomplete PNG")


def inspect_package(root: Path) -> Delivery:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("invalid package root")
    doc = tomllib.loads(resource(root, "package.toml").read_text(encoding="utf-8"))
    package = doc["package"]
    (module,) = doc["modules"]
    ext = module["extensions"]["ear"]
    app = ext["app"]
    if (
        type(doc["manifest_version"]) is not int
        or doc["manifest_version"] != 1
        or module["protocol"] != "1.0"
        or type(ext["version"]) is not int
        or ext["version"] != 1
        or ext["role"] != "app"
        or set(ext) - {"version", "role", "permissions", "app", "egress_scopes"}
        or set(app) - {"ui", "exports", "icon"}
    ):
        raise ValueError("unsupported module extension")
    if not any(
        r["service"] == "ear.context"
        and r["version"] == "1.0"
        and r.get("optional", False) is False
        for r in module.get("requires", [])
    ):
        raise ValueError("App must require ear.context 1.0")
    pages = {key: read_json(resource(root, name)) for key, name in app["ui"].items()}
    validate_pages(pages, app["exports"])
    definition = Definition.model_validate(
        {
            "id": f"{package['namespace']}.{package['id']}.{module['id']}",
            "version": module["version"],
            "name": module["name"],
            "role": "app",
            "exports": app["exports"],
            "requested_permissions": ext.get("permissions", []),
            "egress_scopes": ext.get("egress_scopes", []),
            "ui": {
                key: {
                    "schema_version": page["schema_version"],
                    "requires": page["requires"],
                }
                for key, page in pages.items()
            },
        }
    )
    permissions = set(definition.requested_permissions)
    scopes = {s.id for s in definition.egress_scopes}
    if (
        not definition.name.strip()
        or any(len(x) > 64 for x in definition.id.split("."))
        or definition.id == "ear.core.main"
        or definition.id in ADAPTERS
        or len(permissions) != len(definition.requested_permissions)
        or len(scopes) != len(definition.egress_scopes)
        or len(scopes) > 32
        or bool(scopes) != ("data.egress" in permissions)
    ):
        raise ValueError("invalid permissions or identity")
    for export in definition.exports or []:
        if (
            export.service in STATIC_SERVICES
            or export.version not in module["provides"][export.service]
        ):
            raise ValueError("only explicitly provided versions may be exported")
        pair(export.version)
        if set(export.needs) - set(export.methods):
            raise ValueError("unexported method in needs")
        for need in export.needs.values():
            if (
                not set(need.permissions) <= permissions
                or not set(need.scope_ids) <= scopes
                or len(need.permissions) != len(set(need.permissions))
                or len(need.scope_ids) != len(set(need.scope_ids))
                or bool(need.scope_ids) != ("data.egress" in need.permissions)
            ):
                raise ValueError("undeclared method permission")
    icon = png(resource(root, app["icon"])) if "icon" in app else None
    return Delivery(definition, pages, icon)


def fingerprint(root: Path) -> str:
    # 针对稳定且已审阅的本地源，防止两步交付之间误改了清单、页面或入口。
    digest = hashlib.sha256()
    for item in sorted(root.rglob("*")):
        info = item.lstat()
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("unsupported package entry")
        if item == root / STAMP:
            continue
        digest.update(item.relative_to(root).as_posix().encode() + b"\0")
        digest.update(bytes([bool(info.st_mode & 0o100)]))
        with item.open("rb") as file:
            digest.update(hashlib.file_digest(file, "sha256").digest())
    return digest.hexdigest()


def _inspect_processor(root: Path) -> DeclaredProcessor:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("invalid package root")
    doc = tomllib.loads(resource(root, "package.toml").read_text(encoding="utf-8"))
    declared = parse_processor(doc)
    if declared.id in ADAPTERS or declared.id in RETIRED:
        raise ValueError("reserved processor identity")
    return declared


def stage_processor(source: Path, output: Path) -> None:
    def check(root: Path) -> None:
        if _inspect_processor(root).spec.task_protocol is None:
            raise ValueError("staging requires a processor task protocol")

    _stage(source, output, check)


def stage(source: Path, output: Path) -> None:
    _stage(source, output, inspect_package)


def _stage(source: Path, output: Path, inspect: Callable[[Path], object]) -> None:
    """生成与本次交付绑定的凭据，不将其放进客户端资源或源码仓库。"""
    if (
        output.resolve().is_relative_to(source.resolve())
        or source.is_symlink()
        or (source / STAMP).exists()
    ):
        raise ValueError("invalid staging path")
    expected = fingerprint(source)
    inspect(source)
    output.mkdir(mode=0o700)
    shutil.copytree(source, output, dirs_exist_ok=True, symlinks=True)
    output.chmod(0o700)
    inspect(output)
    if expected != fingerprint(output):
        raise ValueError("package changed during staging")
    with (output / STAMP).open("x", encoding="utf-8") as f:
        os.fchmod(f.fileno(), 0o600)
        json.dump({"proof": secrets.token_hex(32), "fingerprint": expected}, f)


def _requirements(conn: Connection[DictRow]) -> str:
    versions: dict[str, tuple[int, int]] = {}

    def require(service: str, value: str) -> None:
        if service in STATIC_SERVICES:
            raise ValueError("conflicting static service")
        version = pair(value)
        old = versions.get(service, version)
        if old[0] != version[0]:
            raise ValueError("conflicting service majors")
        # 查询取最宽的兼容集合，调用时仍须按各自的提供者和版本选绑定。
        versions[service] = min(old, version)

    for row in conn.execute(
        """SELECT definition FROM module_installations WHERE definition->>'role'='app'
        OR (definition->>'role'='processor' AND definition->'processor'->>'task_protocol' IS NOT NULL)"""
    ):
        definition = Definition.model_validate(row["definition"])
        if definition.role == "app":
            for export in definition.exports or []:
                require(export.service, export.version)
        elif spec := definition.processor:
            require(spec.service, spec.version)
    if not versions:
        return "additional_requires = []\n"
    return "".join(
        f'[[additional_requires]]\nservice = "{key}"\nversion = "{a}.{b}"\n\n'
        for key, (a, b) in sorted(versions.items())
    )


def requirements(db: Database) -> str:
    with db.connect() as conn:
        return _requirements(conn)


def _verify_stage(root: Path) -> tuple[str, str]:
    try:
        stamp: Object = read_json(resource(root, STAMP))
    except FileNotFoundError:
        raise ValueError("missing delivery stamp; stage a fresh copy") from None
    if type(stamp) is not dict or set(stamp) != {"proof", "fingerprint"}:
        raise ValueError("invalid delivery stamp")
    proof = stamp["proof"]
    if not isinstance(proof, str) or not re.fullmatch("[0-9a-f]{64}", proof):
        raise ValueError("invalid proof")
    current = fingerprint(root)
    if stamp["fingerprint"] != current:
        raise ValueError("package changed after staging")
    return proof, current


def _consume(conn: Connection[DictRow], digest: bytes) -> None:
    if not conn.execute(
        "INSERT INTO used_deliveries (digest) VALUES (%s) ON CONFLICT DO NOTHING RETURNING 1",
        (digest,),
    ).fetchone():
        raise ValueError("delivery already used; stage a fresh copy")


def publish(
    db: Database, root: Path, previous: UUID | None = None
) -> tuple[UUID, UUID]:
    delivery = inspect_package(root)
    definition = delivery.definition
    proof, _ = _verify_stage(root)
    digest = hashlib.sha256(proof.encode()).digest()
    with db.connect() as conn:
        conn.execute("LOCK TABLE module_installations IN SHARE ROW EXCLUSIVE MODE")
        old = conn.execute(
            "SELECT * FROM module_installations WHERE id=%s FOR UPDATE",
            (definition.id,),
        ).fetchone()
        # 退役处理器可能仍有安装和授权，不能作为同名应用的升级起点。
        if old and old["definition"]["role"] != "app":
            raise ValueError("cannot replace a non-app installation")
        if (old["app_revision"] if old else None) != previous:
            raise ValueError("expected delivery changed")
        _consume(conn, digest)
        installation = old["installation_id"] if old else uuid7()
        revision = uuid7()
        conn.execute(
            """INSERT INTO module_installations(id,installation_id,app_revision,definition,pages,icon,proof_digest)
            VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(id) DO UPDATE SET app_revision=excluded.app_revision,
            definition=excluded.definition,pages=excluded.pages,icon=excluded.icon,proof_digest=excluded.proof_digest""",
            (
                definition.id,
                installation,
                revision,
                Json(definition.model_dump(exclude={"processor"})),
                Json(delivery.pages),
                delivery.icon,
                digest,
            ),
        )
        _requirements(conn)
        if old:
            prior = Definition.model_validate(old["definition"])
            scopes = [
                s.id for s in definition.egress_scopes if s in prior.egress_scopes
            ]
            conn.execute(
                """UPDATE module_access SET scopes=ARRAY(SELECT x FROM unnest(scopes) x WHERE x=ANY(%s::text[])),
                permissions=ARRAY(SELECT x FROM unnest(permissions) x WHERE x=ANY(%s::text[])
                AND (x<>'data.egress' OR scopes && %s::text[])) WHERE installation_id=%s""",
                (scopes, definition.requested_permissions, scopes, installation),
            )
        return installation, revision


def _idle(conn: Connection[DictRow], name: str) -> None:
    # 持有安装排他锁，阻止新收件、领取和手工任务越过切换点。
    if conn.execute(
        """SELECT 1 FROM processing_tasks WHERE processor=%s
        AND status IN ('queued','running') LIMIT 1""",
        (name,),
    ).fetchone():
        raise ValueError("pending processor tasks; finish or explicitly disable first")


def _formats(conn: Connection[DictRow], declared: DeclaredProcessor) -> None:
    for fmt in declared.formats:
        register_format(conn, fmt.name, fmt.definition, fmt.template)
    references = {
        output.format for output in declared.spec.outputs if output.format is not None
    }
    for name in references - {fmt.name for fmt in declared.formats}:
        try:
            read_format(conn, name)
        except LookupError:
            raise ValueError("unregistered output format") from None


def _invalidate_previous(
    conn: Connection[DictRow], name: str, *, deactivate: bool
) -> None:
    # 任务外键要求保留每个账号的开关行。换交付后旧尝试、回执及失败重试不能沿用旧资格。
    for row in conn.execute(
        "SELECT user_id FROM processor_access WHERE processor=%s FOR UPDATE", (name,)
    ):
        conn.execute(
            """UPDATE processor_access SET enabled=enabled AND NOT %s,policy_revision=%s
                        WHERE processor=%s AND user_id=%s""",
            (deactivate, uuid7(), name, row["user_id"]),
        )


def _task_digests(
    installation: UUID, revision: UUID, proof: str, fingerprint: str
) -> tuple[bytes, bytes, bytes]:
    # 分别用于和 App 全局去重、派发时核对当前身份、重复登记时核对完整成品。
    bound = task_delivery(installation, revision, proof)
    return (
        hashlib.sha256(proof.encode()).digest(),
        bound,
        hashlib.sha256(bound + bytes.fromhex(fingerprint)).digest(),
    )


def register_processor(
    db: Database, root: Path, previous: UUID | None = None
) -> tuple[UUID, UUID]:
    """登记静态声明或审核后的任务包。既不执行包，也不给它任何 Tenon 调用许可。"""
    declared = _inspect_processor(root)
    name = declared.id
    staged = _verify_stage(root) if declared.spec.task_protocol is not None else None
    definition = Definition(
        id=name,
        role="processor",
        name=declared.name,
        version=declared.version,
        processor=declared.spec,
    ).model_dump(exclude_none=True)
    with db.connect() as conn:
        conn.execute("LOCK TABLE module_installations IN SHARE ROW EXCLUSIVE MODE")
        old = conn.execute(
            "SELECT * FROM module_installations WHERE id=%s FOR UPDATE", (name,)
        ).fetchone()
        if old and (
            old["definition"].get("role") != "processor"
            or not old["definition"].get("processor")
        ):
            raise ValueError("cannot replace another installation")
        if previous is not None and (not old or old["app_revision"] != previous):
            raise ValueError("expected delivery changed")
        # P1 的启用不是同意实际交付。双向切换都要先撤下，避免降级再升级继承授权。
        if (
            old
            and old["definition"]["processor"].get("task_protocol")
            != declared.spec.task_protocol
        ):
            raise ValueError("task protocol changed; withdraw and reinstall first")
        _formats(conn, declared)
        if old and old["definition"] == definition:
            current = old["installation_id"], old["app_revision"]
            if (
                staged is None
                or conn.execute(
                    "SELECT 1 FROM used_deliveries WHERE digest IN (%s,%s,%s) HAVING count(*)=3",
                    _task_digests(*current, *staged),
                ).fetchone()
            ):
                return current
        revision = uuid7()
        if old:
            if previous is None:
                raise ValueError("existing processor requires --previous")
            _idle(conn, name)
            identity = old["installation_id"]
            grants.preserve(conn, identity, declared.spec)
            _invalidate_previous(conn, name, deactivate=False)
            conn.execute(
                "UPDATE module_installations SET app_revision=%s, definition=%s WHERE id=%s",
                (revision, Json(definition), name),
            )
        else:
            if conn.execute(
                "SELECT 1 FROM processor_access WHERE processor=%s AND enabled LIMIT 1",
                (name,),
            ).fetchone():
                raise ValueError("refusing to inherit processor access")
            identity = uuid7()
            conn.execute(
                """INSERT INTO module_installations(id,installation_id,app_revision,definition,pages)
                         VALUES (%s,%s,%s,%s,'{}')""",
                (name, identity, revision, Json(definition)),
            )
        if staged is not None:
            for digest in _task_digests(identity, revision, *staged):
                _consume(conn, digest)
            _requirements(conn)
        return identity, revision


def withdraw(db: Database, installation: UUID, revision: UUID) -> None:
    with db.connect() as conn:
        row = conn.execute(
            """SELECT id,definition FROM module_installations
            WHERE installation_id=%s AND app_revision=%s FOR UPDATE""",
            (installation, revision),
        ).fetchone()
        if not row:
            raise ValueError("installation or revision changed")
        name = row["id"]
        if row["definition"]["role"] != "app":
            if (
                row["definition"]["role"] != "processor"
                or not row["definition"].get("processor")
                or name in ADAPTERS
                or name in RETIRED
            ):
                raise ValueError("not a generic processor")
            _idle(conn, name)
            _invalidate_previous(conn, name, deactivate=True)
        conn.execute(
            "DELETE FROM module_installations WHERE installation_id=%s", (installation,)
        )


SPEECH_FILES = (
    "tenon_rpc.py",
    "tenon_speech.py",
    "speech_peer.py",
    "speech_contract.py",
    "audio_layout.py",
    "audio_container.py",
    "audio_decoder.py",
    "audio_child.py",
)


def register_speech(db: Database, root: Path) -> tuple[UUID, UUID]:
    """只登记通过清单和交付证明校验的转写包，不继承其他模块授权。"""
    expected = {
        STAMP,
        *SPEECH_FILES,
        "package.toml",
        "run",
        "peer.json",
        "decoder.json",
    }
    if (
        root.is_symlink()
        or not root.is_dir()
        # 旧交付不含独立 SDK；新交付必须同时包含程序与许可证，两种布局都要验证完整指纹。
        or {p.name for p in root.iterdir()}
        not in (expected, expected | {"tenon_sdk.py", "TENON-LICENSE"})
    ):
        raise ValueError("unexpected audio package layout")
    stamp = read_json(resource(root, STAMP))
    proof = stamp["proof"]
    manifest = Path(__file__).resolve().parents[3] / "modules/speech/package.toml"
    supplied = resource(root, "package.toml").read_bytes()
    # D025 既有转写交付没有内嵌声明；只认原版清单的确切字节摘要。
    legacy_manifest = (
        hashlib.sha256(supplied).hexdigest()
        == "3ab3d25603d101bc4a16537baed80eef6c94546d5ab3555b70a8f2d1066e9b7a"
    )
    if (
        not isinstance(proof, str)
        or not re.fullmatch("[0-9a-f]{64}", proof)
        or (not legacy_manifest and supplied != manifest.read_bytes())
        or stamp["fingerprint"] != fingerprint(root)
    ):
        raise ValueError("invalid audio delivery")
    peer = read_json(resource(root, "peer.json"))
    model = peer["model"]
    mode = peer.get("mode")
    proof += speech_contract.proof_suffix(
        model, mode, peer["sha256"] if mode is not None else None
    )
    name = (
        "语音转写（短录音）" if model == speech_contract.MODEL else "测试替身（非识别）"
    )
    if mode is not None:
        name += " · 同账号短时复用"
    definition = {
        "id": SPEECH.id,
        "role": "processor",
        "version": SPEECH.version,
        "name": name,
    }
    with db.connect() as conn:
        conn.execute("LOCK TABLE module_installations IN SHARE ROW EXCLUSIVE MODE")
        _formats(conn, TRANSCRIPTION)
        existing = conn.execute(
            "SELECT installation_id,app_revision,definition FROM module_installations WHERE id=%s",
            (SPEECH.id,),
        ).fetchone()
        if existing:
            pair_id = (existing["installation_id"], existing["app_revision"])
            if (
                existing["definition"] == definition
                and conn.execute(
                    "SELECT 1 FROM used_deliveries WHERE digest=%s",
                    (audio_delivery(*pair_id, proof),),
                ).fetchone()
            ):
                return pair_id
            raise ValueError("audio delivery changed; manual review required")
        if conn.execute(
            "SELECT 1 FROM processor_access WHERE processor=%s LIMIT 1", (SPEECH.id,)
        ).fetchone():
            raise ValueError("refusing to inherit processor access")
        identity, revision = uuid7(), uuid7()
        conn.execute(
            "INSERT INTO used_deliveries VALUES (%s)",
            (audio_delivery(identity, revision, proof),),
        )
        conn.execute(
            """INSERT INTO module_installations(id,installation_id,app_revision,definition,pages)
                        VALUES (%s,%s,%s,%s,'{}')""",
            (SPEECH.id, identity, revision, Json(definition)),
        )
        return identity, revision


def main() -> None:
    cli = argparse.ArgumentParser(
        description="离线管理 Ear 应用与处理器交付；不修改 Tenon 或运行中的实例",
        allow_abbrev=False,
    )
    sub = cli.add_subparsers(dest="cmd", required=True)
    for cmd, action in (("stage", stage), ("stage-processor", stage_processor)):
        prepare = sub.add_parser(cmd)
        prepare.add_argument("source", type=Path)
        prepare.add_argument("output", type=Path)
        prepare.set_defaults(prepare=action)
    for cmd in (
        "publish",
        "requirements",
        "withdraw",
        "register-speech",
        "register-processor",
    ):
        parser = sub.add_parser(cmd)
        parser.add_argument("--config", type=Path, required=True)
        if cmd == "register-speech":
            parser.add_argument("package", type=Path)
            parser.add_argument("--approve", action="store_true", required=True)
        elif cmd in ("publish", "register-processor"):
            parser.add_argument("package", type=Path)
            parser.add_argument("--previous", type=UUID)
            parser.add_argument("--approve", action="store_true", required=True)
        elif cmd == "withdraw":
            parser.add_argument("installation", type=UUID)
            parser.add_argument("revision", type=UUID)
            parser.add_argument(
                "--confirm-all-users",
                action="store_true",
                required=True,
                help="撤下全体用户的交付与授权，不删除模块私有数据",
            )
    args = cli.parse_args()
    if hasattr(args, "prepare"):
        args.prepare(args.source, args.output)
        return
    config = load_config(args.config)
    if not config.storage:
        raise ValueError("missing storage")
    db = open_database(config.storage, args.config.resolve().parent)
    if args.cmd == "register-speech":
        print(*register_speech(db, args.package))
    elif args.cmd == "register-processor":
        print(*register_processor(db, args.package, args.previous))
    elif args.cmd == "publish":
        print(*publish(db, args.package, args.previous))
    elif args.cmd == "withdraw":
        withdraw(db, args.installation, args.revision)
    else:
        print(requirements(db), end="")


def cli() -> None:
    import psycopg

    try:
        main()
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OSError,
        psycopg.Error,
    ) as exc:
        raise SystemExit(
            f"交付未确认（{type(exc).__name__}），请核对清单、目录和当前修订"
        ) from None


if __name__ == "__main__":
    cli()
