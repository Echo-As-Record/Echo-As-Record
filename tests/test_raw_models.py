import unittest
from unittest.mock import MagicMock

from pydantic import ValidationError

from src.eupho_core.auth import User
from src.eupho_core.event_query import INVALID_CURSOR, INVALID_TIME_RANGE
from src.eupho_core.http.errors import ApiError
from src.eupho_core.raw_data.models import Capture, RawData, Receipt
from src.eupho_core.raw_data.query import RawQuery, list_raw_data

_CAPTURE: dict[str, object] = {
    "id": "01941f29-7c00-7a31-8d92-34a6d38c1e71",
    "type": "imu",
    "source_type": "smart_ring",
    "source_id": "01941f29-7c00-7a31-8d92-34a6d38c1e72",
    "capture_device_id": "01941f29-7c00-7a31-8d92-34a6d38c1e73",
    "started_at": "2026-12-17T18:00:00+08:00",
    "ended_at": "2026-12-17T10:00:01Z",
    "timezone": "Asia/Shanghai",
    "file_name": "合成数据.csv",
    "media_type": "text/csv",
    "format": "example.imu.v1",
    "file_size_bytes": 18,
    "sha256": "e4f34a396d5d1ea38c5a98f739c6f0a8df94dfec17af5fe95f26fafdc81f5a3d",
    "capture_note": "合成\n样本",
}
_ROW = {**_CAPTURE, "user_id": 1, "uploaded_at": "2026-12-17T12:00:00.001Z"}


class CaptureTest(unittest.TestCase):
    def test_user_id_is_a_strict_positive_bigint(self) -> None:
        account = {"username": "alice", "display_name": "Alice", "is_admin": False}
        for model, data, field in ((User, account, "id"), (RawData, _ROW, "user_id")):
            for value in (1, 2**63 - 1):
                with self.subTest(model=model, value=value):
                    model.model_validate({**data, field: value})
            for invalid in (True, "1", 1.0, 0, -1, 2**63):
                with (
                    self.subTest(model=model, value=invalid),
                    self.assertRaises(ValidationError),
                ):
                    model.model_validate({**data, field: invalid})

    def test_capture_and_server_fields(self) -> None:
        data = RawData.model_validate(_ROW)
        self.assertEqual(RawData.model_validate(data.model_dump()), data)
        self.assertEqual(
            data.model_dump(mode="json")["started_at"], "2026-12-17T10:00:00.000000Z"
        )
        receipt = Receipt.model_validate(_ROW).model_dump(mode="json")
        self.assertEqual(
            set(receipt), {"id", "file_size_bytes", "sha256", "uploaded_at"}
        )
        self.assertEqual(receipt["uploaded_at"], "2026-12-17T12:00:00.001000Z")
        with self.assertRaises(ValidationError):
            Capture.model_validate(_ROW)

    def test_nullable_fields_still_required(self) -> None:
        point = dict.fromkeys(_CAPTURE, None) | {
            key: _CAPTURE[key]
            for key in (
                "id",
                "type",
                "capture_device_id",
                "started_at",
                "file_size_bytes",
                "sha256",
            )
        }
        self.assertIsNone(Capture.model_validate(point).ended_at)
        for key in _CAPTURE:
            incomplete = point.copy()
            del incomplete[key]
            with self.subTest(key=key), self.assertRaises(ValidationError):
                Capture.model_validate(incomplete)

    def test_unknown_types_and_formats_are_preserved(self) -> None:
        values = {
            "type": "sensor_3d",
            "source_id": None,
            "media_type": "application/vnd.example+json",
            "format": "third_party.signal_3d.v2",
            "capture_note": "🌏" * 4096,
            "file_size_bytes": 0,
        }
        result = Capture.model_validate(_CAPTURE | values).model_dump(mode="json")
        self.assertEqual({key: result[key] for key in values}, values)

    def test_invalid_capture_fields(self) -> None:
        invalid: dict[str, tuple[object, ...]] = {
            "id": ("01941f29-7c00-4a31-8d92-34a6d38c1e71",),
            "source_id": ("01941F29-7C00-7A31-8D92-34A6D38C1E72",),
            "capture_device_id": (None, "01941f297c007a318d9234a6d38c1e73"),
            "type": ("", "IMU", "1d", "a__b", "a_", "a" * 65),
            "source_type": (None, "", "smart-ring"),
            "started_at": (
                None,
                123,
                "2026-12-17T10:00:00",
                "2026-12-17T10:00:00.0000001Z",
            ),
            "ended_at": ("2026-12-17T10:00:00Z", "2026-12-17T09:00:00Z"),
            "timezone": ("+08:00", "Mars/City", "../UTC", "localtime"),
            "file_name": ("", " ", ".", "..", "/x", "dir\\x", "C:x", "a\rb", "x" * 256),
            "media_type": (
                "text/*",
                "text/CSV",
                "text/csv; charset=utf-8",
                "text/csv\r\nx:y",
                "a/" + "x" * 128,
            ),
            "format": ("imu", "vendor.imu", "vendor.imu.v01", "a..v1", "a.b.v1.0"),
            "file_size_bytes": (True, 1.0, "1", -1, 2**63),
            "sha256": ("a" * 63, "F" * 64, "g" * 64),
            "capture_note": ("字" * 4097,),
        }
        for key, values in invalid.items():
            for value in (*values, "x\0y"):
                with (
                    self.subTest(key=key, value=value),
                    self.assertRaises(ValidationError),
                ):
                    Capture.model_validate(_CAPTURE | {key: value})


