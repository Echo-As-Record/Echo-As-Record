"""只发布当前 Tenon 连接中通过角色、描述与授权上限核验的 App 绑定。"""

import asyncio
import logging
from dataclasses import dataclass, field
from uuid import UUID

from psycopg import Error as DatabaseError
from tenon_sdk import Binding, RpcError

from src.tenon_rpc import Link, Rejected

from ..database import Database
from ..http.errors import NOT_FOUND, ApiError
from .access import (
    DISABLED,
    STALE_APP,
    STALE_POLICY,
    UNAVAILABLE,
    Access,
    admit,
    call_snapshot,
    change_policy,
    policies,
    policy,
)
from .bundles import APP_VERSION, load_bundles
from .description import Application, parse_app
from .models import AccessChange, AppGrant, AppModule, Variant
from .settings import Target, Values

__all__ = ["STALE_POLICY", "AppDirectory", "Entry"]

_LOG = logging.getLogger(__name__)
CACHE_LIMIT = 128 * 1024 * 1024


def _visible(link: Link) -> dict[str, Binding]:
    apps = link.snapshot("eupho.app")
    if link.stopping.is_set() or not apps:
        return {}
    excluded = {"eupho.core.main"}
    for role in ("eupho.processor", "eupho.collector"):
        if view := link.snapshot(role):
            excluded.update(b.provider for b in view.bindings)
    return {
        b.provider: b
        for b in apps.bindings
        if b.provider not in excluded
        and b.provider_version
        and b.version.startswith("3.")
    }


@dataclass
class _Probe:
    binding: Binding
    app: Application | None = None
    attempted: bool = False
    admitting: bool = False
    reserved: int = 0
    waiting: int = 0


@dataclass(frozen=True)
class Entry:
    app: Application
    module: AppModule
    subject: UUID | None
    settings: Values | None = field(default=None, repr=False)

    def require(self, revision: str) -> None:
        if self.app.revision != revision:
            raise ApiError(STALE_APP)
        if not self.module.enabled:
            raise ApiError(DISABLED)


