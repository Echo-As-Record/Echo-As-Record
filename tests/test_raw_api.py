import hashlib
import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from uuid import uuid7

from fastapi.testclient import TestClient
from httpx2 import Response

from src.eupho_core.auth import create_admin
from src.eupho_core.config import AuthConfig
from src.eupho_core.server import create_app
from tests.support import DatabaseTest
from tests.test_auth import (
    ACCOUNT,
    ADMIN_SETTINGS,
    CREDENTIALS,
    DEFAULT_SETTINGS,
    LOGIN,
    PASSWORD,
    REGISTER,
    admin_headers,
    bearer,
)

ROOT = "/api/dev0-2/raw-data"
SAMPLE = b"0,0,0,1\n500,0,1,0\n"


def capture(content: bytes) -> dict[str, object]:
    return {
        "id": str(uuid7()),
        "type": "imu",
        "source_type": None,
        "source_id": None,
        "capture_device_id": str(uuid7()),
        "started_at": "2026-12-17T18:00:00+08:00",
        "ended_at": "2026-12-17T10:00:01Z",
        "timezone": "Asia/Shanghai",
        "file_name": "合成数据.csv",
        "media_type": "text/csv",
        "format": None,
        "file_size_bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
        "capture_note": "合成\n样本",
    }


class UploadCase(DatabaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.service = create_app(self.db, AuthConfig(registration_enabled=True))
        self.client = self.enterContext(TestClient(self.service))
        self.assertEqual(self.client.post(REGISTER, json=ACCOUNT).status_code, 201)
        self.headers = bearer(
            self.client.post(LOGIN, json=CREDENTIALS).json()["access_token"]
        )
        self.data = capture(SAMPLE)
        self.path = f"{ROOT}/{self.data['id']}"

    def put(
        self,
        data: dict[str, object],
        content: bytes = SAMPLE,
        *,
        headers: dict[str, str] | None = None,
    ) -> Response:
        return self.client.put(
            f"{ROOT}/{data['id']}",
            headers=self.headers if headers is None else headers,
            data={"metadata": json.dumps(data, ensure_ascii=False)},
            files={"file": ("../not-used.bin", content, "application/octet-stream")},
        )


class RawApiTest(UploadCase):
    def test_round_trip_and_semantic_retry(self) -> None:
        created = self.put(self.data)
        self.assertEqual(created.status_code, 201)
        self.assertEqual(
            set(created.json()), {"id", "file_size_bytes", "sha256", "uploaded_at"}
        )
        retry = self.put(self.data | {"started_at": "2026-12-17T10:00:00.000000Z"})
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.json(), created.json())
        detail = self.client.get(self.path, headers=self.headers).json()
        self.assertEqual(
            detail,
            self.data
            | {
                "user_id": 1,
                "started_at": "2026-12-17T10:00:00.000000Z",
                "ended_at": "2026-12-17T10:00:01.000000Z",
                "uploaded_at": created.json()["uploaded_at"],
            },
        )
        downloaded = self.client.get(self.path + "/file", headers=self.headers)
        self.assertEqual(downloaded.status_code, 200)
        for path in (ROOT, self.path, f"{ROOT}/{uuid7()}"):
            result = self.client.get(path, headers=self.headers)
            self.assertIn("no-store", result.headers["Cache-Control"])
        self.assertEqual(downloaded.content, SAMPLE)
        self.assertEqual(downloaded.headers["content-type"], "text/csv")
        self.assertIn("sandbox", downloaded.headers["content-security-policy"])
        self.assertEqual(downloaded.headers["x-content-type-options"], "nosniff")
        self.assertTrue(
            downloaded.headers["content-disposition"].startswith("attachment;")
        )
        self.assertEqual(int(downloaded.headers["content-length"]), len(SAMPLE))
        self.assertNotIn("not-used", downloaded.headers["content-disposition"])

    def test_invalid_content_and_conflict_never_overwrite(self) -> None:
        for data, error in (
            (self.data | {"sha256": "0" * 64}, "sha256-mismatch"),
            (self.data | {"file_size_bytes": 1}, "file-size-mismatch"),
        ):
            result = self.put(data)
            self.assertEqual(result.status_code, 422)
            self.assertTrue(result.json()["type"].endswith("/" + error))
        self.assertEqual(
            self.client.get(self.path, headers=self.headers).status_code, 404
        )
        self.assertEqual(self.put(self.data).status_code, 201)
        for change in (
            {"file_name": "other.csv"},
            {"capture_note": None},
            {"timezone": None},
            {"type": "audio"},
        ):
            self.assertEqual(self.put(self.data | change).status_code, 409)
        changed = b"changed"
        self.assertEqual(
            self.put(
                self.data
                | {
                    "file_size_bytes": len(changed),
                    "sha256": hashlib.sha256(changed).hexdigest(),
                },
                changed,
            ).status_code,
            409,
        )
        self.assertEqual(self.put(self.data, b"short").status_code, 422)
        self.assertEqual(
            self.client.get(self.path + "/file", headers=self.headers).content, SAMPLE
        )
        self.assertFalse(any(self.db.directory.glob(".incoming-*")))

    def test_authentication_and_account_isolation(self) -> None:
        self.assertEqual(
            self.client.put(self.path, content=b"not a form").status_code, 401
        )
        for path in (ROOT, self.path, self.path + "/file"):
            self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(self.put(self.data).status_code, 201)
        create_admin(self.db, "admin", PASSWORD)
        other = bearer(
            self.client.post(LOGIN, json=CREDENTIALS | {"username": "admin"}).json()[
                "access_token"
            ]
        )
        missing = self.client.get(f"{ROOT}/{uuid7()}", headers=other)
        for path in (self.path, self.path + "/file"):
            result = self.client.get(path, headers=other)
            self.assertEqual(result.status_code, 404)
            self.assertEqual(result.json(), missing.json())
        self.assertEqual(
            self.client.get(ROOT, headers=other).json(),
            {"items": [], "next_cursor": None},
        )
        self.assertEqual(
            self.put(self.data | {"capture_note": "other"}, headers=other).status_code,
            201,
        )
        self.assertEqual(self.client.get(self.path, headers=other).json()["user_id"], 2)
        self.assertEqual(
            self.client.get(self.path, headers=self.headers).json()["capture_note"],
            self.data["capture_note"],
        )

    def test_malformed_forms_and_unsafe_metadata(self) -> None:
        result = self.client.put(self.path, headers=self.headers, content=b"bad")
        self.assertEqual(result.status_code, 415)
        for text in (
            "{",
            json.dumps(self.data | {"secret-input": "private"}),
            json.dumps(self.data | {"user_id": 2}),
        ):
            result = self.client.put(
                self.path,
                headers=self.headers,
                data={"metadata": text},
                files={"file": ("x", SAMPLE)},
            )
            self.assertEqual(result.status_code, 422)
            self.assertEqual(result.json()["errors"][0]["pointer"], "#/metadata")
            self.assertNotIn("secret-input", result.text)
            self.assertNotIn("private", result.text)
        wrong = self.client.put(
            self.path,
            headers=self.headers,
            data={"metadata": json.dumps(capture(SAMPLE))},
            files={"file": ("x", SAMPLE)},
        )
        self.assertEqual(wrong.status_code, 422)
        self.assertTrue(wrong.json()["type"].endswith("/raw-data-id-mismatch"))
        form = self.client.build_request(
            "PUT",
            self.path,
            headers=self.headers,
            data={"metadata": json.dumps(self.data)},
            files={"file": ("x", SAMPLE)},
        )
        payload = form.read()
        headers = self.headers | {"content-type": form.headers["content-type"]}
        for broken in (
            payload[:-8],
            payload.replace(b'"imu"', b'"\xff"'),
            payload.replace(b'name="metadata"', b'name="other"'),
        ):
            self.assertEqual(
                self.client.put(self.path, headers=headers, content=broken).status_code,
                400,
            )
        self.assertEqual(
            self.client.get(self.path, headers=self.headers).status_code, 404
        )

    def test_limit_and_spooled_file(self) -> None:
        payload = b"x" * (1024 * 1024 + 1)
        data = capture(payload) | {"media_type": None}
        admin = admin_headers(self.db, self.client)

        def set_limit(limit: int) -> None:
            self.client.put(
                ADMIN_SETTINGS,
                headers=admin,
                json=DEFAULT_SETTINGS | {"max_upload_bytes": limit},
            ).raise_for_status()

        set_limit(len(payload) - 1)
        with patch("src.eupho_core.raw_data.api.save") as save:
            self.assertEqual(self.put(data, payload).status_code, 413)
            save.assert_not_called()
        set_limit(len(payload))
        self.assertEqual(self.put(data, payload).status_code, 201)
        set_limit(1)
        self.assertEqual(self.put(data, payload).status_code, 413)
        response = self.client.get(f"{ROOT}/{data['id']}/file", headers=self.headers)
        self.assertEqual(response.content, payload)
        self.assertEqual(response.headers["content-type"], "application/octet-stream")

    def test_multipart_uses_one_limit_from_headers_through_storage(self) -> None:
        admin = admin_headers(self.db, self.client)
        payload = b"x" * (128 * 1024 + 1)
        data = capture(payload)
        path = f"{ROOT}/{data['id']}"
        form = self.client.build_request(
            "PUT",
            path,
            data={"metadata": json.dumps(data)},
            files={"file": ("sample", payload)},
        )
        body = form.read()
        headers = self.headers | {"content-type": form.headers["content-type"]}

        def stream() -> Iterator[bytes]:
            # 读到第一块后收紧限额；整个表单和文件本身都超过新限额。
            yield body[:1024]
            with self.db.connect() as conn:
                conn.execute("UPDATE admin_settings SET max_upload_bytes=1")
            yield body[1024:]

        self.client.put(
            ADMIN_SETTINGS,
            headers=admin,
            json=DEFAULT_SETTINGS | {"max_upload_bytes": len(payload)},
        ).raise_for_status()
        result = self.client.put(path, headers=headers, content=stream())
        self.assertEqual(result.status_code, 201)
        # 超过总量时应先于鉴权（已知长度）或 multipart 解析（流式）拒绝。
        self.assertEqual(self.client.put(path, content=body).status_code, 413)
        result = self.client.put(
            path, headers=headers, content=iter([b"x" * len(body)])
        )
        self.assertEqual(result.status_code, 413)
        self.assertEqual(
            self.client.get(path + "/file", headers=self.headers).content, payload
        )

    def test_wrong_directory_never_acknowledges(self) -> None:
        marker = self.db.directory / ".eupho-instance"
        marker.write_text(str(uuid7()), encoding="ascii")
        with TestClient(self.service, raise_server_exceptions=False) as client:
            result = client.put(
                self.path,
                headers=self.headers,
                data={"metadata": json.dumps(self.data)},
                files={"file": ("x", SAMPLE)},
            )
        self.assertEqual(result.status_code, 500)
        self.assertEqual(list(self.db.directory.iterdir()), [marker])
        self.assertEqual(
            self.client.get(self.path, headers=self.headers).status_code, 404
        )

    def test_metadata_limit_and_field_diagnostics(self) -> None:
        result = self.put(self.data | {"capture_note": "x" * 4097})
        self.assertEqual(result.status_code, 422)
        error = result.json()["errors"][0]
        self.assertEqual(error["pointer"], "#/metadata/capture_note")
        self.assertIn("4096", error["detail"])
        self.assertEqual(
            self.put(self.data | {"capture_note": "x" * 65536}).status_code, 413
        )
        for change, message in (
            ({"source_id": str(uuid7())}, "来源类别"),
            ({"ended_at": self.data["started_at"]}, "结束时间"),
        ):
            result = self.put(self.data | change)
            self.assertEqual(result.status_code, 422)
            self.assertIn(message, result.json()["errors"][0]["detail"])

    def test_concurrent_retries_and_conflicts(self) -> None:
        start = Barrier(4, timeout=15)

        def upload(note: str) -> Response:
            start.wait()
            return self.put(self.data | {"capture_note": note})

        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(upload, ["a", "b", "a", "b"]))
        self.assertEqual(sorted(r.status_code for r in results), [200, 201, 409, 409])
        receipts = [r.json() for r in results if r.status_code < 300]
        self.assertEqual(receipts[0], receipts[1])
        self.assertEqual(
            len(self.client.get(ROOT, headers=self.headers).json()["items"]), 1
        )

        records = self.client.get("/api/dev0-2/records", headers=self.headers).json()[
            "items"
        ]
        self.assertEqual([r["raw_data_id"] for r in records], [self.data["id"]])

    def test_failed_publish_and_damaged_copy_cannot_acknowledge(self) -> None:
        with (
            TestClient(self.service, raise_server_exceptions=False) as client,
            patch(
                "src.eupho_core.raw_data.storage.sync_directory", side_effect=OSError()
            ),
        ):
            result = client.put(
                self.path,
                headers=self.headers,
                data={"metadata": json.dumps(self.data)},
                files={"file": ("x", SAMPLE)},
            )
            self.assertEqual(result.status_code, 500)
        self.assertEqual(
            self.client.get(self.path, headers=self.headers).status_code, 404
        )
        self.assertEqual(
            self.client.get("/api/dev0-2/records", headers=self.headers).json()[
                "items"
            ],
            [],
        )
        self.assertEqual(self.put(self.data).status_code, 201)
        original = self.db.directory / f"1-{self.data['id']}"
        original.write_bytes(b"x" * len(SAMPLE))
        for result in (
            self.put(self.data),
            self.client.get(self.path + "/file", headers=self.headers),
        ):
            self.assertEqual(result.status_code, 500)
            self.assertTrue(result.json()["type"].endswith("/stored-file-unavailable"))
        self.assertEqual(original.read_bytes(), b"x" * len(SAMPLE))

    def test_interval_boundaries_and_cursor(self) -> None:
        point = self.data | {"id": str(uuid7()), "ended_at": None, "type": "audio"}
        for data in (self.data, point):
            self.assertEqual(self.put(data).status_code, 201)

        def page(**params: str) -> Response:
            return self.client.get(ROOT, headers=self.headers, params=params)

        start, end = "2026-12-17T10:00:00Z", "2026-12-17T10:00:01Z"
        for match, count in (
            ("starts_in", 2),
            ("ends_in", 1),
            ("contained_in", 2),
            ("overlaps", 2),
        ):
            self.assertEqual(
                len(page(start=start, end=end, time_match=match).json()["items"]), count
            )
        self.assertEqual(page(start=end).json()["items"], [])
        self.assertEqual(page(end=start).json()["items"], [])
        self.assertEqual(page(start=end, end=start).status_code, 422)
        self.assertEqual(page(user_id="2").status_code, 422)
        self.assertEqual(
            len(
                self.client.get(
                    ROOT + "?type=audio&type=imu", headers=self.headers
                ).json()["items"]
            ),
            2,
        )
        first = page(limit="1").json()
        self.assertEqual(first["items"][0]["id"], point["id"])
        cursor = first["next_cursor"]
        second = page(cursor=cursor).json()
        self.assertEqual(second["items"][0]["id"], self.data["id"])
        self.assertIsNone(second["next_cursor"])
        self.assertEqual(page(cursor=cursor, order="asc").status_code, 422)
        self.assertEqual(
            page(order="asc", sort_by="uploaded_at").json()["items"][0]["id"],
            self.data["id"],
        )
