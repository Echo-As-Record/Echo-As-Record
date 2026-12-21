"""Synthetic bytes and a mocked HTTPS transport only; no checkout fixtures required."""

import hashlib
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

import uploader

DEVICE = "01941f29-7c00-7a31-8d92-34a6d38c1e73"
INSTANCE = "01941f29-7c00-7a31-8d92-34a6d38c1e74"
START = "2026-01-01T00:00:00Z"
END = "2026-01-01T00:00:00.9Z"
UPLOADED = "2026-01-02T12:30:00.123456Z"
CONVERSATION = {
    "session_id": "synthetic",
    "agent": "demo",
    "started_at": START,
    "ended_at": END,
    "timezone": "Asia/Shanghai",
    "messages": [{"id": "m", "role": "user", "timestamp": START, "content": "合成片段"}],
}
PAYLOAD = json.dumps(CONVERSATION, ensure_ascii=False).encode() + b"\r\n"
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()
ACCOUNT = {"id": 1, "username": "demo", "display_name": "Demo", "is_admin": False}
PASSWORD = "  synthetic-password  "
TOKEN = "synthetic-token"
ARGS = [
    "--upload",
    "https://ear.example.invalid:8443",
    "--instance-id",
    INSTANCE,
    "--user-id",
    "1",
    "--username",
    "Demo",
    "--device-id",
    DEVICE,
]


