"""增量水位与单实例锁（放在 Ear 私有文件卷里，不新增任何数据库或服务）。

水位只是性能优化：丢了或损坏就退回全量导出，而全量导出对 ① 是幂等的（确定性 id、修订探测）。
文件原子替换；独占 flock 防止两个适配器同时读同一个来源、同时推进水位。
"""

from __future__ import annotations

import fcntl
import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from librechat_adapter.volume import SUBDIR, VolumeError, _check_dir, fsync_dir

STATE_DIR = "state"
_DIGEST = re.compile(r"[0-9a-f]{64}")


class RoutingMismatch(VolumeError):
    """The durable route is missing, changed or unreadable."""


class AlreadyRunning(Exception):
    """另一个适配器进程正在处理同一个 LibreChat 实例。"""


@dataclass(frozen=True, slots=True)
class State:
    watermark: datetime | None = None
    last_full_at: datetime | None = None
    snapshot_started_at: datetime | None = None
    snapshot_id: str | None = None


def _parse(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.endswith("Z"):
        return None
    try:
        return datetime.fromisoformat(value).astimezone(UTC)
    except ValueError:
        return None


def _format(value: datetime | None) -> str | None:
    return (
        None if value is None else value.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )


class RunState:
    def __init__(self, root: Path, device: str, *, dir_mode: int = 0o750) -> None:
        self.directory = root / SUBDIR / STATE_DIR
        _check_dir(root / SUBDIR, dir_mode)
        _check_dir(self.directory, 0o700)
        self.path = self.directory / f"{device}.json"
        self.lock_path = self.directory / f"{device}.lock"
        self.route_path = self.directory / f"{device}.material-route"

    @contextmanager
    def lock(self) -> Iterator[None]:
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise AlreadyRunning from None
            yield
        finally:
            os.close(fd)

    def check_route(
        self, root: Path | None, target: str | None = None, *, bind: bool = False
    ) -> None:
        """Under the source lock; pin once, never silently fall back to direct processing."""
        expected = None
        if root is not None:
            # Guard against an unmounted/replaced directory silently receiving a new Inbox.
            info = root.stat()
            expected = {
                "root": str(root),
                "target": target,
                "directory": [info.st_dev, info.st_ino],
            }
        try:
            actual = json.loads(self.route_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            # Do not treat a broken symlink as a missing binding.
            if self.route_path.is_symlink():
                raise RoutingMismatch("持久导出路由不可用") from None
            if expected is not None and bind:
                self.save(self.load(), durable=True)
                self._save(self.route_path, expected, durable=True)
        except (OSError, ValueError):
            raise RoutingMismatch("持久导出路由不可用") from None
        else:
            if expected is None or actual != expected:
                raise RoutingMismatch("必须使用该设备已绑定的持久导出路由")
            if bind:
                # An earlier attempt may have failed after rename but before directory fsync.
                self._sync_state_path(self.route_path)

    def load(self, *, strict: bool = False) -> State:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != 1:
                raise ValueError
            watermark = _parse(data.get("watermark"))
            last_full = _parse(data.get("last_full_at"))
            started = _parse(data.get("snapshot_started_at"))
            snapshot_id = data.get("snapshot_id")
            if strict and (
                (data.get("watermark") is not None and watermark is None)
                or (data.get("last_full_at") is not None and last_full is None)
                or (data.get("snapshot_started_at") is not None and started is None)
                or (started is None) != (snapshot_id is None)
                or (
                    snapshot_id is not None
                    and (not isinstance(snapshot_id, str) or _DIGEST.fullmatch(snapshot_id) is None)
                )
                or (started is not None and (watermark is None or watermark > started))
            ):
                raise ValueError
        except (OSError, ValueError):
            if strict:
                raise RoutingMismatch("持久导出的水位或进度不可用") from None
            return State()
        return State(watermark, last_full, started, snapshot_id)

    def save(self, state: State, *, durable: bool = False) -> None:
        data: dict[str, Any] = {
            "version": 1,
            "watermark": _format(state.watermark),
            "last_full_at": _format(state.last_full_at),
        }
        if state.snapshot_started_at is not None:
            data["snapshot_started_at"] = state.snapshot_started_at.isoformat().replace(
                "+00:00", "Z"
            )
            data["snapshot_id"] = state.snapshot_id
        self._save(self.path, data, durable=durable)

    @staticmethod
    def _save(path: Path, data: dict[str, Any], *, durable: bool) -> None:
        body = json.dumps(data).encode("utf-8")
        temp = path.with_suffix(path.suffix + ".tmp")
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as staged:
                staged.write(body)
                staged.flush()
                os.fsync(staged.fileno())
            os.replace(temp, path)
            if durable:
                RunState._sync_state_path(path)
        except OSError:
            raise VolumeError("无法写入水位或路由文件") from None

    @staticmethod
    def _sync_state_path(path: Path) -> None:
        # Also make the newly-created state directories durable before inbox acceptance.
        for directory in (path.parent, path.parent.parent, path.parent.parent.parent):
            fsync_dir(directory)
