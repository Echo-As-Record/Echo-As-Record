"""Route one ordinary account per independently deployed Storage."""

from __future__ import annotations

import hashlib
import hmac
import re
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Literal, Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from starlette.concurrency import run_in_threadpool
from starlette.responses import RedirectResponse
from starlette.routing import Router
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ear_api.account_directory import AccountDirectory, AccountRecord
from ear_api.account_model_settings import ACCOUNT_MODEL, AccountModelSettings, approved_base
from ear_api.account_module_controls import MODULE_CONTROLS, STOCK_MODULES, AccountModuleControls
from ear_api.app import create_app
from ear_api.boundary import USER_MODULES, Boundary, failure, response
from ear_api.config import LOOPBACK_HOSTS, Settings
from ear_api.dynamic_accounts import UNAVAILABLE as LANE_UNAVAILABLE
from ear_api.dynamic_accounts import DynamicAccounts, DynamicBinding, endpoint
from ear_api.interaction_paths import (
    InteractionPaths,
    require_disjoint_settings,
    require_disjoint_spools,
    require_private_settings_root,
)
from ear_api.location_upload import CONFIRM, LOCATION_UPLOADS
from ear_api.managed_accounts_http import ACCOUNT_RUNTIME, ME, ManagedAccountsHTTP
from ear_api.module_manifests import InstalledCatalog, discover_installed_modules
from ear_api.module_web_paths import ASSET_BASENAME, MODULE_ID
from ear_api.module_worker import (
    WORKER_PATHS,
    InteractionWorker,
    validate_worker_provisioning,
    worker_endpoint,
)
from ear_api.storage_socket import StorageSocketRoot
from ear_api.upstream import GatewayError, Upstream
from ear_api.user_modules import UserModules


