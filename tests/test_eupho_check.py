"""静态检查不启动包；动态验收不能跳过审批或猜测目标。"""

import argparse
import sys
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from tools import eupho_check as check

FINGERPRINT = "sha256-v1:" + "a" * 64
SAMPLE = Path(__file__).parent / "fixtures/sample"


class ModuleCheckerTests(TestCase):
    def test_static_is_inspect_only_and_mismatch_fails_before_runtime(self) -> None:
        for kind, args in (("package", []), ("processor", ["--approve", "wrong"])):
            with (
                self.subTest(kind=kind),
                patch.object(
                    sys,
                    "argv",
                    [
                        "eupho-check",
                        kind,
                        str(SAMPLE),
                        "--tenon",
                        sys.executable,
                        *args,
                    ],
                ),
                patch("tools.eupho_check.os.getuid", return_value=1000),
                patch("subprocess.run") as init,
                patch(
                    "tools.eupho_check.subprocess.check_output",
                    return_value=f"fingerprint={FINGERPRINT}\n",
                ) as inspect,
                patch.object(check, "initialize") as database,
                patch.object(check, "exercise") as run,
                patch("builtins.print"),
            ):
                if kind == "package":
                    check.main()
                else:
                    with self.assertRaises(ValueError):
                        check.main()
                init.assert_called_once()
                self.assertEqual(
                    init.call_args.args[0], [*inspect.call_args.args[0][:-2], "init"]
                )
                inspect.assert_called_once()
                self.assertEqual(
                    inspect.call_args.args[0][-2:], ["inspect", str(SAMPLE.resolve())]
                )
                database.assert_not_called()
                run.assert_not_called()

    def test_role_and_compatibility(self) -> None:
        for provides in (
            {"example.app": ["2.0"]},
            {"eupho.app": ["2.0"]},
            {"eupho.app": ["3.0"]},
            {"example.processor": ["2.0"]},
            {"eupho.processor": ["1.0"]},
            {"eupho.app": ["2.0"], "eupho.processor": ["2.0"]},
            {"eupho.processor": ["2.0"]},
            {"eupho.collector": ["1.0"]},
        ):
            with self.subTest(provides=provides), self.assertRaises(ValueError):
                check.targets(
                    {
                        "package": {"namespace": "lab", "id": "test"},
                        "modules": [{"id": "main", "provides": provides}],
                    }
                )

    def test_processor_requires_pipe_and_supported_task_context(self) -> None:
        for minimum in ("4.0", "4.1"):
            (target,) = check.targets(
                {
                    "package": {"namespace": "lab", "id": "test"},
                    "modules": [
                        {
                            "id": "main",
                            "pipe": True,
                            "provides": {"eupho.processor": ["2.0"]},
                            "requires": [
                                {"service": "eupho.task_context", "version": minimum}
                            ],
                        }
                    ],
                }
            )
            self.assertEqual(target.context, "eupho.task_context")
        for pipe, version in ((False, "4.0"), (True, "3.0"), (True, "4.2")):
            with (
                self.subTest(pipe=pipe, version=version),
                self.assertRaises(ValueError),
            ):
                check.targets(
                    {
                        "package": {"namespace": "lab", "id": "test"},
                        "modules": [
                            {
                                "id": "main",
                                "provides": {"eupho.processor": ["2.0"]},
                                "pipe": pipe,
                                "requires": [
                                    {
                                        "service": "eupho.task_context",
                                        "version": version,
                                    }
                                ],
                            }
                        ],
                    }
                )

    def test_app_context_minimum(self) -> None:
        dependency = {"service": "eupho.context", "version": "3.0"}
        manifest = {
            "package": {"namespace": "lab", "id": "test"},
            "modules": [
                {
                    "id": "main",
                    "pipe": True,
                    "provides": {"eupho.app": ["3.0"]},
                    "requires": [dependency],
                }
            ],
        }
        for minimum in ("3.0", "3.1", "3.2", "3.3"):
            dependency["version"] = minimum
            (target,) = check.targets(manifest)
            self.assertEqual(target.context, "eupho.context")
        for minimum in ("2.0", "3.4"):
            dependency["version"] = minimum
            with self.subTest(minimum=minimum), self.assertRaises(ValueError):
                check.targets(manifest)

    def test_source_startup_budget_is_per_module(self) -> None:
        app = {"pipe": True, "provides": {"eupho.app": ["3.0"]}}
        first, second = check.targets(
            {
                "package": {"namespace": "lab", "id": "test"},
                "modules": [
                    app | {"id": "one", "startup_timeout_ms": 300_000},
                    app | {"id": "two"},
                ],
            }
        )
        self.assertEqual(first.startup_timeout_ms, 300_000)
        self.assertEqual(second.startup_timeout_ms, 30_000)

    def test_multi_module_requires_unique_target(self) -> None:
        modules = [
            check.Target("lab.test.one", "app", None),
            check.Target("lab.test.two", "app", "eupho.context"),
        ]
        opts = argparse.Namespace(approve=FINGERPRINT, mode="app", module=None)
        with self.assertRaises(ValueError):
            check.selected(opts, FINGERPRINT, modules)
        opts.module = "lab.test.two"
        self.assertEqual(check.selected(opts, FINGERPRINT, modules), modules[1])
