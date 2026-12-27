import hashlib
import json
import unittest
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event
from unittest.mock import Mock, patch
from uuid import uuid4, uuid7

from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx2 import Response

from src.eupho_core.auth import INVALID_CREDENTIALS, build_auth_router, create_admin
from src.eupho_core.config import AuthConfig
from src.eupho_core.database import Database, open_database
from src.eupho_core.http.errors import (
    PROBLEM_TYPE_PREFIX,
    ApiError,
    register_error_handlers,
)
from src.eupho_core.server import create_app
from tests.support import DatabaseTest

ADMIN_SETTINGS = "/api/dev0-2/admin/settings"
DEFAULT_SETTINGS = {
    "registration_enabled": False,
    "session_days": 90,
    "max_upload_bytes": 512 * 1024 * 1024,
}
REGISTER = "/api/dev0-2/auth/register"
LOGIN = "/api/dev0-2/auth/login"
ME = "/api/dev0-2/users/me"
LOGOUT = "/api/dev0-2/auth/logout"
PASSWORD = " 合成密码Abcd "
ACCOUNT = {"username": "AlIce", "password": PASSWORD}
DEVICE = "01941f29-7c00-7a31-8d92-34a6d38c1e73"
CREDENTIALS = ACCOUNT | {"device_id": DEVICE}


def client_for(db: Database, config: AuthConfig) -> TestClient:
    app = FastAPI()
    register_error_handlers(app)
    app.state.database = db
    app.include_router(build_auth_router(config), prefix="/api/dev0-2")
    return TestClient(app)


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def admin_headers(db: Database, client: TestClient) -> dict[str, str]:
    create_admin(db, "Admin", PASSWORD)
    login = client.post(
        LOGIN, json=CREDENTIALS | {"username": "admin"}
    ).raise_for_status()
    return bearer(login.json()["access_token"])