class ManagedServerSettings(BaseModel):
    """Presentation only; never a static data account or an authentication binding."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    public_origin: str = Field(strict=True)
    static_dir: Path | None = Path(__file__).with_name("static")

    @model_validator(mode="after")
    def valid_origin(self) -> Self:
        try:
            address = self.public_origin
            url = httpx.URL(address)
            if (
                any(char in "?#" or ord(char) <= 32 or ord(char) == 127 for char in address)
                or url.scheme not in {"http", "https"}
                or not url.host
                or url.userinfo
                or url.raw_path != b"/"
            ):
                raise ValueError
        except (httpx.InvalidURL, ValueError):
            raise ValueError("invalid configured server origin") from None
        return self

    def presentation(self) -> Settings:
        # Same unreachable Storage sentinel as the existing neutral public app.
        # No fake account/token: this object is never added to accounts/registry.
        return Settings.model_construct(
            storage_url="http://127.0.0.1:1",
            bindings=(),
            public_origin=self.public_origin,
            static_dir=self.static_dir,
        )


class MultiuserSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    mode: Literal["preview", "production"] = "preview"
    accounts: tuple[Settings, ...] = Field(max_length=8)
    managed_accounts_only: bool = Field(default=False, strict=True)
    server: ManagedServerSettings | None = None
    account_directory_file: Path | None = Field(default=None, repr=False)
    managed_runtime_directory: Path | None = Field(default=None, repr=False)
    managed_runtime_resources_directory: Path | None = Field(default=None, repr=False)
    managed_storage_socket_directory: Path | None = Field(default=None, repr=False)
    account_module_settings_directory: Path | None = None
    account_model_profile_files: dict[str, Path] | None = Field(default=None, repr=False)
    approved_model_base_urls: tuple[str, ...] = Field(default=(), max_length=32, repr=False)
    interaction_catalog_directory: Path | None = None
    interaction_roots: dict[str, Path] | None = Field(default=None, repr=False)
    interaction_workers: tuple[InteractionWorker, ...] = Field(default=(), repr=False)

    @model_validator(mode="after")
    def isolated_accounts(self) -> Self:
        production = self.mode == "production"
        if self.managed_accounts_only:
            if (
                not production
                or self.accounts
                or self.server is None
                or self.account_directory_file is None
                or self.managed_runtime_directory is None
                or self.managed_runtime_resources_directory is None
                or self.account_module_settings_directory is None
                or not self.approved_model_base_urls
                or self.account_model_profile_files is not None
            ):
                raise ValueError("managed-only requires empty accounts, server and full runtime")
        elif len(self.accounts) < 2 or self.server is not None:
            raise ValueError(
                "static multiuser requires at least two accounts and no server override"
            )
        first = self.presentation_settings()
        if first.public_origin is None:
            raise ValueError("explicit multiuser origin required")
        origin = httpx.URL(first.public_origin)
        canonical_origin = f"{origin.scheme}://{origin.netloc.decode('ascii')}"
        if first.public_origin.rstrip("/") != canonical_origin or (
            (production or origin.scheme == "http") and origin.host not in LOOPBACK_HOSTS
        ):
            raise ValueError(
                "production requires a canonical loopback origin; preview allows HTTPS"
            )
        if production and (
            self.interaction_catalog_directory is not None
            or self.interaction_roots is not None
            or self.interaction_workers
        ):
            raise ValueError("production does not enable interaction modules")

        module_root = self.account_module_settings_directory
        profiles = self.account_model_profile_files
        approved = self.approved_model_base_urls
        directory_file = self.account_directory_file
        runtime_root = self.managed_runtime_directory
        resources_root = self.managed_runtime_resources_directory
        storage_sockets = self.managed_storage_socket_directory
        if not production and (
            module_root is not None
            or profiles is not None
            or approved
            or directory_file is not None
            or runtime_root is not None
            or resources_root is not None
        ):
            raise ValueError("account settings require production mode")
        if (runtime_root is None) != (resources_root is None) or (
            runtime_root is not None and directory_file is None
        ):
            raise ValueError(
                "managed runtime requires its directory, resources and account directory"
            )
        if runtime_root is not None and module_root is None:
            raise ValueError("managed runtime requires account module controls")
        if storage_sockets is not None and (not production or runtime_root is None):
            raise ValueError("Storage sockets require a production managed runtime")
        if (profiles is not None or runtime_root is not None) != bool(approved) or profiles == {}:
            raise ValueError("account model profiles require approved base URLs")
        if approved and len({approved_base(url) for url in approved}) != len(approved):
            raise ValueError("duplicate approved model base URL")

        ordinary_subjects: set[str] = set()
        subjects, credentials, endpoints = set(), set(), set()
        spools, setting_dirs, setting_files = [], [], []
        admins = 0
        for account in self.accounts:
            if (
                account.public_origin != first.public_origin
                or account.static_dir != first.static_dir
                or account.test_no_auth
                or account.execution_action_v2
                or account.execution_journal is not None
                or account.external_modules_directory is not None
                or account.external_modules_runtime_directory is not None
            ):
                raise ValueError("unsupported multiuser account configuration")
            users = [b for b in account.bindings if b.role == "user"]
            lane_admins = len(account.bindings) - len(users)
            if len(users) != 1 or (not production and lane_admins):
                raise ValueError("exactly one ordinary binding required per lane")
            ordinary_subjects.add(users[0].subject)
            admins += lane_admins
            files = [
                p
                for p in (account.model_settings_file, account.module_settings_file)
                if p is not None
            ]
            broker = account.module_center_directory
            gps = account.location_upload_storage_token
            if not production and (files or broker is not None or gps is not None):
                raise ValueError("unsupported multiuser account configuration")
            if production and files and not lane_admins:
                raise ValueError("private settings require an operator in the same lane")
            setting_files.extend(files)
            if broker is not None:
                setting_dirs.append(broker)
            for binding in account.bindings:
                if binding.token is None or binding.subject in subjects:
                    raise ValueError("distinct authenticated account bindings required")
                subjects.add(binding.subject)
                for token in (binding.token, binding.storage_token):
                    credential = token.get_secret_value()
                    if credential in credentials:
                        raise ValueError("aliased multiuser credentials")
                    credentials.add(credential)
            if gps is not None:
                credential = gps.get_secret_value()
                if credential in credentials:
                    raise ValueError("aliased multiuser credentials")
                credentials.add(credential)
            listener = endpoint(account.storage_url)
            if listener in endpoints:
                raise ValueError("distinct Storage endpoints required")
            endpoints.add(listener)
            if account.recording_intake_root is not None:
                spools.append(account.recording_intake_root)
        if production and admins > 1:
            raise ValueError("at most one operator binding is allowed")
        try:
            require_disjoint_spools(spools, first.static_dir)
        except (OSError, RuntimeError):
            raise ValueError("unsafe multiuser spool topology") from None
        if profiles is not None and profiles.keys() - ordinary_subjects:
            raise ValueError("model profiles require ordinary account subjects")
        if production:
            try:
                if module_root is not None:
                    require_private_settings_root(module_root)
                    setting_dirs.append(module_root)
                for path in (profiles or {}).values():
                    if not path.name or path.resolve() != path or path.is_symlink():
                        raise ValueError("canonical model profile path required")
                    # Mount each account's parent, not the profile inode: atomic
                    # replacement is visible to the separately composed gateway.
                    require_private_settings_root(path.parent)
                    setting_dirs.append(path.parent)
                if directory_file is not None:
                    if not directory_file.name or directory_file.resolve() != directory_file:
                        raise ValueError("canonical account directory file required")
                    # The store uses a sibling marker, temporary files and a parent lock.
                    require_private_settings_root(directory_file.parent)
                    setting_dirs.append(directory_file.parent)
                for root in (runtime_root, resources_root):
                    if root is not None:
                        require_private_settings_root(root)
                        setting_dirs.append(root)
                if storage_sockets is not None:
                    StorageSocketRoot(storage_sockets)
                    setting_dirs.append(storage_sockets)
                require_disjoint_settings(spools, first.static_dir, setting_dirs, setting_files)
            except (OSError, RuntimeError, ValueError):
                raise ValueError("unsafe production settings topology") from None
        for worker in self.interaction_workers:
            if worker.subject not in subjects:
                raise ValueError("worker requires a configured account subject")
            credential = worker.token.get_secret_value()
            if credential in credentials:
                raise ValueError("aliased multiuser credentials")
            credentials.add(credential)
        if self.interaction_paths() is None and self.interaction_workers:
            raise ValueError("workers require interaction catalog and roots")
        return self

    def presentation_settings(self) -> Settings:
        if self.accounts:
            return self.accounts[0]
        if not self.managed_accounts_only or self.server is None:
            raise ValueError("empty accounts require an explicit managed server")
        return self.server.presentation()

    def load_interaction_catalog(
        self, *, paths: InteractionPaths | None = None
    ) -> InstalledCatalog | None:
        directory = self.interaction_catalog_directory
        if directory is None:
            return None
        catalog = discover_installed_modules(external_dir=directory)
        if self.interaction_workers:
            paths = self.interaction_paths() if paths is None else paths
            assert paths is not None  # Worker config requires catalog and roots.
            validate_worker_provisioning(catalog, paths, self.interaction_workers)
        return catalog

    def interaction_paths(self) -> InteractionPaths | None:
        catalog = self.interaction_catalog_directory
        roots = self.interaction_roots
        if catalog is None and roots is None:
            return None
        if catalog is None or roots is None:
            raise ValueError("interaction catalog and roots are required together")
        if roots.keys() != {account.bindings[0].subject for account in self.accounts}:
            raise ValueError("interaction roots must exactly match the configured subjects")
        try:
            return InteractionPaths(
                catalog,
                roots,
                [
                    account.recording_intake_root.resolve()
                    for account in self.accounts
                    if account.recording_intake_root is not None
                ],
            )
        except (OSError, ValueError, RuntimeError):
            raise ValueError("unsafe multiuser interaction directory layout") from None


# Only audited presentation endpoints can use the shared app. In particular, a
# '/v1/' prefix is never sufficient to make a route public.
_PERSONAL_PRESENTATION = {"/v1/session", "/v1/settings/navigation", "/v1/web-views"}
_PUBLIC_GET = {"/", "/health/live", "/v1/settings/navigation", "/v1/web-views"}
_STATIC = re.compile(r"/(?:results|workspace|settings|model-settings)/(?:[A-Za-z0-9_.-]+)?")
_INTERACTION = re.compile(rf"{USER_MODULES}(?:/[^/]+(?:/settings|/jobs(?:/[^/]+)?)?)?")
_MODULE_ASSET = re.compile(rf"/results/module-assets/{MODULE_ID}/{ASSET_BASENAME}")
# Only existing ordinary business routes (no action or management surfaces).
_PRIVATE = re.compile(
    r"/(?:health/ready|v1/(?:me|evidence(?:/search)?|persons|timeline|"
    r"week-coverage|source-timeline|recording-intervals|source-evidence/[^/]+|"
    r"records/[^/]+(?:/[^/]+(?:/history)?)?|feedback(?:/[^/]+/status)?|"
    r"previews/(?:reextract|person/[^/]+)|recording-uploads(?:/[^/]+(?:/result)?)?))"
)
# Separate read/write tables for the first production gate. Plugin management
# is read-only here: registration, permission changes and credential issue stay closed.
_PRODUCTION_ADMIN_GET = re.compile(
    r"/v1/(?:plugins|module-center|settings/(?:model|modules(?:/[^/]+)?)|"
    r"management/(?:results(?:/[^/]+)?|history/jobs/[^/]+))"
)
_PRODUCTION_ADMIN_PUT = re.compile(r"/v1/(?:module-center/[^/]+|settings/(?:model|modules/[^/]+))")
_CLOSED_MANAGEMENT_POST = re.compile(r"/v1/management/(?:requests|credentials/[^/]+/claim)")
_PRODUCTION_USER_GET = re.compile(
    r"/(?:health/ready|v1/(?:evidence(?:/search)?|persons|timeline|week-coverage|"
    r"source-timeline|recording-intervals|source-evidence/[^/]+|"
    r"records/[^/]+(?:/[^/]+(?:/history)?)?|feedback/[^/]+/status|previews/person/[^/]+|"
    r"recording-uploads(?:/[^/]+(?:/result)?)?))"
    rf"|{LOCATION_UPLOADS}(?:/[^/]+)?"
)
_PRODUCTION_USER_POST = frozenset(
    {
        "/v1/feedback",
        "/v1/previews/reextract",
        "/v1/recording-uploads",
        LOCATION_UPLOADS,
        LOCATION_UPLOADS + "/preview",
    }
)
_PRODUCTION_PLUGINS_PAGE = re.compile(r"/plugins/(?:[A-Za-z0-9_.-]+)?")
_ACCOUNT_MODULE = re.compile(rf"{MODULE_CONTROLS}/({MODULE_ID})")
_SYSTEM_CONTROLS = "/v1/settings/system/module-controls"
_SYSTEM_MODULE = re.compile(rf"{_SYSTEM_CONTROLS}/({MODULE_ID})")
_SYSTEM_MODEL = "/v1/settings/system/model"
_GLOBAL_MODEL = "/v1/settings/model"
# Drop cookies, proxy identity/routing headers, and anything not needed by the
# existing gateway. Normalize names without collapsing duplicate Authorization.
_REQUEST_HEADERS = {
    b"authorization",
    b"content-encoding",
    b"content-length",
    b"content-type",
    b"host",
    b"if-modified-since",
    b"if-none-match",
    b"origin",
    b"sec-fetch-site",
    b"transfer-encoding",
    b"x-recording-started-at",
}


def _production_user_route(method: str, path: str, *, profiles: bool) -> bool:
    return (
        (method == "GET" and _PRODUCTION_USER_GET.fullmatch(path) is not None)
        or (method == "POST" and path in _PRODUCTION_USER_POST)
        or (profiles and path == ACCOUNT_MODEL and method in {"GET", "PUT"})
    )


def _production_control_route(method: str, path: str) -> bool:
    return (method == "GET" and path == MODULE_CONTROLS) or (
        method in {"GET", "PUT"} and _ACCOUNT_MODULE.fullmatch(path) is not None
    )


def _system_alias(method: str, path: str) -> str | None:
    if method in {"GET", "PUT"}:
        if path == _SYSTEM_MODEL:
            return _GLOBAL_MODEL
        if method == "GET" and path == _SYSTEM_CONTROLS:
            return MODULE_CONTROLS
        if match := _SYSTEM_MODULE.fullmatch(path):
            return f"{MODULE_CONTROLS}/{match[1]}"
    return None


@dataclass(frozen=True)
class _InternalRoute:
    app: ASGIApp
    token: SecretStr

    async def dispatch(
        self, scope: Scope, receive: Receive, send: Send, *, path: str | None = None
    ) -> None:
        headers = [(k, v) for k, v in scope["headers"] if k != b"authorization"]
        authorization = b"Bearer " + self.token.get_secret_value().encode("ascii")
        target = {**scope, "headers": [*headers, (b"authorization", authorization)]}
        if path is not None:
            target.update(path=path, raw_path=path.encode("ascii"))
        await self.app(target, receive, send)


class _ManagedWithRuntime(ManagedAccountsHTTP):
    def __init__(
        self,
        file: Path,
        settings: Settings,
        internal_digests: tuple[bytes, ...],
        *,
        prebound_personal_subjects: frozenset[str],
        runtime: DynamicAccounts,
    ) -> None:
        super().__init__(
            file,
            settings,
            internal_digests,
            prebound_personal_subjects=prebound_personal_subjects,
            runtime_enabled=True,
        )
        self._runtime_registry = runtime

    async def authenticate(self, bearer: SecretStr) -> AccountRecord:
        if super()._internal(bearer):
            raise GatewayError(401, "unauthenticated")
        # Full deny-set, including pending or never-requested lanes. A broken
        # registry snapshot cannot be treated as an empty deny-set.
        await run_in_threadpool(self._runtime_registry.view)
        return await super().authenticate(bearer)

    def _internal(self, credential: SecretStr) -> bool:
        # Applies to both admission and the one-time credential issuance guard.
        return super()._internal(credential) or self._runtime_registry.denied(credential)


@dataclass(frozen=True)
class _CachedLane:
    binding: DynamicBinding
    resources: tuple[tuple[int, int, int], ...]
    route: _InternalRoute


class _RuntimeApps:
    def __init__(
        self,
        registry: DynamicAccounts,
        directory: AccountDirectory,
        packaged: InstalledCatalog,
        module_root: Path,
        approved: tuple[str, ...],
        storage_sockets: StorageSocketRoot | None,
    ) -> None:
        self._registry = registry
        self._directory = directory
        self._packaged = packaged
        self._module_root = module_root
        self._approved = approved
        self._storage_sockets = storage_sockets
        self._lock = Lock()
        self._cache: dict[str, _CachedLane] = {}

    def _check_ready(self, subject: str) -> None:
        if self._directory.runtime_status(subject) != ("active", "ready"):
            raise GatewayError(503, LANE_UNAVAILABLE)

    def load(self, subject: str, bearer: SecretStr) -> _InternalRoute:
        # This is called off the event loop. Serialize construction and keep one
        # app (including its recording admission lock) per immutable assignment.
        with self._lock:
            try:
                self._check_ready(subject)
                # Publication may have changed while auth or another app build
                # was in flight. Never use the earlier authentication snapshot
                # to dispatch into a withdrawn or newly conflicting lane.
                binding = self._registry.view().lanes.get(subject)
                if binding is None:
                    raise GatewayError(503, LANE_UNAVAILABLE)
                if self._registry.denied(bearer):
                    raise GatewayError(401, "unauthenticated")
                cached = self._cache.get(subject)
                resources = self._registry.validate_resources(subject, binding, cold=cached is None)
                if cached is None:
                    self._registry.claim(subject, binding)
                    settings = binding.document.account
                    token = settings.bindings[0].token
                    assert token is not None
                    # create_app's lifespan only owns a journal when explicitly
                    # configured (forbidden here). Upstream/Spool open and close
                    # clients/descriptors per operation, not on app startup.
                    upstream = None
                    if self._storage_sockets is not None:
                        factory = self._storage_sockets.lane(subject, settings.storage_url)
                        upstream = Upstream(settings, transport_factory=factory)
                    app = create_app(
                        settings,
                        upstream=upstream,
                        installed_catalog=self._packaged,
                        production_multiuser=True,
                        account_controls=AccountModuleControls(
                            self._module_root, subject, self._packaged
                        ),
                        account_model=AccountModelSettings(
                            binding.document.model_profile_file, self._approved
                        ),
                    )
                    cached = _CachedLane(binding, resources, _InternalRoute(app, token))
                    self._cache[subject] = cached
                if cached.binding != binding or cached.resources != resources:
                    raise GatewayError(503, LANE_UNAVAILABLE)
                self._check_ready(subject)
                # A disable/reenable during a load cannot revive the old login.
                if self._directory.authenticate(bearer).subject != subject:
                    raise GatewayError(401, "unauthenticated")
                return cached.route
            except GatewayError as exc:
                if exc.status == 401:
                    raise
                raise GatewayError(503, LANE_UNAVAILABLE) from None
            except (OSError, RuntimeError, ValueError):
                raise GatewayError(503, LANE_UNAVAILABLE) from None

    def close(self) -> None:
        with self._lock:
            self._cache.clear()


async def _multiuser_session(
    scope: Scope,
    receive: Receive,
    send: Send,
    *,
    marker: str,
    managed_accounts: bool,
    runtime_enabled: bool,
) -> None:
    if scope["query_string"] or scope["ear_api.body"]:
        raise GatewayError(422, "invalid_input")
    capabilities = {"test_no_auth": False, marker: True}
    if managed_accounts:
        capabilities["managed_accounts"] = True
    if runtime_enabled:
        capabilities["managed_account_runtime"] = True
    await response(capabilities)(scope, receive, send)


async def _recording_entry(scope: Scope, receive: Receive, send: Send) -> None:
    # A new page cannot inherit a credential from the results shell's JS memory.
    await RedirectResponse("/results/?view=module&item=recording", status_code=307)(
        scope, receive, send
    )


def create_multiuser_app(settings: MultiuserSettings) -> ASGIApp:
    production = settings.mode == "production"
    module_root = settings.account_module_settings_directory
    profile_files = settings.account_model_profile_files or {}
    paths = settings.interaction_paths()
    user_modules = None
    workers: list[tuple[bytes, ASGIApp]] = []
    packaged: InstalledCatalog | None = None
    if paths is not None:
        catalog = settings.load_interaction_catalog(paths=paths)
        assert catalog is not None  # InteractionPaths requires the catalog directory.
        user_modules = UserModules(
            {module_id: item for module_id, item in catalog.items() if item.external}, paths
        )
        # Only packaged assets may be served in the preview; the external catalog
        # contributes schemas and labels, never executable frontend bundles.
        packaged = {module_id: item for module_id, item in catalog.items() if not item.external}
        by_subject = {account.bindings[0].subject: account for account in settings.accounts}
        for worker in settings.interaction_workers:
            digest = hashlib.sha256(worker.token.get_secret_value().encode("ascii")).digest()
            workers.append((digest, worker_endpoint(by_subject[worker.subject], paths, worker)))
    if production:
        packaged = {
            module_id: item
            for module_id, item in discover_installed_modules().items()
            if module_id in STOCK_MODULES and not item.external
        }
    directory_file = settings.account_directory_file
    runtime_root = settings.managed_runtime_directory
    resource_root = settings.managed_runtime_resources_directory
    accounts = []
    account_apps = []
    personal: dict[str, _InternalRoute] = {}
    system: dict[str, _InternalRoute] = {}
    internal_digests = []
    for account in settings.accounts:
        subject = next(binding.subject for binding in account.bindings if binding.role == "user")
        profile = profile_files.get(subject)
        controls = None
        if module_root is not None:
            assert production and packaged is not None
            controls = AccountModuleControls(module_root, subject, packaged)
        app = create_app(
            account,
            user_modules=user_modules,
            installed_catalog=packaged,
            production_multiuser=production,
            account_controls=controls,
            account_model=(
                AccountModelSettings(profile, settings.approved_model_base_urls)
                if profile
                else None
            ),
        )
        account_apps.append(app)
        for binding in account.bindings:
            token = binding.token
            assert token is not None  # Validated by MultiuserSettings.
            digest = hashlib.sha256(token.get_secret_value().encode("ascii")).digest()
            if directory_file is None:
                accounts.append((digest, binding.role, app))
                continue
            internal_digests.append(digest)
            internal_digests.append(
                hashlib.sha256(binding.storage_token.get_secret_value().encode("ascii")).digest()
            )
            internal = _InternalRoute(app, token)
            if binding.role == "user":
                personal[binding.subject] = internal
            else:
                # Only the unique operator explicitly configured by the host.
                if module_root is not None:
                    system[MODULE_CONTROLS] = internal
                if account.model_settings_file is not None:
                    system[_GLOBAL_MODEL] = internal
        if (
            directory_file is not None
            and (gps := account.location_upload_storage_token) is not None
        ):
            internal_digests.append(hashlib.sha256(gps.get_secret_value().encode("ascii")).digest())

    # Reuse trusted packaged presentation only. The public routes below cannot
    # reach an account or its Storage, even when account capabilities differ.
    neutral = settings.presentation_settings().model_copy(
        update={
            "chat_evidence_read": False,
            "source_evidence_read": False,
            "recording_intake_root": None,
            "recording_intake_owner": None,
            "recording_upload_trial_capacity": None,
            **(
                {
                    "bindings": (),
                    "storage_url": "http://127.0.0.1:1",
                    "location_upload_owner": None,
                    "location_upload_storage_token": None,
                    "model_settings_file": None,
                    "module_settings_file": None,
                    "module_center_directory": None,
                    "authenticated_module_center": False,
                }
                if production
                else {}
            ),
        }
    )
    public = create_app(
        neutral,
        installed_catalog={} if module_root is not None else packaged,
        # Assets contain no account data; keep serving the same reviewed bundles.
        asset_catalog=packaged,
    )

    async def anonymous_session(scope: Scope, receive: Receive, send: Send) -> None:
        await _multiuser_session(
            scope,
            receive,
            send,
            marker="multiuser" if production else "multiuser_preview",
            managed_accounts=directory_file is not None,
            runtime_enabled=runtime_root is not None,
        )

    shared_session = Boundary(anonymous_session, neutral)
    registry = None
    runtime_apps = None
    if runtime_root is not None:
        assert resource_root is not None and directory_file is not None
        assert packaged is not None and module_root is not None
        registry = DynamicAccounts(
            runtime_root,
            resource_root,
            settings.accounts,
            tuple(internal_digests),
            shared=neutral if settings.managed_accounts_only else None,
        )
        managed = _ManagedWithRuntime(
            directory_file,
            neutral,
            tuple(internal_digests),
            prebound_personal_subjects=frozenset(personal),
            runtime=registry,
        )
        runtime_apps = _RuntimeApps(
            registry,
            managed.directory,
            packaged,
            module_root,
            settings.approved_model_base_urls,
            StorageSocketRoot(settings.managed_storage_socket_directory)
            if settings.managed_storage_socket_directory is not None
            else None,
        )
    elif directory_file is not None:
        managed = ManagedAccountsHTTP(
            directory_file,
            neutral,
            tuple(internal_digests),
            prebound_personal_subjects=frozenset(personal),
        )
    else:
        managed = None
    origin = neutral.public_origin
    assert origin is not None  # Validated by MultiuserSettings.
    expected_host = httpx.URL(origin).netloc
    origins = ([], [origin.rstrip("/").encode("ascii")])
    allowed_headers = (
        _REQUEST_HEADERS | {CONFIRM.encode("ascii")} if production else _REQUEST_HEADERS
    )
    public_recording_entry = Boundary(_recording_entry, neutral)

    @asynccontextmanager
    async def lifespan(_router):
        async with AsyncExitStack() as stack:
            for app in (public, *account_apps):
                await stack.enter_async_context(app.router.lifespan_context(app))
            try:
                yield
            finally:
                if runtime_apps is not None:
                    runtime_apps.close()
                if registry is not None:
                    registry.close()

    lifecycle = Router(lifespan=lifespan)

    def presentation_target(
        method: str, path: str, selected: ASGIApp | None, role: str | None
    ) -> ASGIApp | None:
        if method == "GET" and path == "/v1/session":
            return (
                selected
                if role == "user" or (module_root is not None and role == "admin")
                else shared_session
            )
        if method == "GET" and path in _PUBLIC_GET:
            account_view = path == "/v1/web-views" or (
                production and path == "/v1/settings/navigation"
            )
            admin_navigation = (
                module_root is not None and path == "/v1/settings/navigation" and role == "admin"
            )
            return selected if (account_view and role == "user") or admin_navigation else public
        if method == "GET" and path == "/recording-upload/" and neutral.static_dir is not None:
            return public_recording_entry
        if method in {"GET", "HEAD"} and (
            _STATIC.fullmatch(path)
            or _MODULE_ASSET.fullmatch(path)
            or (production and _PRODUCTION_PLUGINS_PAGE.fullmatch(path))
        ):
            return public
        return None

    async def dispatch(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await lifecycle(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            return

        async def no_cookies(message: Message) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = [
                    (k, v) for k, v in message.get("headers", []) if k.lower() != b"set-cookie"
                ]
            await send(message)

        async def reject(status: int, code: str) -> None:
            await failure(status, code)(scope, receive, no_cookies)

        raw = scope.get("headers", [])
        path = scope["path"]
        if len(raw) > 64 or sum(len(k) + len(v) for k, v in raw) > 16384:
            await reject(431, "headers_too_large")
            return
        if len(path) > 2048 or len(scope.get("query_string", b"")) > 4096:
            await reject(414, "request_target_too_large")
            return
        if scope.get("root_path"):
            # The preview is served at the origin root, not mounted below a proxy prefix.
            await reject(404, "not_found")
            return
        headers = [(k.lower(), v) for k, v in raw if k.lower() in allowed_headers]
        if [v for k, v in headers if k == b"host"] != [expected_host]:
            await reject(403, "host_denied")
            return
        sites = [v for k, v in headers if k == b"sec-fetch-site"]
        if (
            sites not in ([], [b"same-origin"], [b"none"])
            or [v for k, v in headers if k == b"origin"] not in origins
        ):
            await reject(403, "cross_origin_denied")
            return
        supplied = [v for k, v in headers if k == b"authorization"]
        external = (
            supplied[0][7:]
            if len(supplied) == 1 and re.fullmatch(rb"Bearer [A-Za-z0-9_-]{43}", supplied[0])
            else None
        )

        # Exact worker paths and a separate credential table. Neither application
        # receives the other realm's Authorization header, even on public routes.
        if path in WORKER_PATHS:
            if not workers:
                await reject(404, "not_found")
                return
            worker_app = None
            if external is not None:
                digest = hashlib.sha256(external).digest()
                for expected, candidate in workers:
                    if hmac.compare_digest(expected, digest):
                        worker_app = candidate
            if worker_app is None:
                await reject(401, "unauthenticated")
                return
            worker_headers = [(k, v) for k, v in headers if k != b"authorization"]
            await worker_app({**scope, "headers": worker_headers}, receive, no_cookies)
            return

        method = scope["method"]
        origin_supplied = any(k == b"origin" for k, _ in headers)
        if managed is not None:
            if path == ACCOUNT_RUNTIME and scope.get("raw_path", path.encode()) != path.encode():
                await reject(404, "not_found")
                return
            system_alias = _system_alias(method, path)
            system_route = None
            if system_alias is not None:
                key = _GLOBAL_MODEL if system_alias == _GLOBAL_MODEL else MODULE_CONTROLS
                system_route = system.get(key)
                if system_route is None:
                    await reject(404, "not_found")
                    return
            # This branch never consults the static external-token table.
            headers = [(k, v) for k, v in headers if k != b"authorization"]
            clean_scope = {**scope, "headers": headers}
            identity = bearer = lane = None
            if supplied:
                if external is None:
                    await reject(401, "unauthenticated")
                    return
                bearer = SecretStr(external.decode("ascii"))
                try:
                    identity = await managed.authenticate(bearer)
                except GatewayError as exc:
                    await reject(exc.status, exc.code)
                    return
                except Exception:
                    await reject(500, "internal_error")
                    return
                lane = personal.get(identity.subject)
            if managed.handles(method, path) or system_route is not None:
                if identity is None or bearer is None:
                    await reject(401, "unauthenticated")
                    return
                if (system_route is not None or path not in {ME, ACCOUNT_RUNTIME}) and (
                    identity.role != "admin"
                ):
                    await reject(403, "admin_required")
                    return
                if method in {"POST", "PUT"} and not origin_supplied:
                    await reject(403, "origin_required")
                    return
                if system_route is not None:
                    await system_route.dispatch(clean_scope, receive, no_cookies, path=system_alias)
                else:
                    await managed.handle(
                        clean_scope, receive, no_cookies, identity=identity, bearer=bearer
                    )
                return
            personal_presentation = (
                method == "GET" and path in _PERSONAL_PRESENTATION and identity is not None
            )
            if not personal_presentation:
                target = presentation_target(method, path, None, None)
                if target is not None:
                    await target(clean_scope, receive, no_cookies)
                    return
                if not (
                    _production_user_route(
                        method, path, profiles=bool(profile_files) or registry is not None
                    )
                    or (module_root is not None and _production_control_route(method, path))
                ):
                    await reject(404, "not_found")
                    return
            if identity is None:
                await reject(401, "unauthenticated")
                return
            if lane is None and runtime_apps is not None and bearer is not None:
                if method in {"POST", "PUT"} and not origin_supplied:
                    await reject(403, "origin_required")
                    return
                try:
                    lane = await run_in_threadpool(runtime_apps.load, identity.subject, bearer)
                except GatewayError as exc:
                    await reject(exc.status, exc.code)
                    return
            if lane is None:
                await reject(503, LANE_UNAVAILABLE)
                return
            if method in {"POST", "PUT"} and not origin_supplied:
                await reject(403, "origin_required")
                return
            if (
                path == ACCOUNT_MODEL
                and identity.subject in personal
                and identity.subject not in profile_files
            ):
                await reject(404, "not_found")
                return
            # Whether the directory role is user or admin, use the ordinary lane binding.
            await lane.dispatch(clean_scope, receive, no_cookies)
            return

        selected = None
        role = None
        if supplied:
            if external is not None:
                digest = hashlib.sha256(external).digest()
                for expected, account_role, account_app in accounts:
                    if hmac.compare_digest(expected, digest):
                        selected, role = account_app, account_role
            if selected is None:
                await reject(401, "unauthenticated")
                return

        target = presentation_target(method, path, selected, role)
        if target is not None:
            if target is not selected:
                headers = [(k, v) for k, v in headers if k != b"authorization"]
            await target({**scope, "headers": headers}, receive, no_cookies)
            return
        if production:
            admin_route = (method == "GET" and _PRODUCTION_ADMIN_GET.fullmatch(path)) or (
                method == "PUT" and _PRODUCTION_ADMIN_PUT.fullmatch(path)
            )
            user_route = _production_user_route(method, path, profiles=bool(profile_files))
            control_route = module_root is not None and _production_control_route(method, path)
            closed_admin = method == "POST" and _CLOSED_MANAGEMENT_POST.fullmatch(path)
            shared_me = method == "GET" and path == ME
            if not (admin_route or user_route or shared_me or closed_admin or control_route):
                await reject(404, "not_found")
                return
            if selected is None:
                await reject(401, "unauthenticated")
                return
            if (admin_route or closed_admin) and role != "admin":
                await reject(403, "admin_required")
                return
            if closed_admin:
                await reject(403, "production_operation_disabled")
                return
            if user_route and role != "user":
                await reject(403, "user_required")
                return
            if method in {"POST", "PUT"} and not origin_supplied:
                await reject(403, "origin_required")
                return
            target = selected
        elif _PRIVATE.fullmatch(path) or (
            user_modules is not None and _INTERACTION.fullmatch(path)
        ):
            if selected is None:
                await reject(401, "unauthenticated")
                return
            target = selected
        else:
            await reject(404, "not_found")
            return
        assert target is not None  # Only authorized routes can select an account app.
        await target({**scope, "headers": headers}, receive, no_cookies)

    return dispatch
