import io
import json
import os
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src.eupho_core.config import load_config
from src.eupho_core.database import InstanceChanged, open_database
from src.eupho_core.server import app, main
from tests.support import new_test_database


class ConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.run_server = self.enterContext(patch("src.eupho_core.server.uvicorn.run"))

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

    def test_reject_abbreviated_options_before_loading_config(self) -> None:
        for argv in (["--conf", "test.toml"], ["--init-a"]):
            with (
                self.subTest(argv=argv),
                patch(
                    "src.eupho_core.server.load_config", side_effect=FileNotFoundError
                ) as load,
                redirect_stderr(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as error:
                    main(argv)
                self.assertEqual(error.exception.code, 2)
                load.assert_not_called()

    def test_admin_preflight_and_instance_change(self) -> None:
        path = self.directory / "instance.toml"
        path.write_text(
            '[storage]\ndsn="dbname=test"\ndirectory="files"\n', encoding="utf-8"
        )
        args = ["--config", str(path), "--init-admin"]
        with (
            patch("src.eupho_core.server.open_database") as connect,
            redirect_stderr(io.StringIO()) as errors,
        ):
            with (
                patch("src.eupho_core.server.sys.stdin.isatty", return_value=False),
                self.assertRaises(SystemExit),
            ):
                main([*args, "--init"])
            connect.assert_not_called()
            with (
                patch("src.eupho_core.server.sys.stdin.isatty", return_value=True),
                patch(
                    "src.eupho_core.server._init_admin",
                    side_effect=InstanceChanged("private-value"),
                ),
                self.assertRaises(SystemExit),
            ):
                main(args)
            self.assertIn("停止操作", errors.getvalue())
            self.assertNotIn("private-value", errors.getvalue())
            self.run_server.assert_not_called()

    def test_combined_init_and_admin_retry(self) -> None:
        socket = os.environ.get("EUPHO_TEST_SOCKET")
        if not socket:
            self.skipTest("用集成测试命令启用独立 PostgreSQL")
        path = self.directory / "instance.toml"
        args = ["--config", str(path)]
        password = "synthetic-only"
        for retry in (False, True):
            with (
                self.subTest(retry=retry),
                patch("src.eupho_core.server.sys.stdin.isatty", return_value=True),
                patch("builtins.input", return_value="owner"),
                patch("src.eupho_core.server.getpass", return_value=password) as prompt,
                redirect_stdout(io.StringIO()) as output,
                redirect_stderr(io.StringIO()) as errors,
            ):
                dsn = new_test_database(Path(socket))
                path.write_text(
                    f'[storage]\ndsn = {json.dumps(dsn)}\ndirectory = "files-{retry}"\n',
                    encoding="utf-8",
                )
                if retry:
                    prompt.side_effect = [password, "mismatch", password, password]
                    with self.assertRaises(SystemExit):
                        main([*args, "--init", "--init-admin"])
                    self.assertIn("仅执行 --init-admin", errors.getvalue())
                    main([*args, "--init-admin"])
                else:
                    main([*args, "--init-admin", "--init"])
                storage = load_config(path).storage
                assert storage is not None
                db = open_database(storage, self.directory)
                self.assertIn(f"实例已初始化：{db.instance_id}", output.getvalue())
                with db.connect() as conn:
                    users = conn.execute(
                        "SELECT username, is_admin FROM users"
                    ).fetchall()
                self.assertEqual(users, [{"username": "owner", "is_admin": True}])
                self.run_server.assert_not_called()

    def test_storage_relative_to_explicit_config(self) -> None:
        socket = os.environ.get("EUPHO_TEST_SOCKET")
        if not socket:
            self.skipTest("用集成测试命令启用独立 PostgreSQL")
        settings = self.directory / "settings"
        settings.mkdir()
        path = settings / "instance.toml"
        dsn = new_test_database(Path(socket))
        path.write_text(
            f'[storage]\ndsn = {json.dumps(dsn)}\ndirectory = "eupho-data"\n',
            encoding="utf-8",
        )
        with chdir(self.directory), redirect_stdout(io.StringIO()):
            main(["--config", "settings/instance.toml", "--init"])
            self.assertTrue((settings / "eupho-data" / ".eupho-instance").is_file())
            self.assertFalse(Path("eupho-data").exists())
            Path("link.toml").symlink_to(path)
            main(["--config", "link.toml"])
        self.run_server.assert_called_once()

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
        for content, expected in (
            ("[server]\nport = ?private-value", "第 2 行，第 8 列"),
            ("[sever]", "顶层：存在未识别的配置项"),
            ("server.prot = 9000", "server：存在未识别的配置项"),
            ('server.host = " "', "server.host：字符串不能为空"),
            ('server.port = "9000"', "server.port：必须是整数"),
            ("server.port = true", "server.port：必须是整数"),
            ("server.port = 0", "server.port：必须大于或等于 1"),
            ("server.port = 65536", "server.port：必须小于或等于 65535"),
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
                self.assertIn(expected, stderr.getvalue())
                self.assertNotIn("private-value", stderr.getvalue())
                self.run_server.assert_not_called()

    def test_config_reports_multiple_errors_without_echoing_input(self) -> None:
        path = self.directory / "bad.toml"
        path.write_text(
            'auth.session_days = 0\nserver.port = "private-value"\n'
            '[storage]\ndsn = "dbname=test password=private-password"\nprivate-key = 42\n',
            encoding="utf-8",
        )
        with redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit):
            main(["--config", str(path)])
        message = stderr.getvalue()
        self.assertIn("auth.session_days：必须大于或等于 1", message)
        self.assertIn("server.port：必须是整数", message)
        self.assertIn("storage.directory：缺少必填配置项", message)
        self.assertIn("storage：存在未识别的配置项", message)
        self.assertNotIn("private-", message)
        self.run_server.assert_not_called()

    def test_config_read_errors(self) -> None:
        for exc, expected in (
            (PermissionError("private-path"), "权限不足"),
            (IsADirectoryError("private-path"), "指向目录"),
            (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "private-data"), "UTF-8"),
            (OSError("private-path"), "无法加载配置文件"),
        ):
            with (
                self.subTest(expected=expected),
                patch("src.eupho_core.server.load_config", side_effect=exc),
                redirect_stderr(io.StringIO()) as stderr,
            ):
                with self.assertRaises(SystemExit):
                    main([])
                self.assertIn(expected, stderr.getvalue())
                self.assertNotIn("private-", stderr.getvalue())
                self.run_server.assert_not_called()

    def test_example_config(self) -> None:
        config = load_config(
            Path(__file__).resolve().parents[1] / "deploy/config.example.toml"
        )
        self.assertEqual(config.server.host, "127.0.0.1")
        self.assertEqual(config.server.port, 8001)
