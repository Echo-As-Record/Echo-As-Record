"""受信合成处理器的离线交付、身份与依赖；不运行包内程序。"""

import hashlib
import json
import stat
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid7

from src.ear_core.modules.catalog import change_access, lookup
from src.ear_core.modules.installation import (
    STAMP,
    fingerprint,
    inspect_package,
    main,
    package_proof,
    publish,
    register_processor,
    requirements,
    stage_processor,
    withdraw,
)
from src.ear_core.modules.models import AccessChange
from src.ear_core.processing.declarations import parse_processor
from src.ear_core.processing.registry import executable_registrations, task_delivery
from tests.support import DatabaseTest
from tests.test_apps import prepare
from tests.test_raw_api import UploadCase

CONTEXT = 'requires = [{service="ear.task_context", version="1.0"}]'
PROTOCOL = 'task_protocol = "1.0"'
MANIFEST = f"""manifest_version = 1
[package]
namespace = "lab"
id = "measure"
version = "1.0.0"
[[modules]]
id = "main"
name = "合成测量"
version = "1.0.0"
protocol = "1.0"
command = ["./run"]
{CONTEXT}
[modules.provides]
"lab.measure" = ["1.2"]
[modules.extensions.ear]
version = 1
role = "processor"
[modules.extensions.ear.processor]
service = "lab.measure"
version = "1.2"
{PROTOCOL}
inputs = [{{type="imu"}}]
outputs = [{{type="peak", evidence="computed"}}]
"""
STATIC = MANIFEST.replace(PROTOCOL, "").replace(CONTEXT, "")


def source(base: Path, manifest: str = MANIFEST) -> Path:
    root = base / str(uuid7())
    root.mkdir()
    (root / "package.toml").write_text(manifest, encoding="utf-8")
    run = root / "run"
    run.write_text('#!/bin/sh\ntouch "$(dirname "$0")/executed"\nexit 1\n')
    run.chmod(0o700)
    return root


def staged(base: Path, manifest: str = MANIFEST) -> Path:
    target = base / str(uuid7())
    stage_processor(source(base, manifest), target)
    return target


def proof(root: Path) -> str:
    return json.loads((root / STAMP).read_bytes())["proof"]


def restamp(root: Path, token: str) -> None:
    (root / STAMP).write_text(
        json.dumps({"proof": token, "fingerprint": fingerprint(root)})
    )


class ProcessorStageTest(TestCase):
    def setUp(self) -> None:
        self.base = Path(self.enterContext(TemporaryDirectory()))

    def test_task_protocol_requires_exact_context_and_distinct_service(self) -> None:
        self.assertIsNone(parse_processor(tomllib.loads(STATIC)).spec.task_protocol)
        self.assertIsNone(
            parse_processor(
                tomllib.loads(MANIFEST.replace(PROTOCOL, ""))
            ).spec.task_protocol
        )
        task = parse_processor(tomllib.loads(MANIFEST)).spec
        self.assertEqual((task.version, task.task_protocol), ("1.2", "1.0"))
        for invalid in (
            MANIFEST.replace(PROTOCOL, 'task_protocol = "1.1"'),
            MANIFEST.replace(PROTOCOL, "task_protocol = 1.0"),
            MANIFEST.replace(CONTEXT, ""),
            MANIFEST.replace(CONTEXT, CONTEXT.replace("}", ", optional=true}")),
            MANIFEST.replace(CONTEXT, CONTEXT.replace("1.0", "1.1")),
            MANIFEST.replace("ear.task_context", "ear.context"),
        ):
            with self.subTest(manifest=invalid), self.assertRaises(ValueError):
                parse_processor(tomllib.loads(invalid))

    def test_dynamic_services_cannot_reuse_core_providers_or_static_dependencies(
        self,
    ) -> None:
        with (Path(__file__).resolve().parents[1] / "package.toml").open("rb") as file:
            (core,) = tomllib.load(file)["modules"]
        reserved = set(core["provides"]) | {
            r["service"] for r in core.get("requires", [])
        }
        self.assertIn("ear.task_context", reserved)
        app = prepare(self.base / "app")
        originals = {
            p: p.read_text() for p in (app / "package.toml", app / "probe.page.json")
        }
        for service in reserved:
            with self.subTest(service=service), self.assertRaises(ValueError):
                parse_processor(tomllib.loads(MANIFEST.replace("lab.measure", service)))
            for path, text in originals.items():
                path.write_text(text.replace("lab.probe", service))
            with (
                self.subTest(export=service),
                self.assertRaisesRegex(ValueError, "only explicitly provided"),
            ):
                inspect_package(app)

    def test_cli_creates_private_fresh_copies_without_execution(self) -> None:
        root = source(self.base)
        target = self.base / "out"
        with patch(
            "sys.argv", ["app_deploy.py", "stage-processor", str(root), str(target)]
        ):
            main()
        self.assertFalse((root / STAMP).exists())
        self.assertFalse((root / "executed").exists())
        self.assertFalse((target / "executed").exists())
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((target / STAMP).stat().st_mode), 0o600)
        self.assertRegex(proof(target), r"^[a-f0-9]{64}$")
        self.assertEqual(
            json.loads((target / STAMP).read_bytes())["fingerprint"], fingerprint(root)
        )
        other = self.base / "other"
        stage_processor(root, other)
        self.assertNotEqual(proof(target), proof(other))
        with self.assertRaises(ValueError):
            stage_processor(target, self.base / "restaged")

    def test_reject_static_packages_nested_destinations_and_links(self) -> None:
        out = self.base / "out"
        with self.assertRaises(ValueError):
            stage_processor(source(self.base, STATIC), out)
        root = source(self.base)
        with self.assertRaises(ValueError):
            stage_processor(root, root / "nested")
        for link in (Path.symlink_to, Path.hardlink_to):
            root = source(self.base)
            link(root / "extra", root / "run")
            with self.subTest(link=link), self.assertRaises(ValueError):
                stage_processor(root, out)
        self.assertFalse(out.exists())