class AdminSettingsTest(DatabaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.enterContext(TestClient(create_app(self.db)))
        self.admin = admin_headers(self.db, self.client)

    def test_live_settings_survive_reopen_and_only_affect_new_sessions(self) -> None:
        c = self.client
        initial = c.get(ADMIN_SETTINGS, headers=self.admin).raise_for_status()
        self.assertIn("no-store", initial.headers["cache-control"])
        self.assertEqual(initial.json(), DEFAULT_SETTINGS)
        self.assertEqual(c.post(REGISTER, json=ACCOUNT).status_code, 403)
        with self.db.connect() as conn:
            old = conn.execute("SELECT expires_at FROM sessions").fetchone()
        assert old
        changed = {
            "registration_enabled": True,
            "session_days": 2,
            "max_upload_bytes": 13,
        }
        for _ in range(2):
            saved = c.put(ADMIN_SETTINGS, headers=self.admin, json=changed)
            self.assertEqual(saved.status_code, 200)
            self.assertEqual(saved.json(), changed)
        self.assertEqual(c.post(REGISTER, json=ACCOUNT).status_code, 201)
        login = c.post(LOGIN, json=CREDENTIALS).raise_for_status().json()
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT expires_at, now() FROM sessions JOIN users ON users.id = user_id WHERE is_admin"
            ).fetchone()
        assert row
        self.assertEqual(row["expires_at"], old["expires_at"])
        for expires, days in (
            (row["expires_at"], 90),
            (datetime.fromisoformat(login["expires_at"]), 2),
        ):
            self.assertAlmostEqual(
                expires - row["now"], timedelta(days=days), delta=timedelta(minutes=1)
            )
        with TestClient(
            create_app(open_database(self.storage, self.base))
        ) as restarted:
            self.assertEqual(
                restarted.get(ADMIN_SETTINGS, headers=self.admin).json(), changed
            )
            restarted.put(
                ADMIN_SETTINGS, headers=self.admin, json=DEFAULT_SETTINGS
            ).raise_for_status()
        self.assertEqual(c.post(REGISTER, json=ACCOUNT).status_code, 403)
        self.assertEqual(
            c.get(ME, headers=bearer(login["access_token"])).status_code, 200
        )

    def test_auth_settings_do_not_change_while_reading_the_body(self) -> None:
        c = self.client
        enabled = DEFAULT_SETTINGS | {"registration_enabled": True}
        c.put(ADMIN_SETTINGS, headers=self.admin, json=enabled).raise_for_status()

        def stream(body: dict[str, str], days: int) -> Iterator[bytes]:
            yield b" "
            with self.db.connect() as conn:
                conn.execute(
                    "UPDATE admin_settings SET registration_enabled=false, session_days=%s",
                    (days,),
                )
            yield json.dumps(body).encode()

        headers = {"Content-Type": "application/json"}
        c.post(REGISTER, headers=headers, content=stream(ACCOUNT, 7)).raise_for_status()
        self.assertEqual(c.post(REGISTER, json=ACCOUNT).status_code, 403)
        login = c.post(
            LOGIN, headers=headers, content=stream(CREDENTIALS, 1)
        ).raise_for_status()
        expires = datetime.fromisoformat(login.json()["expires_at"])
        self.assertAlmostEqual(
            expires - datetime.now(UTC), timedelta(days=7), delta=timedelta(minutes=1)
        )

    def test_permissions_are_checked_on_each_read_and_write(self) -> None:
        c = self.client
        enabled = DEFAULT_SETTINGS | {"registration_enabled": True}
        c.put(ADMIN_SETTINGS, headers=self.admin, json=enabled).raise_for_status()
        c.post(REGISTER, json=ACCOUNT).raise_for_status()
        user = bearer(
            c.post(LOGIN, json=CREDENTIALS).raise_for_status().json()["access_token"]
        )
        with self.db.connect() as conn:
            conn.execute("UPDATE users SET is_admin=false WHERE is_admin")
        for headers, status, error in (
            ({}, 401, "unauthorized"),
            (user, 403, "forbidden"),
            (self.admin, 403, "forbidden"),
        ):
            for result in (
                c.get(ADMIN_SETTINGS, headers=headers),
                c.put(ADMIN_SETTINGS, headers=headers, json=DEFAULT_SETTINGS),
            ):
                self.assertEqual(result.status_code, status)
                self.assertEqual(result.json()["type"], PROBLEM_TYPE_PREFIX + error)
                self.assertNotIn("session_days", result.text)
        with self.db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT registration_enabled FROM admin_settings"
                ).fetchone(),
                {"registration_enabled": True},
            )

    def test_strict_full_replacement_and_safe_errors(self) -> None:
        c = self.client
        c.headers.update(self.admin)
        invalid: dict[str, list[object]] = {
            "registration_enabled": [1, "true", None],
            "session_days": [0, 3651, True, 1.0, "7", None],
            "max_upload_bytes": [0, 2**63, True, 1.0, "9", None],
            "private-key": ["private-value"],
        }
        for field, values in invalid.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    result = c.put(
                        ADMIN_SETTINGS, json=DEFAULT_SETTINGS | {field: value}
                    )
                    self.assertEqual(result.status_code, 422)
                    self.assertEqual(
                        result.json()["errors"][0]["pointer"],
                        "#/" + field if field in DEFAULT_SETTINGS else "#",
                    )
                    self.assertNotIn("private", result.text)
        self.assertEqual(
            c.put(ADMIN_SETTINGS, json={"registration_enabled": True}).status_code, 422
        )
        self.assertEqual(c.put(ADMIN_SETTINGS).status_code, 422)
        self.assertEqual(
            c.put(
                ADMIN_SETTINGS, content=b"{}", headers={"Content-Type": "text/plain"}
            ).status_code,
            415,
        )
        for content, status in (
            (b"{", 400),
            (b'{"session_days":1,"session_days":2}', 400),
            (b" " * 16385, 413),
        ):
            result = c.put(
                ADMIN_SETTINGS,
                content=content,
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(result.status_code, status)
        self.assertEqual(c.get(ADMIN_SETTINGS).json(), DEFAULT_SETTINGS)
        for days, size in ((1, 1), (3650, 2**63 - 1)):
            valid = DEFAULT_SETTINGS | {"session_days": days, "max_upload_bytes": size}
            self.assertEqual(
                c.put(ADMIN_SETTINGS, json=valid).raise_for_status().json(), valid
            )


class AuthRequestTest(unittest.TestCase):
    def setUp(self) -> None:
        self.db = Mock(spec=Database)
        self.client = self.enterContext(client_for(self.db, AuthConfig()))
        self.addCleanup(self.db.connect.assert_not_called)

    def test_registration_closed_by_default(self) -> None:
        response = self.client.post(REGISTER, json=ACCOUNT)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            response.json()["type"], PROBLEM_TYPE_PREFIX + "registration-disabled"
        )

    def test_invalid_requests_never_echo_secrets(self) -> None:
        for path in (REGISTER, LOGIN):
            response = self.client.post(
                path,
                content=b'{"password":"secret',
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(response.status_code, 400)
            self.assertNotIn("secret", response.text)
        response = self.client.post(
            REGISTER,
            json={"username": "ab", "password": "secret", "unknown-secret": True},
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(
            {item["pointer"] for item in response.json()["errors"]},
            {"#/username", "#/password", "#"},
        )
        self.assertNotIn("secret", response.text)
        with self.assertRaises(ValueError) as caught:
            create_admin(self.db, "alice", "secret")
        self.assertNotIn("secret", str(caught.exception))

    def test_field_constraints(self) -> None:
        invalid: dict[str, list[object]] = {
            "username": ["_abc", " alice", "abc ", "a" * 33, "Key", None],
            "password": ["🔒" * 7, "密" * 129, None],
            "display_name": ["  ", "a\nb", "a\x00", "a\u2028", "\tb", "密" * 65, None],
            "is_admin": [True],
            "id": [1],
        }
        for field, values in invalid.items():
            for value in values:
                with self.subTest(field=field):
                    result = self.client.post(REGISTER, json=ACCOUNT | {field: value})
                    self.assertEqual(result.status_code, 422)
        for device in (None, str(uuid4()), DEVICE.upper(), DEVICE.replace("-", "")):
            result = self.client.post(LOGIN, json=ACCOUNT | {"device_id": device})
            self.assertEqual(result.status_code, 422)

    def test_missing_or_ambiguous_bearer(self) -> None:
        for headers in (
            [],
            [("Authorization", "Basic secret")],
            [("Authorization", "Bearer secret")] * 2,
        ):
            for response in (
                self.client.get(ME, headers=headers),
                self.client.post(LOGOUT, headers=headers),
            ):
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.headers["WWW-Authenticate"], "Bearer")
                self.assertEqual(
                    response.json()["type"], PROBLEM_TYPE_PREFIX + "unauthorized"
                )
                self.assertNotIn("secret", response.text)

    def test_sequential_attempts_have_no_source_quota(self) -> None:
        with (
            patch(
                "src.eupho_core.auth._authenticate",
                side_effect=ApiError(INVALID_CREDENTIALS),
            ),
            patch("src.eupho_core.auth._create_user", return_value=None),
            client_for(self.db, AuthConfig(registration_enabled=True)) as client,
        ):
            for _ in range(11):
                self.assertEqual(client.post(LOGIN, json=CREDENTIALS).status_code, 401)
                self.assertEqual(client.post(REGISTER, json=ACCOUNT).status_code, 409)

    def test_password_slots_are_shared_and_released_on_error(self) -> None:
        busy = Barrier(3, timeout=10)
        release = Event()

        def verify(db: Database, data: object) -> None:
            busy.wait()
            self.assertTrue(release.wait(timeout=10))
            raise ApiError(INVALID_CREDENTIALS)

        with (
            patch("src.eupho_core.auth._authenticate", side_effect=verify),
            patch("src.eupho_core.auth._create_user", return_value=None) as create,
            client_for(self.db, AuthConfig(registration_enabled=True)) as client,
            ThreadPoolExecutor(2) as pool,
        ):
            logins = [
                pool.submit(client.post, LOGIN, json=CREDENTIALS) for _ in range(2)
            ]
            try:
                busy.wait()  # 两个登录都进入密码校验后，再尝试注册。
                response = client.post(REGISTER, json=ACCOUNT)
                self.assertEqual(response.status_code, 429)
                self.assertEqual(response.headers["Retry-After"], "1")
                self.assertEqual(
                    response.json()["type"], PROBLEM_TYPE_PREFIX + "rate-limit-exceeded"
                )
                create.assert_not_called()
            finally:
                release.set()
            for login in logins:
                self.assertEqual(login.result().status_code, 401)
            self.assertEqual(client.post(REGISTER, json=ACCOUNT).status_code, 409)


class AuthTest(DatabaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.enterContext(
            client_for(self.db, AuthConfig(registration_enabled=True))
        )

    def login(self, **overrides: str) -> str:
        response = self.client.post(LOGIN, json=CREDENTIALS | overrides)
        self.assertEqual(response.status_code, 200)
        return response.json()["access_token"]

    def test_registration_login_and_persistent_session(self) -> None:
        result = self.client.post(REGISTER, json=ACCOUNT)
        self.assertEqual(result.status_code, 201)
        user = {
            "id": 1,
            "username": "alice",
            "display_name": "alice",
            "is_admin": False,
        }
        self.assertEqual(result.json(), user)
        with self.db.connect() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM sessions").fetchone())
            row = conn.execute("SELECT password_hash FROM users").fetchone()
            assert row
            self.assertTrue(row["password_hash"].startswith("$argon2id$"))
        response = self.client.post(LOGIN, json=CREDENTIALS | {"username": "ALICE"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        body = response.json()
        self.assertEqual(set(body), {"user", "access_token", "expires_at"})
        self.assertEqual(body["user"], user)
        self.assertRegex(body["expires_at"], r"\.\d{6}Z$")
        token = body["access_token"]
        with client_for(self.db, AuthConfig(session_days=2)) as restarted:
            self.assertEqual(restarted.get(ME, headers=bearer(token)).json(), user)
            new = restarted.post(LOGIN, json=CREDENTIALS | {"device_id": str(uuid7())})
            self.assertEqual(new.status_code, 200)
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT token_hash, expires_at, now() AS now FROM sessions WHERE device_id = %s",
                (DEVICE,),
            ).fetchone()
            assert row
            self.assertEqual(row["token_hash"], hashlib.sha256(token.encode()).digest())
            self.assertEqual(
                row["expires_at"], datetime.fromisoformat(body["expires_at"])
            )
            for login, days in ((body, 90), (new.json(), 2)):
                expires = datetime.fromisoformat(login["expires_at"])
                self.assertAlmostEqual(
                    expires - row["now"],
                    timedelta(days=days),
                    delta=timedelta(minutes=1),
                )

    def test_failed_login_and_expired_session(self) -> None:
        admin = create_admin(self.db, "Alice", PASSWORD)
        self.assertTrue(admin.is_admin)
        token = self.login()
        failed = self.client.post(
            LOGIN, json=CREDENTIALS | {"password": PASSWORD.strip()}
        )
        unknown = self.client.post(LOGIN, json=CREDENTIALS | {"username": "unknown"})
        self.assertEqual(failed.status_code, 401)
        self.assertEqual(failed.headers["WWW-Authenticate"], "Bearer")
        self.assertEqual(
            failed.json()["type"], PROBLEM_TYPE_PREFIX + "invalid-credentials"
        )
        self.assertEqual(failed.json(), unknown.json())
        self.assertNotIn(PASSWORD.strip(), failed.text)
        self.assertEqual(
            self.client.get(ME, headers=bearer(token)).json(), admin.model_dump()
        )
        with self.db.connect() as conn:
            conn.execute("UPDATE sessions SET expires_at = now()")
        invalid = self.client.get(ME, headers=bearer("invalid"))
        for result in (
            self.client.get(ME, headers=bearer(token)),
            self.client.post(LOGOUT, headers=bearer(token)),
        ):
            self.assertEqual(result.status_code, 401)
            self.assertEqual(result.json(), invalid.json())
            self.assertNotIn(token, result.text)

    def test_concurrent_registration_and_admin_initialization(self) -> None:
        start = Barrier(2, timeout=10)

        def register(name: str) -> Response:
            start.wait()
            return self.client.post(
                REGISTER, json=ACCOUNT | {"username": name, "display_name": "  合成  "}
            )

        def initialize(name: str) -> bool:
            start.wait()
            try:
                return create_admin(self.db, name, PASSWORD).is_admin
            except ValueError:
                return False

        with ThreadPoolExecutor(2) as pool:
            created, conflict = sorted(
                pool.map(register, ["alice", "ALICE"]), key=lambda r: r.status_code
            )
            self.assertEqual(created.status_code, 201)
            self.assertEqual(created.json()["display_name"], "合成")
            self.assertEqual(conflict.status_code, 409)
            self.assertEqual(
                conflict.json()["type"], PROBLEM_TYPE_PREFIX + "username-taken"
            )
            with self.assertRaises(ValueError):
                create_admin(self.db, "ALICE", PASSWORD)
            self.assertEqual(sum(pool.map(initialize, ["admin1", "admin2"])), 1)
        with self.assertRaises(ValueError):
            create_admin(self.db, "admin3", PASSWORD)

    def test_concurrent_replacement_and_logout_are_scoped(self) -> None:
        self.assertEqual(self.client.post(REGISTER, json=ACCOUNT).status_code, 201)
        create_admin(self.db, "bob", PASSWORD)
        old = self.login()
        other_device = self.login(device_id=str(uuid7()))
        other_user = self.login(username="bob")
        start = Barrier(2, timeout=10)

        def replace(_: int) -> str:
            start.wait()
            return self.login()

        with ThreadPoolExecutor(2) as pool:
            tokens = list(pool.map(replace, range(2)))
        self.assertEqual(self.client.post(LOGOUT, headers=bearer(old)).status_code, 401)
        valid = [
            token
            for token in tokens
            if self.client.get(ME, headers=bearer(token)).status_code == 200
        ]
        self.assertEqual(len(valid), 1)
        current = bearer(valid[0])
        logout = self.client.post(LOGOUT, headers=current)
        self.assertEqual((logout.status_code, logout.content), (204, b""))
        self.assertEqual(self.client.post(LOGOUT, headers=current).status_code, 401)
        self.assertEqual(self.client.get(ME, headers=current).status_code, 401)
        for token in (other_device, other_user):
            self.assertEqual(
                self.client.get(ME, headers=bearer(token)).status_code, 200
            )
