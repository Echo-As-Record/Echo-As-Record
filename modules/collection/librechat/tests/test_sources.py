"""Read-only LibreChat file and command transports."""

import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from ear_collect_librechat.sources import (
    CommandSource,
    ExportRequest,
    FileSource,
    SourceUnavailable,
)
from ear_collect_librechat.wire import ProtocolError

_LINES = [
    '{"t":"header","format":"ear-librechat-export/1"}\n',
    '{"t":"end","complete":true}\n',
]


def _script(tmp_path: Path, body: str) -> list[str]:
    path = tmp_path / "exporter.py"
    path.write_text(body, encoding="utf-8")
    return [sys.executable, str(path)]


def test_file_source_reads_lines_and_bounds_their_length(tmp_path: Path) -> None:
    path = tmp_path / "export.ndjson"
    path.write_text("".join(_LINES), encoding="utf-8")
    with FileSource(path, max_line_bytes=10_000).open(ExportRequest("full")) as lines:
        assert list(lines) == _LINES
    with (
        FileSource(path, max_line_bytes=20).open(ExportRequest("full")) as lines,
        pytest.raises(ProtocolError),
    ):
        list(lines)
    with (
        pytest.raises(SourceUnavailable),
        FileSource(tmp_path / "missing", max_line_bytes=10).open(ExportRequest("full")),
    ):
        pass


def test_command_source_passes_the_request_on_stdin_and_a_minimal_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EAR_LIBRECHAT_STORAGE_TOKEN", "super-secret-token")
    monkeypatch.setenv("SSH_AUTH_SOCK", str(tmp_path / "agent.sock"))
    record = tmp_path / "seen.txt"
    argv = _script(
        tmp_path,
        "import os, sys\n"
        f"open({str(record)!r}, 'w').write("
        "sys.stdin.read() + '\\n' + ','.join(sorted(os.environ)))\n"
        f"sys.stdout.write({''.join(_LINES)!r})\n",
    )
    source = CommandSource(argv, max_line_bytes=100_000)
    since = datetime(2026, 11, 2, 11, 0, 0, 123000, tzinfo=UTC)
    with source.open(ExportRequest("incremental", since)) as lines:
        assert list(lines) == _LINES
    request, env_names = record.read_text().split("\n")
    assert '"since": "2026-11-02T11:00:00.123Z"' in request
    assert '"mode": "incremental"' in request
    assert "EAR_LIBRECHAT_STORAGE_TOKEN" not in env_names
    assert "SSH_AUTH_SOCK" in env_names


def test_command_source_failures_are_sanitised_and_retryable(tmp_path: Path) -> None:
    unreachable = CommandSource(["/nonexistent/exporter"], max_line_bytes=100)
    with pytest.raises(SourceUnavailable), unreachable.open(ExportRequest("full")):
        pass
    failing = _script(
        tmp_path,
        f"import sys\nsys.stdout.write({''.join(_LINES)!r})\n"
        "sys.stderr.write('boom')\nsys.exit(7)\n",
    )
    source = CommandSource(failing, max_line_bytes=100_000)
    with pytest.raises(SourceUnavailable), source.open(ExportRequest("full")) as lines:
        assert list(lines) == _LINES
    assert source.returncode == 7 and source.stderr_tail == b"boom"


def test_command_source_rejects_empty_argv() -> None:
    with pytest.raises(ValueError):
        CommandSource([], max_line_bytes=10)
    with pytest.raises(ValueError):
        CommandSource(["ssh", ""], max_line_bytes=10)