class ProcessorDeliveryTest(DatabaseTest):
    def test_registration_verifies_stamp_and_full_package(self) -> None:
        with self.assertRaises(ValueError):
            register_processor(self.db, source(self.base))
        root = staged(self.base)
        restamp(root, "not a proof")
        with self.assertRaises(ValueError):
            register_processor(self.db, root)
        root = staged(self.base)
        (root / "run").chmod(0o600)
        with self.assertRaises(ValueError):
            register_processor(self.db, root)
        (root / "run").chmod(0o700)
        (root / "extra").symlink_to(root / "run")
        with self.assertRaises(ValueError):
            register_processor(self.db, root)
        self.assertEqual(executable_registrations(self.db), [])

    def test_only_current_artifact_is_idempotent_and_old_proof_cannot_return(
        self,
    ) -> None:
        root = staged(self.base)
        token = proof(root)
        first = register_processor(self.db, root)
        self.assertFalse((root / "executed").exists())
        self.assertEqual(register_processor(self.db, root), first)
        self.assertEqual(register_processor(self.db, root, first[1]), first)
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM module_installations WHERE installation_id=%s",
                (first[0],),
            ).fetchone()
            assert row is not None
            self.assertIsNone(row["proof_digest"])
            self.assertNotIn(token, str(row))
            digests = {
                r["digest"] for r in conn.execute("SELECT digest FROM used_deliveries")
            }
            self.assertIn(hashlib.sha256(token.encode()).digest(), digests)
            self.assertIn(task_delivery(*first, token), digests)
        # 同一份声明、旧证明，重算被替换程序的指纹不能伪装成幂等登记。
        changed = staged(self.base)
        (changed / "run").write_text("exit 2")
        restamp(changed, token)
        with self.assertRaises(ValueError):
            register_processor(self.db, changed, first[1])
        fresh = staged(self.base)
        with self.assertRaises(ValueError):
            register_processor(self.db, fresh)
        second = register_processor(self.db, fresh, first[1])
        self.assertEqual(first[0], second[0])
        self.assertNotEqual(first[1], second[1])
        with self.assertRaises(ValueError):
            register_processor(self.db, fresh, first[1])
        with self.assertRaises(ValueError):
            register_processor(self.db, root, second[1])
        self.assertEqual(register_processor(self.db, fresh), second)
        withdraw(self.db, *second)
        with self.assertRaises(ValueError):
            register_processor(self.db, fresh)
        third = register_processor(self.db, staged(self.base))
        self.assertNotEqual(third[0], first[0])

    def test_package_binding_is_opt_in_and_cannot_be_downgraded(self) -> None:
        manifest = MANIFEST.replace(
            PROTOCOL, PROTOCOL + '\nproof_binding = "package-v1"'
        )
        other = source(self.base, manifest)
        (other / "run").chmod(0o600)
        with self.assertRaisesRegex(ValueError, "executable"):
            stage_processor(other, self.base / "invalid")
        target = staged(self.base, manifest)
        approved = fingerprint(target)
        token = proof(target)
        with self.assertRaisesRegex(ValueError, "approved fingerprint"):
            register_processor(self.db, target)
        with self.assertRaisesRegex(ValueError, "mismatch"):
            register_processor(self.db, target, expected_fingerprint="0" * 64)
        self.assertEqual(executable_registrations(self.db), [])
        key = register_processor(self.db, target, expected_fingerprint=approved)
        self.assertEqual(
            register_processor(self.db, target, expected_fingerprint=approved), key
        )
        with self.db.connect() as conn:
            digests = {
                r["digest"] for r in conn.execute("SELECT digest FROM used_deliveries")
            }
        self.assertIn(task_delivery(*key, package_proof(token, approved)), digests)
        self.assertNotIn(task_delivery(*key, token), digests)
        with self.assertRaisesRegex(ValueError, "downgrade"):
            register_processor(self.db, staged(self.base), key[1])
        (target / "run").write_text("#!/bin/sh\nexit 90\n")
        restamp(target, token)
        with self.assertRaisesRegex(ValueError, "mismatch"):
            register_processor(self.db, target, key[1], expected_fingerprint=approved)
        with self.assertRaisesRegex(ValueError, "already used"):
            register_processor(
                self.db, target, key[1], expected_fingerprint=fingerprint(target)
            )
        (entry,) = executable_registrations(self.db)
        self.assertEqual(entry.delivery, key)
        self.assertFalse((target / "executed").exists())

    def test_one_use_proof_is_shared_with_apps_in_both_directions(self) -> None:
        root = staged(self.base)
        app = prepare(self.base / "app")
        app_proof = proof(app)
        register_processor(self.db, root)
        restamp(app, proof(root))
        with self.assertRaisesRegex(ValueError, "already used"):
            publish(self.db, app)
        restamp(app, app_proof)
        publish(self.db, app)
        other = staged(self.base, MANIFEST.replace("measure", "other"))
        restamp(other, app_proof)
        with self.assertRaisesRegex(ValueError, "already used"):
            register_processor(self.db, other)

    def test_requirements_merge_compatible_versions_and_rollback_conflicts(
        self,
    ) -> None:
        app = prepare(self.base / "app")
        shared = MANIFEST.replace("lab.measure", "lab.probe")
        root = staged(self.base, shared)
        first = register_processor(self.db, root)
        self.assertEqual(
            tomllib.loads(requirements(self.db))["additional_requires"],
            [{"service": "lab.probe", "version": "1.2"}],
        )
        app_id = publish(self.db, app)
        self.assertEqual(
            tomllib.loads(requirements(self.db))["additional_requires"],
            [{"service": "lab.probe", "version": "1.0"}],
        )
        upgrade = staged(self.base, shared.replace('"1.2"', '"2.0"'))
        with self.assertRaisesRegex(ValueError, "conflicting service majors"):
            register_processor(self.db, upgrade, first[1])
        self.assertEqual(register_processor(self.db, root), first)
        withdraw(self.db, *app_id)
        second = register_processor(self.db, upgrade, first[1])
        with self.assertRaisesRegex(ValueError, "conflicting service majors"):
            publish(self.db, prepare(self.base / "new"))
        self.assertEqual(
            tomllib.loads(requirements(self.db))["additional_requires"],
            [{"service": "lab.probe", "version": "2.0"}],
        )
        withdraw(self.db, *second)
        self.assertEqual(
            tomllib.loads(requirements(self.db))["additional_requires"], []
        )


