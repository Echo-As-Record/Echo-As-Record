"""独立于客户端的归档安全、二进制消息与 OpenAPI 断言。"""

import asyncio
import hashlib
import io
import stat
import unittest
import zipfile
from unittest.mock import AsyncMock, MagicMock, patch

from tenon_sdk import Pipe

from src.eupho_core.gateway.transfer import MAX_BLOB, FileInfo, offer, receive
from src.eupho_core.modules.bundles import load_bundles, validate_bundle
from src.eupho_core.modules.description import parse_app
from src.eupho_core.modules.models import AppCall
from src.tenon_rpc import Link
from tests.fixtures.app.probe import bundle, description
from tests.support import app
from tests.test_apps import BINDING, CALL, MODULES, request


def archive(
    *names: str, method: int = zipfile.ZIP_DEFLATED, link: bool = False
) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        for name in names:
            info = zipfile.ZipInfo(name)
            if link:
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
            z.writestr(
                info, b"" if name.endswith("/") else b"test", compress_type=method
            )
    return data.getvalue()


class WebBundleTest(unittest.TestCase):
    def test_store_deflate_and_unicode(self):
        validate_bundle(bundle())
        validate_bundle(
            archive("index.html", "assets/", "assets/图片.png", "bundle.js")
        )

    def test_reject_ambiguous_resource_names_and_links(self):
        for names in [
            ("missing.html",),
            ("index.html", "INDEX.HTML"),
            ("index.html", "lib", "lib/x"),
            ("index.html", "lib/x", "LIB"),
            ("index.html", "á", "a\u0301"),
        ]:
            with self.subTest(names=names), self.assertRaises(ValueError):
                validate_bundle(archive(*names))
        for name in [
            "../out",
            "/out",
            "foo/./bar",
            "assets//name",
            "C:/x",
            r"foo\bar",
            "NUL.txt",
            "name.",
            "x" * 513,
        ]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate_bundle(archive("index.html", name))
        with self.assertRaises(ValueError):
            validate_bundle(archive("index.html", link=True))

    def test_no_partial_zip_or_oversized_expansion(self):
        data = bundle()
        for raw in (
            data[:-1],
            data + b"x",
            b"x" + data,
            data.replace(b"Probe", b"Other"),
            archive("index.html", method=zipfile.ZIP_BZIP2),
        ):
            with self.assertRaises(ValueError):
                validate_bundle(raw)
        for key in ["MAX_TOTAL", "MAX_FILES", "MAX_FILE"]:
            with (
                patch("src.eupho_core.modules.bundles." + key, 1),
                self.assertRaises(ValueError),
            ):
                validate_bundle(archive("index.html", "data.js"))

    def test_platform_only_empty_exports_and_explicit_permissions(self):
        info = description()["frontend"]["default"]
        empty = {"frontend": {"phone": info}, "exports": {}}
        app_data = parse_app(BINDING, empty)
        self.assertEqual(app_data.description.requested_permissions, [])
        self.assertEqual(app_data.description.exports, {})
        for delta in [
            {"size": 0},
            {"size": True},
            {"size": 32 * 1024**2 + 1},
            {"sha256": "G" * 64},
            {"runtime": "1.0.0"},
            {"requires": list[str]()},
        ]:
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                parse_app(BINDING, empty | {"frontend": {"default": info | delta}})

    def test_openapi_download_and_calls(self):
        spec = app.openapi()
        files = spec["paths"][
            MODULES + "/{module_id}/frontends/{app_revision}/{entry}"
        ]["get"]
        self.assertEqual(set(files["responses"]["200"]["content"]), {"application/zip"})
        call = spec["paths"][CALL]["post"]
        content = call["requestBody"]["content"]
        self.assertEqual(set(content), {"application/json", "multipart/form-data"})
        self.assertEqual(
            content["multipart/form-data"]["schema"]["required"], ["metadata", "file"]
        )
        self.assertEqual(
            set(spec["components"]["schemas"]["AppCall"]["required"]),
            {"arguments", "method", "app_revision", "app_id"},
        )
        self.assertIn(
            "app_error", spec["components"]["schemas"]["Problem"]["properties"]
        )

    def test_business_input_does_not_extend_control_plane(self):
        payload = request({"id": BINDING.provider, "app_revision": "a" * 64})
        for bad in [
            {"service": "lab.name"},
            {"version": "1.0"},
            {"user_context": "x"},
            {"subject": "x"},
            {"arguments": {"a": float("nan")}},
            {"arguments": {"b": 2**53}},
            {"response_type": "file"},
        ]:
            with self.subTest(change=bad), self.assertRaises(ValueError):
                AppCall.model_validate(payload | bad)


class TransferTest(unittest.IsolatedAsyncioTestCase):
    async def test_exact_size_digest_and_eof(self):
        raw = b"abc"
        digest = hashlib.sha256(raw).hexdigest()
        for pieces in ([raw, b""], [b"a", b"bc", b""]):
            pipe = MagicMock(spec=Pipe)
            pipe.read = AsyncMock(side_effect=pieces)
            self.assertEqual(await receive(pipe, 3, digest), raw)
        for parts in (
            [
                b"",
            ],
            [b"ab", b""],
            [b"cba", b""],
            [raw, b"d"],
        ):
            pipe = MagicMock(spec=Pipe)
            pipe.read = AsyncMock(side_effect=parts)
            with self.assertRaises(ValueError):
                await receive(pipe, 3, digest)
        with self.assertRaises(ValueError):
            FileInfo(media_type="text/plain\r\nX-Test: 1", size=1, sha256=digest)
        with self.assertRaises(ValueError):
            FileInfo(media_type="text/plain", size=MAX_BLOB + 1, sha256=digest)

    async def test_cancel_pending_and_close(self):
        link = MagicMock(spec=Link)
        pipe = MagicMock(spec=Pipe)
        pipe.pipe_id = "p"
        link.create_pipe = AsyncMock(return_value=pipe)
        link.cancel_pipe = AsyncMock()
        with self.assertRaises(asyncio.CancelledError):
            async with offer(link, "binding", "receive"):
                raise asyncio.CancelledError
        link.cancel_pipe.assert_awaited_once_with("p")
        pipe.close.assert_called()

    async def test_invalid_or_truncated_bundle_never_loaded(self):
        for accepted in (1, False, True):
            link = MagicMock(spec=Link)
            pipe = MagicMock(spec=Pipe)
            pipe.pipe_id = "frontend"
            pipe.read = AsyncMock(side_effect=[bundle()[:-1], b""])
            link.create_pipe = AsyncMock(return_value=pipe)
            link.cancel_pipe = AsyncMock()
            link.call = AsyncMock(return_value={"accepted": accepted})
            candidate = parse_app(BINDING, description())
            with self.assertRaises(ValueError):
                await load_bundles(link, candidate)
            self.assertFalse(candidate.bundles)
            pipe.close.assert_called()
            if accepted is not True:
                pipe.read.assert_not_called()
