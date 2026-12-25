from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from tools.check_docs import check


class DocsTests(TestCase):
    def test_links_and_examples(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            index, target = root / "index.md", root / "术语 表.md"
            target.write_text("# 语音：时钟\n## UTC\n## UTC\n", encoding="utf-8")
            index.write_text(
                "# Directory\n[here](#directory) [中文](<术语 表.md#语音时钟>)\n"
                "[duplicate](术语%20表.md#utc-1) [site](https://example.org)\n"
                '```json\n{"text":"[example](missing)"}\n```\n',
                encoding="utf-8",
            )
            self.assertEqual(check(root, {index, target}), [])

    def test_errors_point_to_source_and_skip_untracked_files(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            index = root / "index.md"
            (root / "private.md").touch()
            index.write_text(
                "[not tracked](private.md)\n[missing](#unknown)\n"
                "[outside](../)\n```json\n{\n```\n~~~\n",
                encoding="utf-8",
            )
            problems = check(root, {index})
            self.assertEqual(len(problems), 5)
            for line in range(1, 5):
                self.assertTrue(any(f"index.md:{line}:" in msg for msg in problems))

    def test_guide_cycle_needs_a_path_from_home(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "docs").mkdir()
            home = root / "README.md"
            how = root / "docs/how.md"
            why = root / "docs/why.md"
            home.write_text("# Start\n```text\n[not a link](docs/how.md)\n```\n")
            how.write_text("[why](why.md)")
            why.write_text("[how](how.md)")
            files = {home, how, why}
            errors = check(root, files)
            self.assertEqual(len(errors), 2)
            self.assertTrue(all("not reachable" in error for error in errors))
            home.write_text("[guide](docs/how.md)")
            self.assertEqual(check(root, files), [])
