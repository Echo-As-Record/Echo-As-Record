"""首次角色仲裁、保留身份与事务回滚。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from src.eupho_core.role_storage import ensure_role
from tests import support

APP = "lab.example.main"


class RoleStorageTest(support.DatabaseTest):
    def test_reserved_identity_and_rollback(self) -> None:
        with self.db.connect() as conn:
            for name, role in (
                ("eupho.core.main", "app"),
                ("eupho.core.main", "processor"),
                ("bad", "app"),
                (APP, "collector"),
            ):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    ensure_role(conn, name, role)
            self.assertEqual(conn.execute("SELECT * FROM module_roles").fetchall(), [])
            with conn.transaction(force_rollback=True):
                ensure_role(conn, APP, "app")
            ensure_role(conn, APP, "processor")
            ensure_role(conn, APP, "processor")
            with self.assertRaisesRegex(ValueError, "conflicting"):
                ensure_role(conn, APP, "app")

    def test_concurrent_first_admission_has_one_role(self) -> None:
        start = Barrier(2, timeout=5)

        def admit(role: str) -> str | None:
            with self.db.connect() as conn:
                start.wait()
                try:
                    ensure_role(conn, APP, role)
                except ValueError:
                    return None
                return role

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(admit, ["app", "processor"]))
        (winner,) = [role for role in results if role]
        with self.db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT * FROM module_roles").fetchall(),
                [{"module_id": APP, "role": winner}],
            )
