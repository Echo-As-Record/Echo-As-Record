"""合成两个嵌套归档，不联网、不启动 PostgreSQL。"""

import hashlib
import os
import subprocess
import sys
import tarfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO
from unittest.mock import patch
from zipfile import ZipFile

from src.eupho_core import _pg_download, pg_tools
from src.eupho_core.pg_tools import prepare_postgres


def _fixture(extra: tarfile.TarInfo | None = None) -> bytes:
    payload = BytesIO()
    with tarfile.open(fileobj=payload, mode="w:xz") as txz:
        lib = tarfile.TarInfo("lib")
        lib.type = tarfile.DIRTYPE
        txz.addfile(lib)
        alias = tarfile.TarInfo("lib/libpq.so")
        alias.type = tarfile.SYMTYPE
        alias.linkname = "libpq.so.5"
        txz.addfile(alias)
        for name in ("bin/postgres", "bin/initdb", "lib/libpq.so.5", "share/pg.sql"):
            file = tarfile.TarInfo(name)
            file.size = len(name)
            file.mode = 0o755 if name.startswith("bin/") else 0o644
            txz.addfile(file, BytesIO(name.encode()))
        if extra:
            txz.addfile(extra)
    jar = BytesIO()
    with ZipFile(jar, "w") as archive:
        archive.writestr("postgres-linux-x86_64.txz", payload.getvalue())
    return jar.getvalue()


class PostgresToolsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.cache = Path(self.enterContext(TemporaryDirectory()))
        self.folder = self.cache / "postgresql"
        self.data = _fixture()
        self.enterContext(patch("platform.machine", return_value="x86_64"))
        self.package = replace(
            pg_tools.PACKAGES["x86_64"],
            size=len(self.data),
            sha256=hashlib.sha256(self.data).hexdigest(),
            tree="5831019790fe6a181d542e2eb3e9b739e35120599233d6e657f61b37d62436d6",
        )
        self.archive = self.folder / self.package.filename
        self.enterContext(patch.object(pg_tools, "PACKAGES", {"x86_64": self.package}))
        self.fetch = self.enterContext(patch("subprocess.run", side_effect=self._send))

    def _send(
        self, args: list[str], *, stdout: BinaryIO, timeout: int, **kwargs: object
    ) -> None:
        self.assertEqual(args[-2:], [self.package.url, str(self.package.size)])
        self.assertLessEqual(timeout, 90)
        stdout.write(self.data)

    def test_concurrent_warm_and_offline_reuse(self) -> None:
        with ThreadPoolExecutor(max_workers=4) as pool:
            folders = list(pool.map(prepare_postgres, [self.cache] * 4))
        self.fetch.assert_called_once()
        self.assertEqual(len(set(folders)), 1)
        binary = folders[0]
        self.assertTrue(os.access(binary / "initdb", os.X_OK))
        self.assertTrue(os.access(binary / "postgres", os.X_OK))
        self.assertEqual(self.archive.read_bytes(), self.data)
        self.archive.unlink()
        self.assertEqual(prepare_postgres(self.cache), binary)
        self.fetch.assert_called_once()

    def test_offline_repair_including_libraries_and_unexpected_files(self) -> None:
        self.folder.mkdir(mode=0o700)
        self.archive.write_bytes(self.data)
        binary = prepare_postgres(self.cache)
        root = binary.parent
        external = self.cache / "external"
        external.write_bytes(b"external")
        (binary / "postgres").chmod(0o600)
        (root / "lib/libpq.so.5").write_bytes(b"corrupt")
        (root / "share/pg.sql").unlink()
        (root / "share/pg.sql").symlink_to(external)
        (root / "lib/extra").write_bytes(b"extra")
        self.assertEqual(prepare_postgres(self.cache), binary)
        self.assertTrue(os.access(binary / "postgres", os.X_OK))
        self.assertEqual((root / "lib/libpq.so").read_bytes(), b"lib/libpq.so.5")
        self.assertEqual((root / "share/pg.sql").read_bytes(), b"share/pg.sql")
        self.assertEqual(external.read_bytes(), b"external")
        self.assertFalse((root / "lib/extra").exists())
        self.fetch.assert_not_called()

    def test_bad_download_does_not_publish(self) -> None:
        self.folder.mkdir(mode=0o700)
        self.archive.write_bytes(b"bad")
        for bad in (self.data[:-1], self.data + b"!", b"x" * len(self.data)):
            self.data = bad
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                prepare_postgres(self.cache)
            self.assertEqual(list(self.folder.iterdir()), [self.archive])
            self.assertEqual(self.archive.read_bytes(), b"bad")
        self.fetch.side_effect = subprocess.TimeoutExpired("download", 90)
        with self.assertRaises(subprocess.TimeoutExpired):
            prepare_postgres(self.cache)
        self.assertEqual(list(self.folder.iterdir()), [self.archive])

    def test_bad_cache_is_replaced_and_invalid_tree_is_not_published(self) -> None:
        self.folder.mkdir(mode=0o700)
        self.archive.write_bytes(b"x" * len(self.data))
        wrong = replace(self.package, tree="0" * 64)
        with (
            patch.object(pg_tools, "PACKAGES", {"x86_64": wrong}),
            self.assertRaisesRegex(ValueError, "解包校验"),
        ):
            prepare_postgres(self.cache)
        self.assertEqual(list(self.folder.iterdir()), [self.archive])
        self.assertEqual(self.archive.read_bytes(), self.data)
        self.assertTrue((prepare_postgres(self.cache) / "postgres").is_file())
        self.fetch.assert_called_once()

    def test_lock_wait_is_bounded(self) -> None:
        with (
            patch("fcntl.flock", side_effect=BlockingIOError),
            patch("time.monotonic", side_effect=[0, 106]),
            self.assertRaises(TimeoutError),
        ):
            prepare_postgres(self.cache)
        self.fetch.assert_not_called()

    def test_unsafe_archive_is_never_published(self) -> None:
        target = self.cache / "escape"
        for name, kind in (
            (str(target), tarfile.REGTYPE),
            ("lib/../../../../escape", tarfile.REGTYPE),
            ("lib/alias", tarfile.SYMTYPE),
            ("bin/alias", tarfile.LNKTYPE),
            ("bin/postgres", tarfile.REGTYPE),
            ("lib/fifo", tarfile.FIFOTYPE),
        ):
            item = tarfile.TarInfo(name)
            item.type = kind
            item.linkname = str(target)
            data = _fixture(item)
            package = replace(
                self.package, size=len(data), sha256=hashlib.sha256(data).hexdigest()
            )
            self.folder.mkdir(mode=0o700, exist_ok=True)
            self.archive.write_bytes(data)
            with (
                self.subTest(name=name),
                patch.object(pg_tools, "PACKAGES", {"x86_64": package}),
                self.assertRaisesRegex(ValueError, "路径|链接|条目"),
            ):
                prepare_postgres(self.cache)
            self.assertFalse(target.exists())
            self.assertEqual(list(self.folder.iterdir()), [self.archive])
        self.fetch.assert_not_called()

    def test_reject_unsupported_or_redirected_cache(self) -> None:
        with (
            patch("platform.machine", return_value="i686"),
            self.assertRaises(RuntimeError),
        ):
            prepare_postgres(self.cache)
        self.assertFalse(self.folder.exists())
        self.folder.symlink_to(self.cache)
        for path in (Path("."), self.cache, self.folder):
            with self.subTest(path=path), self.assertRaises(ValueError):
                prepare_postgres(path)
        self.fetch.assert_not_called()

    def test_download_response_bounds(self) -> None:
        with patch.object(_pg_download, "build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.status = 200
            response.getheader.return_value = "101"
            with self.assertRaises(ValueError):
                _pg_download.download(self.package.url, 100)
            response.read.assert_not_called()
            response.getheader.return_value = "100"
            response.read.return_value = b"short"
            with self.assertRaises(ValueError):
                _pg_download.download(self.package.url, 100)
            response.read.assert_called_once_with(101)


class PostgresCliTest(unittest.TestCase):
    def test_cli_requires_tenon_cache(self) -> None:
        for env in ({}, {"TENON_MODULE_CACHE": "."}):
            result = subprocess.run(
                [sys.executable, "-EBs", "-m", "src.eupho_core.pg_tools"],
                env=env,
                check=False,
                capture_output=True,
                timeout=5,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, b"")