class MetadataTests(unittest.TestCase):
    def test_all_capture_fields_and_original_bytes(self):
        self.assertEqual(
            uploader.make_metadata(PAYLOAD, uploader.SAMPLE_ID, DEVICE, "会话.json"),
            {
                "id": uploader.SAMPLE_ID,
                "type": "agent_conversation",
                "source_type": None,
                "source_id": None,
                "capture_device_id": DEVICE,
                "started_at": START,
                "ended_at": END,
                "timezone": "Asia/Shanghai",
                "file_name": "会话.json",
                "media_type": "application/json",
                "format": "demo.conversation.v1",
                "file_size_bytes": len(PAYLOAD),
                "sha256": DIGEST,
                "capture_note": None,
            },
        )

    def test_reject_unfrozen_or_invalid_inputs(self):
        for change in (
            {"started_at": None},
            {"ended_at": None},
            {"ended_at": ""},
            {"ended_at": START},
            {"started_at": "2026-02-30T00:00:00Z"},
            {"started_at": UPLOADED},
            {"started_at": "2026-01-01T00:00:00+08:00"},
            {"started_at": "20260101T000000Z"},
            {"ended_at": "2026-01-01T00:00:00.9999999Z"},
            {"timezone": ""},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                data = json.dumps(CONVERSATION | change).encode()
                uploader.make_metadata(data, uploader.SAMPLE_ID, DEVICE, "a.json")
        for payload in (b"\xff", b"[]", b"{}", b"{"):
            with self.assertRaises(ValueError):
                uploader.make_metadata(payload, uploader.SAMPLE_ID, DEVICE, "a.json")
        for raw, device, name in (
            ("bad", DEVICE, "a"),
            (DEVICE, "bad", "a"),
            (DEVICE, DEVICE, "../a"),
        ):
            with self.assertRaises(ValueError):
                uploader.make_metadata(PAYLOAD, raw, device, name)


class Response(io.BytesIO):
    def __init__(self, status: int, data: dict):
        super().__init__(json.dumps(data).encode())
        self.status = status


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.metadata = uploader.make_metadata(PAYLOAD, uploader.SAMPLE_ID, DEVICE, "basic.json")
        self.info = {
            "instance_id": INSTANCE,
            "mode": "normal",
            "api_versions": ["v1", "dev0-1"],
            "server_version": "0.1",
        }
        self.login = {"user": ACCOUNT, "access_token": TOKEN, "expires_at": UPLOADED}
        self.receipt = {
            "id": uploader.SAMPLE_ID,
            "file_size_bytes": len(PAYLOAD),
            "sha256": DIGEST,
            "uploaded_at": UPLOADED,
        }
        self.detail = dict(
            self.metadata,
            started_at="2026-01-01T00:00:00.000000Z",
            ended_at="2026-01-01T00:00:00.900000Z",
            user_id=1,
            uploaded_at=UPLOADED,
            future_field=True,
        )
        self.replies = [self.info, self.login, ACCOUNT.copy(), self.receipt, self.detail]

    def run_cli(
        self,
        args: list[str],
        *,
        payload: bytes = PAYLOAD,
        status: int = 201,
        fail_at: int | None = None,
        failure: int | Exception = 307,
    ) -> int:
        responses = []
        for index, reply in enumerate(self.replies):
            if index == fail_at:
                error = failure if isinstance(failure, Exception) else Response(failure, {})
                responses.append(error)
                break
            responses.append(Response(status if index == 3 else 200, reply))
        output = io.StringIO()
        with (
            patch.object(Path, "read_bytes", return_value=payload) as read,
            patch.object(uploader, "SAMPLE_SHA256", DIGEST),
            patch.object(uploader, "HTTPSConnection") as https,
            patch.object(uploader.getpass, "getpass", return_value=PASSWORD) as password,
            redirect_stdout(output),
            redirect_stderr(output),
        ):
            self.https = https
            self.password = password
            self.request = https.return_value.request
            https.return_value.getresponse.side_effect = responses
            result = uploader.main(args)
            read.assert_called_once()
        self.output = output.getvalue()
        for private in (PASSWORD.strip(), TOKEN, "合成片段"):
            self.assertNotIn(private, self.output)
        return result

    def test_default_is_offline(self):
        self.assertEqual(self.run_cli([]), 0)
        self.https.assert_not_called()
        self.password.assert_not_called()
        self.assertTrue(uploader.SAMPLE.is_absolute())
        self.assertEqual(
            json.loads(self.output.split("\n", 1)[1]),
            dict(self.metadata, capture_device_id=uploader.PREVIEW_DEVICE),
        )

    def test_new_and_existing_copy(self):
        for status in (201, 200):
            with self.subTest(status=status):
                self.assertEqual(self.run_cli(ARGS, status=status), 0, self.output)
                self.https.assert_called_once_with("ear.example.invalid", 8443, timeout=15)
                calls = [call.args for call in self.request.call_args_list]
                path = f"/api/dev0-1/raw-data/{uploader.SAMPLE_ID}"
                self.assertEqual(
                    [args[:2] for args in calls],
                    [
                        ("GET", "/info"),
                        ("POST", "/api/dev0-1/auth/login"),
                        ("GET", "/api/dev0-1/users/me"),
                        ("PUT", path),
                        ("GET", path),
                    ],
                )
                self.assertEqual(
                    json.loads(calls[1][2]),
                    {"device_id": DEVICE, "username": "Demo", "password": PASSWORD},
                )
                for index, (_, _, _, headers) in enumerate(calls):
                    expected = None if index < 2 else f"Bearer {TOKEN}"
                    self.assertEqual(headers.get("Authorization"), expected)
                content_type = calls[3][3]["Content-Type"]
                message = BytesParser(policy=policy.default).parsebytes(
                    f"Content-Type: {content_type}\r\n\r\n".encode() + calls[3][2]
                )
                self.assertEqual(message.get_content_type(), "multipart/form-data")
                meta, file = message.iter_parts()
                self.assertEqual(meta.get_param("name", header="content-disposition"), "metadata")
                self.assertIsNone(meta.get_filename())
                self.assertEqual(json.loads(meta.get_content()), self.metadata)
                self.assertEqual(file.get_param("name", header="content-disposition"), "file")
                self.assertEqual(file.get_filename(), "basic.json")
                self.assertEqual(file.get_payload(decode=True), PAYLOAD)

    def test_refuse_changed_file_or_unsafe_origin_before_network(self):
        self.assertEqual(self.run_cli(ARGS, payload=PAYLOAD + b" "), 1)
        self.https.assert_not_called()
        for origin in (
            "http://ear.invalid",
            "https://user:synthetic-token@ear.invalid",
            "https://ear.invalid/path",
            "https://ear.invalid?token=synthetic-token",
        ):
            self.assertEqual(self.run_cli(["--upload", origin, *ARGS[2:]]), 1)
            self.https.assert_not_called()
            self.password.assert_not_called()

    def test_fail_closed_on_instance_version_or_account_mismatch(self):
        for step, changed in (
            (0, {"mode": "mock"}),
            (0, {"instance_id": DEVICE}),
            (0, {"api_versions": "dev0-1"}),
            (0, {"api_versions": ["dev0-10"]}),
            (1, {"user": dict(ACCOUNT, id=2)}),
            (1, {"access_token": "bad\r\n"}),
            (2, {"id": True}),
            (2, {"username": "other"}),
        ):
            with self.subTest(step=step, changed=changed), patch.dict(self.replies[step], changed):
                self.assertEqual(self.run_cli(ARGS), 1)
                self.assertEqual(self.request.call_count, step + 1)
                if not step:
                    self.password.assert_not_called()

    def test_no_redirect_or_retry(self):
        for index, failure in (
            (0, 302),
            (1, 307),
            (2, 308),
            (3, 409),
            (3, 503),
            (3, TimeoutError(TOKEN)),
            (4, 401),
        ):
            with self.subTest(index=index, failure=failure):
                self.assertEqual(self.run_cli(ARGS, fail_at=index, failure=failure), 1)
                self.assertEqual(self.request.call_count, index + 1)
                self.https.assert_called_once()

    def test_must_confirm_both_receipt_and_detail(self):
        for step, changed in (
            (3, {"id": DEVICE}),
            (3, {"sha256": TOKEN}),
            (3, {"file_size_bytes": float(len(PAYLOAD))}),
            (3, {"uploaded_at": None}),
            (4, {"user_id": 2}),
            (4, {"format": "other.demo.v1"}),
            (4, {"uploaded_at": START}),
            (4, {"ended_at": START}),
        ):
            with self.subTest(step=step, changed=changed), patch.dict(self.replies[step], changed):
                self.assertEqual(self.run_cli(ARGS), 1)
                self.assertEqual(self.request.call_count, step + 1)
        del self.detail["source_id"]
        self.assertEqual(self.run_cli(ARGS), 1)