class AppDirectory:
    def __init__(self, db: Database, link: Link | None) -> None:
        self._db = db
        self._link = link
        self._entries: dict[str, _Probe] = {}
        self._wake = asyncio.Event()
        self._started = False

    def _refresh(self) -> None:
        # 每次 refresh 同步摘除，包括两次事件循环调度之间出现又消失的角色冲突。
        if self._link is None:
            return
        visible = _visible(self._link)
        for name, probe in list(self._entries.items()):
            if visible.get(name) != probe.binding:
                del self._entries[name]
        for name, binding in visible.items():
            if name not in self._entries:
                self._entries[name] = _Probe(binding)
        self._wake.set()

    def _current(self, probe: _Probe) -> bool:
        return (
            self._link is not None
            and not self._link.stopping.is_set()
            and self._entries.get(probe.binding.provider) is probe
        )

    def _get(self, name: str) -> Application | None:
        probe = self._entries.get(name)
        return probe.app if probe and self._current(probe) else None

    def contains(self, name: str) -> bool:
        return self._get(name) is not None

    def settings_target(self, name: str) -> Target | None:
        app = self._get(name)
        if not app or app.description.settings is None:
            return None
        return Target(name, "app", app.generation, app.description.settings)

    def current(self, app: Application) -> bool:
        # 每次准入构造新对象。即使同一绑定和指纹在短暂角色冲突后恢复，也不是原运行代。
        return self._get(app.binding.provider) is app

    async def _probe(self, probe: _Probe) -> None:
        from ..processing.consents import check_on_loop

        link = self._link
        if link is None or not self._current(probe):
            return
        binding = probe.binding
        try:
            data = await link.call(
                binding.id,
                "describe",
                {},
                target=("eupho.app", binding.provider, APP_VERSION),
                timeout_ms=5000,
            )
            if not self._current(probe):
                return
            app = parse_app(binding, data)
            size = sum(item.size for item in app.description.frontend.values())
            if size + sum(p.reserved for p in self._entries.values()) > CACHE_LIMIT:
                # 容量被其他在线应用或尚未完成的探测暂占，释放时重新检查。
                probe.waiting = size
                return
            probe.reserved = size
            await load_bundles(link, app)
            if not self._current(probe):
                return
            probe.admitting = True
            await asyncio.to_thread(
                admit, self._db, app, check_on_loop(lambda: self._current(probe))
            )
        except (
            Rejected,
            RpcError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            RecursionError,
            ApiError,
            DatabaseError,
        ) as exc:
            probe.reserved = 0
            if self._current(probe):
                _LOG.warning(
                    "应用 %s 未通过准入 (%s)", binding.provider, type(exc).__name__
                )
            return
        if self._current(probe):
            probe.app = app

    async def run(self) -> None:
        if self._started:
            raise RuntimeError("App discovery already started")
        self._started = True
        link = self._link
        if link is None:
            return
        unsubscribe = link.subscribe(self._refresh)
        stopping = asyncio.create_task(link.stopping.wait())
        update = asyncio.create_task(self._wake.wait())
        jobs: dict[asyncio.Task[None], _Probe] = {}
        try:
            self._refresh()
            while not link.stopping.is_set():
                self._wake.clear()
                for job, probe in list(jobs.items()):
                    if job.done():
                        del jobs[job]
                        if not job.cancelled():
                            job.result()
                    elif not probe.admitting and not self._current(probe):
                        job.cancel()
                free = CACHE_LIMIT - sum(p.reserved for p in self._entries.values())
                for probe in self._entries.values():
                    if len(jobs) >= 8:
                        break
                    if not probe.attempted or (probe.waiting and probe.waiting <= free):
                        free -= probe.waiting
                        probe.waiting = 0
                        probe.attempted = True
                        jobs[asyncio.create_task(self._probe(probe))] = probe
                if update.done():
                    update = asyncio.create_task(self._wake.wait())
                await asyncio.wait(
                    [stopping, update, *jobs], return_when=asyncio.FIRST_COMPLETED
                )
        finally:
            unsubscribe()
            self._entries.clear()
            stopping.cancel()
            update.cancel()
            for job, probe in jobs.items():
                if not probe.admitting:
                    job.cancel()
            await asyncio.gather(stopping, update, *jobs, return_exceptions=True)

    async def available(self, user: int) -> list[AppModule]:
        snapshot = [app for name in sorted(self._entries) if (app := self._get(name))]
        if not snapshot:
            return []
        saved = await asyncio.to_thread(policies, self._db, user)
        return [
            saved.get(app.binding.provider, Access()).project(self._db, user, app)
            for app in snapshot
            if self._get(app.binding.provider) is app
        ]

    async def grants(self, user: int) -> list[AppGrant]:
        saved = await asyncio.to_thread(policies, self._db, user)
        return [
            row.grant(self._db, user, name)
            for name, row in saved.items()
            if row.retained()
        ]

    async def approve(self, user: int, name: str, change: AccessChange) -> AppModule:
        from ..processing.consents import check_on_loop

        app = self._get(name)
        if app is None:
            raise ApiError(UNAVAILABLE)
        saved = await asyncio.to_thread(
            change_policy,
            self._db,
            user,
            name,
            change.base_policy_revision,
            app,
            change,
            check_on_loop(lambda: self._get(name) is app),
        )
        if self._get(name) is not app:
            raise ApiError(STALE_POLICY)
        return saved.project(self._db, user, app)

    async def revoke(self, user: int, name: str, revision: str) -> None:
        await asyncio.to_thread(change_policy, self._db, user, name, revision)

    async def lookup(
        self,
        user: int,
        name: str,
        session: bytes | None = None,
        *,
        with_settings: bool = False,
    ) -> Entry:
        app = self._get(name)
        if app is None:
            raise ApiError(UNAVAILABLE)
        if with_settings and app.description.settings is not None:
            row, settings = await asyncio.to_thread(
                call_snapshot, self._db, user, name, session, app.description.settings
            )
        else:
            row = await asyncio.to_thread(policy, self._db, user, name, session)
            settings = None
        if self._get(name) is not app:
            raise ApiError(UNAVAILABLE)
        return Entry(app, row.project(self._db, user, app), row.subject, settings)

    async def resource(
        self,
        user: int,
        name: str,
        revision: str,
        key: Variant,
        session: bytes | None = None,
    ) -> bytes:
        entry = await self.lookup(user, name, session)
        entry.require(revision)
        data = entry.app.bundles.get(key)
        if data is None:
            raise ApiError(NOT_FOUND)
        return data
