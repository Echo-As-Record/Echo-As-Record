"""离线、显式批准的 App 交付。Core 运行时不从包目录读取资源。"""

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
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid7

from psycopg import Connection
from psycopg.rows import DictRow
from psycopg.types.json import Json

import audio_layout
import speech_contract
from app_models import Definition, Object
from app_ui import read_json, validate_pages
from config import load_config
from database import Database, open_database
from processing import AUDIO, PROCESSORS, SEGMENTS, SPEECH, Processor, audio_delivery
from record_storage import register_format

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
        or definition.id in PROCESSORS
        or len(permissions) != len(definition.requested_permissions)
        or len(scopes) != len(definition.egress_scopes)
        or len(scopes) > 32
        or bool(scopes) != ("data.egress" in permissions)
    ):
        raise ValueError("invalid permissions or identity")
    for export in definition.exports or []:
        if (
            export.service
            in (
                "ear.context",
                "ear.processing",
                "ear.streams",
                "demo.processor",
                AUDIO.service,
                SEGMENTS.service,
                SEGMENTS.stream_service,
                SPEECH.service,
                SPEECH.stream_service,
            )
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


def stage(source: Path, output: Path) -> None:
    """生成与本次交付绑定的凭据，不将其放进客户端资源或源码仓库。"""
    if (
        output.resolve().is_relative_to(source.resolve())
        or source.is_symlink()
        or (source / STAMP).exists()
    ):
        raise ValueError("invalid staging path")
    expected = fingerprint(source)
    inspect_package(source)
    output.mkdir(mode=0o700)
    shutil.copytree(source, output, dirs_exist_ok=True, symlinks=True)
    output.chmod(0o700)
    inspect_package(output)
    if expected != fingerprint(output):
        raise ValueError("package changed during staging")
    with (output / STAMP).open("x", encoding="utf-8") as f:
        os.fchmod(f.fileno(), 0o600)
        json.dump({"proof": secrets.token_hex(32), "fingerprint": expected}, f)


def _requirements(conn: Connection[DictRow]) -> str:
    versions: dict[str, tuple[int, int]] = {}
    for row in conn.execute(
        "SELECT definition FROM module_installations WHERE definition->>'role'='app'"
    ):
        for export in Definition.model_validate(row["definition"]).exports or []:
            version = pair(export.version)
            old = versions.get(export.service, version)
            if old[0] != version[0]:
                raise ValueError("conflicting service majors")
            # 依赖查询取最宽的兼容集合，每次转发再核对该应用的具体版本。
            versions[export.service] = min(old, version)
    if not versions:
        return "additional_requires = []\n"
    return "".join(
        f'[[additional_requires]]\nservice = "{key}"\nversion = "{a}.{b}"\n\n'
        for key, (a, b) in sorted(versions.items())
    )


def requirements(db: Database) -> str:
    with db.connect() as conn:
        return _requirements(conn)


def publish(
    db: Database, root: Path, previous: UUID | None = None
) -> tuple[UUID, UUID]:
    delivery = inspect_package(root)
    definition = delivery.definition
    stamp = read_json(resource(root, STAMP))
    if stamp["fingerprint"] != fingerprint(root):
        raise ValueError("package changed after staging")
    proof = stamp["proof"]
    if not re.fullmatch("[0-9a-f]{64}", proof):
        raise ValueError("invalid proof")
    digest = hashlib.sha256(proof.encode()).digest()
    with db.connect() as conn:
        conn.execute("LOCK TABLE module_installations IN SHARE ROW EXCLUSIVE MODE")
        old = conn.execute(
            "SELECT * FROM module_installations WHERE id=%s FOR UPDATE",
            (definition.id,),
        ).fetchone()
        if (old["app_revision"] if old else None) != previous:
            raise ValueError("expected delivery changed")
        if not conn.execute(
            "INSERT INTO used_deliveries (digest) VALUES (%s) ON CONFLICT DO NOTHING RETURNING 1",
            (digest,),
        ).fetchone():
            raise ValueError("delivery already used; stage a fresh copy")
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
                Json(definition.model_dump()),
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


def withdraw(db: Database, installation: UUID, revision: UUID) -> None:
    with db.connect() as conn:
        if not conn.execute(
            """DELETE FROM module_installations WHERE installation_id=%s AND app_revision=%s
            AND definition->>'role'='app' RETURNING id""",
            (installation, revision),
        ).fetchone():
            raise ValueError("installation or revision changed")


def register_audio(db: Database, root: Path) -> tuple[UUID, UUID]:
    return _register(db, root, AUDIO)


def register_segments(db: Database, root: Path) -> tuple[UUID, UUID]:
    return _register(db, root, SEGMENTS)


def register_speech(db: Database, root: Path) -> tuple[UUID, UUID]:
    return _register(db, root, SPEECH)


def _register(db: Database, root: Path, processor: Processor) -> tuple[UUID, UUID]:
    """校验、解码和转写各自首次登记，不扩大已有授权。"""
    segment = processor == SEGMENTS
    name = processor.id.split(".")[1]
    expected = {STAMP, "tenon_audio.py", "tenon_rpc.py", "package.toml", "run"}
    if processor == SPEECH:
        expected.update(
            {"tenon_speech.py", "speech_peer.py", "speech_contract.py", "peer.json"}
        )
    if processor in (SEGMENTS, SPEECH):
        expected.update(
            {
                "tenon_segments.py",
                "audio_layout.py",
                "audio_container.py",
                "audio_decoder.py",
                "audio_child.py",
                "decoder.json",
            }
        )
    if (
        root.is_symlink()
        or not root.is_dir()
        or {p.name for p in root.iterdir()} != expected
    ):
        raise ValueError("unexpected audio package layout")
    stamp = read_json(resource(root, STAMP))
    proof = stamp["proof"]
    manifest = Path(__file__).parent / "tenon" / name / "package.toml"
    if (
        not isinstance(proof, str)
        or not re.fullmatch("[0-9a-f]{64}", proof)
        or resource(root, "package.toml").read_bytes() != manifest.read_bytes()
        or stamp["fingerprint"] != fingerprint(root)
    ):
        raise ValueError("invalid audio delivery")
    definition = {
        "id": processor.id,
        "role": "processor",
        "version": processor.version,
        "name": "本机音频解码与分段（不转写）" if segment else "音频原件校验（不转写）",
    }
    if processor == SPEECH:
        peer = read_json(resource(root, "peer.json"))
        model = peer["model"]
        mode = peer.get("mode")
        proof += speech_contract.proof_suffix(
            model, mode, peer["sha256"] if mode is not None else None
        )
        definition["name"] = (
            "语音转写（短录音）"
            if model == speech_contract.MODEL
            else "测试替身（非识别）"
        )
        if mode is not None:
            definition["name"] += " · 同账号短时复用"
    with db.connect() as conn:
        conn.execute("LOCK TABLE module_installations IN SHARE ROW EXCLUSIVE MODE")
        if processor == SPEECH:
            register_format(
                conn, speech_contract.FORMAT, speech_contract.schema(), "{text}"
            )
        if segment:
            register_format(
                conn, audio_layout.FORMAT, audio_layout.schema(), audio_layout.TEMPLATE
            )
        existing = conn.execute(
            "SELECT installation_id,app_revision,definition FROM module_installations WHERE id=%s",
            (processor.id,),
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
            "SELECT 1 FROM processor_access WHERE processor=%s LIMIT 1", (processor.id,)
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
            (processor.id, identity, revision, Json(definition)),
        )
        return identity, revision


def main() -> None:
    cli = argparse.ArgumentParser(
        description="离线管理 Ear 应用交付；不修改 Tenon 或运行中的实例",
        allow_abbrev=False,
    )
    sub = cli.add_subparsers(dest="cmd", required=True)
    prepare = sub.add_parser("stage")
    prepare.add_argument("source", type=Path)
    prepare.add_argument("output", type=Path)
    for cmd in (
        "publish",
        "requirements",
        "withdraw",
        "register-audio",
        "register-segments",
        "register-speech",
    ):
        parser = sub.add_parser(cmd)
        parser.add_argument("--config", type=Path, required=True)
        if cmd in ("register-audio", "register-segments", "register-speech"):
            parser.add_argument("package", type=Path)
            parser.add_argument("--approve", action="store_true", required=True)
        elif cmd == "publish":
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
    if args.cmd == "stage":
        stage(args.source, args.output)
        return
    config = load_config(args.config)
    if not config.storage:
        raise ValueError("missing storage")
    db = open_database(config.storage, args.config.resolve().parent)
    if args.cmd == "register-speech":
        print(*register_speech(db, args.package))
    elif args.cmd == "register-segments":
        print(*register_segments(db, args.package))
    elif args.cmd == "register-audio":
        print(*register_audio(db, args.package))
    elif args.cmd == "publish":
        print(*publish(db, args.package, args.previous))
    elif args.cmd == "withdraw":
        withdraw(db, args.installation, args.revision)
    else:
        print(requirements(db), end="")


if __name__ == "__main__":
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