class RawQueryTest(unittest.TestCase):
    def test_query_constraints(self) -> None:
        query = RawQuery()
        self.assertEqual(
            (query.limit, query.sort_by, query.order, query.time_match),
            (20, "started_at", "desc", "overlaps"),
        )
        for params in (
            {"limit": 0},
            {"limit": 101},
            {"type": ["audio,image"]},
            {"source_type": "A"},
            {"sort_by": "id"},
            {"order": "bad"},
            {"time_match": "bad"},
            {"user_id": 1},
        ):
            with self.subTest(params=params), self.assertRaises(ValidationError):
                RawQuery.model_validate(params)

    def test_invalid_time_range(self) -> None:
        db = MagicMock()
        for end in ("2026-12-17T10:00:00Z", "2026-12-17T09:00:00Z"):
            query = RawQuery.model_validate(
                {"start": _CAPTURE["started_at"], "end": end}
            )
            with self.assertRaises(ApiError) as exc:
                list_raw_data(db, 1, query)
            self.assertEqual(exc.exception.definition, INVALID_TIME_RANGE)
        db.connect.assert_not_called()

    def test_cursor_scope_and_tampering(self) -> None:
        db = MagicMock(cursor_key=b"synthetic")
        rows = db.connect.return_value.__enter__.return_value.execute.return_value
        rows.__iter__.return_value = [_ROW, _ROW]
        rows.rowcount = 2
        page = list_raw_data(db, 1, RawQuery(type=["imu", "audio"], limit=1))
        self.assertEqual(len(page.items), 1)
        cursor = page.next_cursor
        assert cursor is not None
        query = RawQuery(type=["audio", "imu", "imu"], cursor=cursor)
        rows.__iter__.return_value = []
        rows.rowcount = 0
        self.assertIsNone(list_raw_data(db, 1, query).next_cursor)
        db.connect.reset_mock()
        for user_id, change in (
            (2, {}),
            (1, {"type": ["imu"]}),
            (1, {"order": "asc"}),
            (1, {"sort_by": "uploaded_at"}),
            (1, {"cursor": ""}),
            (1, {"cursor": "无效"}),
            (1, {"cursor": cursor + "!"}),
            (1, {"cursor": "A" + cursor[1:]}),
        ):
            with self.subTest(change=change), self.assertRaises(ApiError) as exc:
                list_raw_data(db, user_id, query.model_copy(update=change))
            self.assertEqual(exc.exception.definition, INVALID_CURSOR)
            self.assertIsNone(exc.exception.detail)
        db.connect.assert_not_called()
