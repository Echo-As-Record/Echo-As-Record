import io
import unittest
from contextlib import chdir, redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from config import load_config
from main import app, main


class ConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.run_server = self.enterContext(patch("main.uvicorn.run"))

    def test_default_path_and_values(self) -> None:
        with chdir(self.directory):
            Path("config.toml").write_text("[server]\n", encoding="utf-8")
            main([])
        self.run_server.assert_called_once_with(
            app, host="127.0.0.1", port=8001, access_log=False, proxy_headers=False
        )

    def test_explicit_path(self) -> None:
        path = self.directory / "instance.toml"
        path.write_text('[server]\nhost = "::1"\nport = 9000\n', encoding="utf-8")
        main(["--config", str(path)])
        self.run_server.assert_called_once_with(
            app, host="::1", port=9000, access_log=False, proxy_headers=False
        )

    def test_missing_file(self) -> None:
        with chdir(self.directory), redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaises(SystemExit) as error:
                main([])
            self.assertFalse(Path("config.toml").exists())
        self.assertNotEqual(error.exception.code, 0)
        self.assertIn("config.example.toml", stderr.getvalue())
        self.run_server.assert_not_called()

    def test_invalid_config(self) -> None:
        path = self.directory / "bad.toml"
        for content in (
            "[server",
            "[sever]",
            "server.prot = 9000",
            'server.host = " "',
            'server.port = "9000"',
            "server.port = true",
            "server.port = 0",
            "server.port = 65536",
        ):
            with (
                self.subTest(content=content),
                redirect_stderr(io.StringIO()) as stderr,
            ):
                path.write_text(content, encoding="utf-8")
                with self.assertRaises(SystemExit) as error:
                    main(["--config", str(path)])
                self.assertNotEqual(error.exception.code, 0)
                self.assertIn(str(path), stderr.getvalue())
                self.run_server.assert_not_called()

    def test_example_config(self) -> None:
        config = load_config(Path(__file__).with_name("config.example.toml"))
        self.assertEqual(config.server.host, "127.0.0.1")
        self.assertEqual(config.server.port, 8001)