class ProcessorTransitionTest(UploadCase):
    def test_static_access_cannot_cross_the_protocol_boundary(self) -> None:
        static = source(self.base, STATIC)
        root = staged(self.base)
        first = register_processor(self.db, static)
        self.assertEqual(register_processor(self.db, static), first)
        self.assertEqual(executable_registrations(self.db), [])
        self.assertEqual(
            tomllib.loads(requirements(self.db))["additional_requires"], []
        )

        def enable(enabled: bool) -> None:
            change_access(
                self.db,
                1,
                first[0],
                AccessChange(
                    enabled=enabled,
                    base_policy_revision=lookup(self.db, 1, first[0]).policy_revision,
                    granted_permissions=[],
                ),
            )

        enable(True)
        with self.assertRaises(ValueError):
            register_processor(self.db, root, first[1])
        self.put(self.data).raise_for_status()
        with self.assertRaises(ValueError):
            register_processor(self.db, root, first[1])
        with self.assertRaises(ValueError):
            withdraw(self.db, *first)
        enable(False)
        with self.assertRaises(ValueError):
            register_processor(self.db, root, first[1])
        withdraw(self.db, *first)
        second = register_processor(self.db, root)
        self.assertNotEqual(second[0], first[0])
        entry = lookup(self.db, 1, second[0])
        self.assertFalse(entry.enabled)
        self.assertEqual(entry.granted_inputs, [])
        with self.assertRaises(ValueError):
            register_processor(self.db, static, second[1])
        (active,) = executable_registrations(self.db)
        self.assertEqual(active.delivery, second)
