"""Route one ordinary account per independently deployed Storage."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import re
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, nullcontext
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from threading import Lock
from typing import Annotated, Literal, Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from starlette.concurrency import run_in_threadpool
from starlette.responses import RedirectResponse
from starlette.routing import Router
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ear_api import device_admin, device_module, material_http
from ear_api.account_directory import AccountDirectory, AccountRecord
from ear_api.account_model_settings import ACCOUNT_MODEL, AccountModelSettings, approved_base
from ear_api.account_module_controls import MODULE_CONTROLS, STOCK_MODULES, AccountModuleControls
from ear_api.boundary import (
    USER_MODULES,
    VERIFIED_EXTERNAL_ORIGIN,
    VERIFIED_LOCAL_ORIGIN,
    Boundary,
    failure,
    response,
)
from ear_api.client_support import devices as device_http
from ear_api.client_support.paths import admission_path
from ear_api.config import LOOPBACK_HOSTS, Settings
from ear_api.dynamic_accounts import UNAVAILABLE as LANE_UNAVAILABLE
from ear_api.dynamic_accounts import BindingView, DynamicAccounts, DynamicBinding, endpoint
from ear_api.interaction_paths import (
    InteractionPaths,
    require_disjoint_settings,
    require_disjoint_spools,
    require_private_settings_root,
)
from ear_api.location_upload import CONFIRM, LOCATION_UPLOADS
from ear_api.managed_accounts_http import ACCOUNT_RUNTIME, ME, ManagedAccountsHTTP
from ear_api.managed_extensions import load_managed_catalog
from ear_api.models import load_json_object
from ear_api.module_manifests import InstalledCatalog, discover_installed_modules
from ear_api.module_tasks import ModuleTaskDispatch, ModuleTasks, ModuleTaskSettings
from ear_api.module_web_paths import ASSET_BASENAME, MODULE_ID, RETIRED_MODULES
from ear_api.query_paths import application_get, requires_receipts
from ear_api.site_model_policy import SITE_MODEL_POLICY, LiveModelPolicy, SiteModelPolicyStore
from ear_api.storage_socket import PrivateStorageRoot, StorageSocketRoot
from ear_api.upstream import GatewayError, Upstream
from ear_api.user_modules import UserModules


def create_app(*args, **kwargs):
    # Settings validation in a mapped helper must not import the HTTP server
    # (including Storage, provider and recording routes). Construct no app here.
    from ear_api.app import create_app as factory

    return factory(*args, **kwargs)


class ManagedServerSettings(BaseModel):
    """Presentation only; never a static data account or an authentication binding."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    public_origin: str = Field(strict=True)
    external_https_origin: str | None = Field(default=None, strict=True, max_length=267)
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
        if self.external_https_origin is not None:
            match = re.fullmatch(
                r"https://((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
                r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?)(?::([1-9][0-9]{0,4}))?",
                self.external_https_origin,
            )
            if (
                not match
                or len(match[1]) > 253
                or (match[2] and (int(match[2]) > 65535 or match[2] == "443"))
            ):
                raise ValueError("external origin must be a canonical HTTPS DNS name and port")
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


class MultiuserSettings(ModuleTaskSettings):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    mode: Literal["preview", "production"] = "preview"
    accounts: tuple[Settings, ...]
    managed_accounts_only: bool = Field(default=False, strict=True)
    # Explicit identity-only installer profile. Missing runtime fields in an existing
    # managed installation must still fail validation, not silently select this mode.
    account_directory_only: bool = Field(default=False, strict=True)
    server: ManagedServerSettings | None = None
    account_directory_file: Path | None = Field(default=None, repr=False)
    managed_runtime_directory: Path | None = Field(default=None, repr=False)
    managed_runtime_resources_directory: Path | None = Field(default=None, repr=False)
    managed_storage_socket_directory: Path | None = Field(default=None, repr=False)
    portable_storage_socket_directory: Path | None = Field(default=None, repr=False)
    account_module_settings_directory: Path | None = None
    account_model_profile_files: dict[str, Path] | None = Field(default=None, repr=False)
    approved_model_base_urls: tuple[str, ...] = Field(default=(), max_length=32, repr=False)
    account_models_disabled: bool = Field(default=False, strict=True)
    allow_public_https: bool = Field(default=False, strict=True)
    managed_modules_directory: Path | None = None
    managed_module_grants: tuple[str, ...] = Field(default=(), max_length=32)
    trusted_worker_grants: tuple[str, ...] = Field(default=(), max_length=32)
    # None selects the reviewed stock ceilings. An explicit mapping replaces them,
    # including an empty one (deny all). It is not populated from package metadata.
    application_query_grants: (
        dict[str, dict[str, Annotated[int, Field(strict=True, ge=1, le=2**31 - 1)]]] | None
    ) = Field(default=None, max_length=32)
    managed_materials_directory: Path | None = None
    interaction_catalog_directory: Path | None = None
    interaction_roots: dict[str, Path] | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def isolated_accounts(self) -> Self:
        production = self.mode == "production"
        if self.application_query_grants is not None and (
            not production
            or any(
                not re.fullmatch(MODULE_ID, key)
                or key in RETIRED_MODULES
                or len(grants) > 32
                or any(
                    not re.fullmatch(r"query(?:\.[a-z][a-z0-9_]*)+", name) or len(name) > 96
                    for name in grants
                )
                for key, grants in self.application_query_grants.items()
            )
        ):
            raise ValueError("invalid application query grants")
        if self.account_models_disabled and (
            not self.managed_accounts_only
            or self.account_directory_only
            or self.approved_model_base_urls
            or self.allow_public_https
            or "approved_model_base_urls" not in self.model_fields_set
        ):
            raise ValueError(
                "disabled models require full managed-only mode and an empty allowlist"
            )
        if self.account_directory_only:
            if (
                not production
                or not self.managed_accounts_only
                or self.accounts
                or self.server is None
                or self.account_directory_file is None
                or self.managed_runtime_directory is not None
                or self.managed_runtime_resources_directory is not None
                or self.account_module_settings_directory is not None
                or self.managed_modules_directory is not None
            ):
                raise ValueError("directory-only requires an isolated production account directory")
        elif self.managed_accounts_only:
            if (
                not production
                or self.accounts
                or self.server is None
                or self.account_directory_file is None
                or self.managed_runtime_directory is None
                or self.managed_runtime_resources_directory is None
                or self.account_module_settings_directory is None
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
            or self.has_preview_callers
        ):
            raise ValueError("production does not enable interaction modules")

        module_root = self.account_module_settings_directory
        profiles = self.account_model_profile_files
        approved = self.approved_model_base_urls
        directory_file = self.account_directory_file
        runtime_root = self.managed_runtime_directory
        resources_root = self.managed_runtime_resources_directory
        storage_sockets = self.managed_storage_socket_directory
        private_sockets = self.portable_storage_socket_directory
        if private_sockets is not None and (
            storage_sockets is not None
            or not self.managed_accounts_only
            or self.account_directory_only
            or not (self.account_models_disabled or approved or self.allow_public_https)
            or not production
            or runtime_root is None
        ):
            raise ValueError("private sockets require the isolated portable runtime")
        if not production and (
            module_root is not None
            or profiles is not None
            or approved
            or self.allow_public_https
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
        has_model_policy = bool(approved) or self.account_models_disabled or self.allow_public_https
        if (profiles is not None or runtime_root is not None) != has_model_policy or profiles == {}:
            raise ValueError("account model profiles require a destination policy")
        if approved and len({approved_base(url) for url in approved}) != len(approved):
            raise ValueError("duplicate approved model base URL")

        workers = self.trusted_worker_grants
        if workers and (
            not production
            or runtime_root is None
            or len(set(workers)) != len(workers)
            or any(not re.fullmatch(MODULE_ID, key) or key in RETIRED_MODULES for key in workers)
            or set(workers).intersection(self.managed_module_grants)
        ):
            raise ValueError("invalid trusted worker grants")
        grants = self.managed_module_grants
        if self.managed_modules_directory is not None:
            if not production or module_root is None:
                raise ValueError("managed modules require production account controls")
        elif grants or self.has_managed_callers or self.managed_materials_directory is not None:
            raise ValueError("managed extensions require a trusted modules directory")
        if len(set(grants)) != len(grants) or any(
            not re.fullmatch(MODULE_ID, key) or key in STOCK_MODULES or key in RETIRED_MODULES
            for key in grants
        ):
            raise ValueError("invalid managed extension grants")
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
            intake_tokens = (
                account.location_upload_storage_token,
                account.dialogue_upload_storage_token,
            )
            if not production and (files or broker is not None or any(intake_tokens)):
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
            for intake_token in intake_tokens:
                if intake_token is None:
                    continue
                credential = intake_token.get_secret_value()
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
                if private_sockets is not None:
                    PrivateStorageRoot(private_sockets)
                    setting_dirs.append(private_sockets)
                if self.managed_modules_directory is not None:
                    setting_dirs.append(self.managed_modules_directory)
                if self.managed_materials_directory is not None:
                    require_private_settings_root(self.managed_materials_directory)
                    setting_dirs.append(self.managed_materials_directory)
                require_disjoint_settings(spools, first.static_dir, setting_dirs, setting_files)
            except (OSError, RuntimeError, ValueError):
                raise ValueError("unsafe production settings topology") from None
        self.validate_callers(
            grants, credentials, subjects, ordinary_subjects, dynamic=runtime_root is not None
        )
        self.require_preview_layout(self.interaction_paths())
        return self

    def presentation_settings(self) -> Settings:
        if self.accounts:
            return self.accounts[0]
        if not self.managed_accounts_only or self.server is None:
            raise ValueError("empty accounts require an explicit managed server")
        return self.server.presentation()

    def claim_modules(self, subject: str) -> frozenset[str]:
        return (
            self.settings_readers(subject)
            if self.managed_materials_directory is not None
            else frozenset()
        )

    def load_interaction_catalog(
        self, *, paths: InteractionPaths | None = None
    ) -> InstalledCatalog | None:
        directory = self.interaction_catalog_directory
        if directory is None:
            return None
        catalog = discover_installed_modules(external_dir=directory)
        if self.has_preview_callers:
            paths = self.interaction_paths() if paths is None else paths
            assert paths is not None  # Preview callers require catalog and roots.
            self.validate_preview(catalog, paths)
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
    r"raw-materials|source-timeline|recording-intervals|source-evidence/[^/]+|"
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
        "/v1/desktop-dialogues",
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


def _transcript_edit(method: str, path: str) -> bool:
    return (
        method == "PATCH"
        and re.fullmatch(r"/v1/records/transcript_segment/[^/]+/text", path) is not None
    )


def _production_user_route(method: str, path: str, *, profiles: bool) -> bool:
    return (
        (method == "GET" and _PRODUCTION_USER_GET.fullmatch(path) is not None)
        or (method == "POST" and path in _PRODUCTION_USER_POST)
        or _transcript_edit(method, path)
        or (profiles and path == ACCOUNT_MODEL and method in {"GET", "PUT"})
    )


def _production_control_route(method: str, path: str) -> bool:
    return (
        (
            method == "POST"
            and re.fullmatch(rf"{MODULE_CONTROLS}/{MODULE_ID}/actions/submit", path) is not None
        )
        or (method == "GET" and path == MODULE_CONTROLS)
        or (method in {"GET", "PUT"} and _ACCOUNT_MODULE.fullmatch(path) is not None)
    )


def _system_alias(method: str, path: str) -> str | None:
    if method in {"GET", "PUT"}:
        if path == SITE_MODEL_POLICY:
            return SITE_MODEL_POLICY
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
        self.slot_apps: _RuntimeApps | None = None

    def start_initialization(self, bearer: SecretStr) -> str:
        if self.slot_apps is not None:
            if self.slot_apps.try_slot(bearer):
                return "ready"
            # One atomic decision under the directory write lock: a retained but
            # unclaimable slot may occupy the last physical lane. Leave the login
            # retryable instead of writing a pending request it can never satisfy.
            return self.directory.request_initialization(bearer, wait_for_standby=True)
        # Static/legacy deployments retain their unchanged cold path.
        return super().start_initialization(bearer)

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
        site_model_policy: LiveModelPolicy | None,
        config: MultiuserSettings,
        storage_sockets: StorageSocketRoot | None,
    ) -> None:
        self._config = config
        self._registry = registry
        self._directory = directory
        self._packaged = packaged
        self._module_root = module_root
        self._site_model_policy = site_model_policy
        self._storage_sockets = storage_sockets
        self._lock = Lock()
        self._cache: dict[str, _CachedLane] = {}
        self._module_fences: dict[str, tuple[tuple[int, int, int], ...]] = {}

    def _view(self) -> BindingView:
        # Caller owns the app-cache lock. Never acquire it while the directory lock is held.
        # A mere withdrawal (or disable, logical remove, pending, or failed cleanup) cannot
        # release a listener. Usually no claimed descriptor is missing: no extra directory I/O.
        view = self._registry.view()
        if not view.withdrawn:
            return view
        retired = self._directory.completed_lane_purges(view.withdrawn)
        for logical, physical in retired:
            cached = self._cache.get(logical)
            if (
                cached is not None
                and cached.binding.document.account.bindings[0].subject != physical
            ):
                raise GatewayError(503, LANE_UNAVAILABLE)
            self._registry.retire_purged(physical)
            self._cache.pop(logical, None)
            self._module_fences.pop(logical, None)
        # Refresh after the retirement: fresh credentials and global endpoint uniqueness
        # must still be proved against the complete current publication before reusing the port.
        return self._registry.view() if retired else view

    def _resource(self, logical: str, view: BindingView) -> tuple[str, DynamicBinding] | None:
        slot = self._directory.slot_binding(logical)
        physical = slot[0] if slot else logical
        binding = view.lanes.get(physical)
        if binding is None or (
            slot
            and (
                self._storage_sockets is None
                or not self._config.managed_accounts_only
                or not hmac.compare_digest(binding.source_sha256, slot[1])
            )
        ):
            return None
        return physical, binding

    def policy_subject(self, logical: str) -> str:
        if not self._config.managed_accounts_only:
            return logical
        return self._directory.physical_subject(logical)

    def try_slot(self, bearer: SecretStr) -> bool:
        # No client-controlled selector and no loopback TCP fallback. The host
        # offers only fully-provisioned anonymous slots with a current lease.
        if self._storage_sockets is None or not self._config.managed_accounts_only:
            return False
        with self._lock:
            offer = self._directory.slot_offer(bearer)
            if offer is None:
                return False
            logical = self._directory.authenticate(bearer).subject
            physical, proof = offer
            if not re.fullmatch(r"earslot_[a-f0-9]{24}", physical):
                return False
            try:
                view = self._view()
                if self._registry.denied(bearer):
                    raise GatewayError(401, "unauthenticated")
                binding = view.lanes.get(physical)
                if (
                    logical in view.lanes
                    or binding is None
                    or not hmac.compare_digest(binding.source_sha256, proof)
                ):
                    return False
                pins = self._registry.validate_resources(physical, binding, cold=True)
                settings = binding.document.account
                if settings.recording_owner != settings.bindings[0]:
                    return False
                transport = self._storage_sockets.lane(physical, settings.storage_url)
                with httpx.Client(
                    base_url=settings.storage_url,
                    transport=transport(),
                    trust_env=False,
                    follow_redirects=False,
                    timeout=0.8,
                ) as storage:

                    def get(path: str, headers: dict[str, str]) -> dict:
                        with storage.stream("GET", path, headers=headers) as reply:
                            if reply.status_code != 200:
                                return {}
                            data = bytearray()
                            for chunk in reply.iter_raw():
                                if len(data) + len(chunk) > 512:
                                    return {}
                                data.extend(chunk)
                            return load_json_object(bytes(data), max_bytes=512)

                    if get("/health/ready", {}) != {"status": "ready"}:
                        return False
                    token = settings.bindings[0].storage_token.get_secret_value()
                    who = get("/v1/identity", {"Authorization": "Bearer " + token})
                    if type(who.get("codec")) is not int or who != {"codec": 1, "module": "api"}:
                        return False
                current = self._registry.view().lanes.get(physical)
                if self._registry.denied(bearer):
                    raise GatewayError(401, "unauthenticated")
                if (
                    current is None
                    or current != binding
                    or current.source_sha256 != proof
                    or self._registry.validate_resources(physical, current, cold=True) != pins
                ):
                    return False
                self._registry.claim(physical, binding)
            except GatewayError as exc:
                if exc.status == 401:
                    raise
                return False
            except (OSError, ValueError, RuntimeError, httpx.HTTPError):
                return False
            # Only the directory may commit the immutable mapping and ready bit;
            # a lost write acknowledgement is not an invitation to allocate twice.
            if self._directory.claim_slot(bearer, physical, proof):
                self._module_fences[logical] = pins
                return True
            return False

    def module_ready(self, subject: str, credential: SecretStr, signer: SecretStr) -> bool:
        with self._lock:
            view = self._view()
            if self._registry.denied(credential) or self._registry.denied(signer):
                raise GatewayError(401, "unauthenticated")
            try:
                selected = self._resource(subject, view)
            except GatewayError as exc:
                if exc.status == 404:
                    return False
                raise
            if selected is None:
                return False
            physical, lane = selected
            cached = self._cache.get(subject)
            resources = self._registry.validate_resources(physical, lane, cold=cached is None)
            if (
                cached is not None and (cached.binding != lane or cached.resources != resources)
            ) or self._module_fences.setdefault(subject, resources) != resources:
                raise GatewayError(503, LANE_UNAVAILABLE)
            self._registry.claim(physical, lane)
            return True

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
                selected = self._resource(subject, self._view())
                if selected is None:
                    raise GatewayError(503, LANE_UNAVAILABLE)
                physical, binding = selected
                if self._registry.denied(bearer):
                    raise GatewayError(401, "unauthenticated")
                cached = self._cache.get(subject)
                resources = self._registry.validate_resources(
                    physical, binding, cold=cached is None
                )
                if self._module_fences.get(subject, resources) != resources:
                    raise GatewayError(503, LANE_UNAVAILABLE)
                if cached is None:
                    self._registry.claim(physical, binding)
                    settings = binding.document.account
                    if physical != subject:
                        # Project only business identity. Never remap filesystem paths,
                        # socket origin, or either internal credential.
                        settings = settings.model_copy(
                            update={
                                "bindings": (
                                    settings.bindings[0].model_copy(update={"subject": subject}),
                                ),
                                "recording_intake_owner": subject,
                            }
                        )
                    token = settings.bindings[0].token
                    assert token is not None
                    # create_app's lifespan only owns a journal when explicitly
                    # configured (forbidden here). Upstream/Spool open and close
                    # clients/descriptors per operation, not on app startup.
                    upstream = None
                    if self._storage_sockets is not None:
                        factory = self._storage_sockets.lane(physical, settings.storage_url)
                        upstream = Upstream(settings, transport_factory=factory)
                    app = create_app(
                        settings,
                        upstream=upstream,
                        installed_catalog=self._packaged,
                        application_query_grants=self._config.application_query_grants,
                        production_multiuser=True,
                        account_controls=AccountModuleControls(
                            self._module_root,
                            physical,
                            self._packaged,
                            owner=subject,
                            managed_grants=self._config.managed_module_grants,
                            claim_modules=self._config.claim_modules(subject),
                            settings_readers=self._config.settings_readers(subject),
                        ),
                        managed_materials_root=self._config.managed_materials_directory,
                        managed_subject=subject,
                        account_model=AccountModelSettings(
                            binding.document.model_profile_file,
                            self._config.approved_model_base_urls,
                            site_model_policy=self._site_model_policy,
                            allow_public_https=self._config.allow_public_https,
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


def create_multiuser_app(
    settings: MultiuserSettings,
    *,
    device_exchange: device_http.Exchange | None = None,
    portable_controller: device_module.DeviceModule | None = None,
    receipt_reader: Callable[[str, int | None], Awaitable[dict]] | None = None,
    original_port: material_http.OriginalPort | None = None,
    site_model_policy: SiteModelPolicyStore | None = None,
    listener_origin: str | None = None,
) -> ASGIApp:
    # Some deployed hosts also validate the same JSON with a separately pinned
    # runtime. Allow the HTTP process to opt in without changing that shared file.
    deployed_origin = os.environ.get("EAR_API_EXTERNAL_HTTPS_ORIGIN")
    if deployed_origin is not None:
        server = settings.server
        if server is None or server.external_https_origin is not None:
            raise ValueError(
                "external HTTPS origin requires one managed server configuration source"
            )
        settings = MultiuserSettings.model_validate(
            {
                **settings.model_dump(),
                "server": {**server.model_dump(), "external_https_origin": deployed_origin},
            }
        )
    exchange_config = os.environ.get("EAR_API_DEVICE_EXCHANGE_CONFIG")
    exchange_socket_config = os.environ.get("EAR_API_DEVICE_SOCKET_CONFIG")
    production = settings.mode == "production"
    module_root = settings.account_module_settings_directory
    profile_files = settings.account_model_profile_files or {}
    paths = settings.interaction_paths()
    user_modules = None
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
    if production:
        packaged = load_managed_catalog(
            settings.managed_modules_directory,
            settings.managed_module_grants,
            workers=settings.trusted_worker_grants,
            applications=(settings.application_query_grants or {}).keys(),
        )
        if not any(
            item is not None
            for item in (exchange_config, exchange_socket_config, device_exchange, receipt_reader)
        ):
            packaged = {k: v for k, v in packaged.items() if not requires_receipts(v)}
    if (receipt_reader is not None or original_port is not None) and not (
        production
        and settings.account_directory_file is not None
        and not settings.account_directory_only
    ):
        raise ValueError("receipt reader requires managed account routing")
    directory_file = settings.account_directory_file
    if site_model_policy is not None and (
        directory_file is None or settings.account_directory_only
    ):
        raise ValueError("site model policy requires managed account routing")
    live_policy = LiveModelPolicy(site_model_policy) if site_model_policy is not None else None
    runtime_root = settings.managed_runtime_directory
    resource_root = settings.managed_runtime_resources_directory
    accounts = []
    account_apps = []
    personal: dict[str, _InternalRoute] = {}
    system: dict[str, _InternalRoute] = {}
    internal_digests = settings.module_digests()
    for account in settings.accounts:
        subject = next(binding.subject for binding in account.bindings if binding.role == "user")
        profile = profile_files.get(subject)
        controls = None
        if module_root is not None:
            assert production and packaged is not None
            controls = AccountModuleControls(
                module_root,
                subject,
                packaged,
                managed_grants=settings.managed_module_grants,
                claim_modules=settings.claim_modules(subject),
                settings_readers=settings.settings_readers(subject),
            )
        app = create_app(
            account,
            user_modules=user_modules,
            installed_catalog=packaged,
            application_query_grants=settings.application_query_grants,
            production_multiuser=production,
            account_controls=controls,
            managed_subject=subject,
            managed_materials_root=settings.managed_materials_directory,
            account_model=(
                AccountModelSettings(
                    profile,
                    settings.approved_model_base_urls,
                    allow_public_https=settings.allow_public_https,
                    site_model_policy=live_policy,
                )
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
        if directory_file is not None:
            for scoped in (
                account.location_upload_storage_token,
                account.dialogue_upload_storage_token,
            ):
                if scoped is not None:
                    internal_digests.append(
                        hashlib.sha256(scoped.get_secret_value().encode("ascii")).digest()
                    )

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
                    "dialogue_upload_owner": None,
                    "dialogue_upload_storage_token": None,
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
        application_query_grants=settings.application_query_grants,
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
            portable=settings.portable_storage_socket_directory is not None,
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
            live_policy,
            settings,
            StorageSocketRoot(settings.managed_storage_socket_directory)
            if settings.managed_storage_socket_directory is not None
            else PrivateStorageRoot(settings.portable_storage_socket_directory)
            if settings.portable_storage_socket_directory is not None
            else None,
        )
        if settings.managed_accounts_only:
            managed.system_controls = AccountModuleControls(
                module_root, None, packaged, managed_grants=settings.managed_module_grants
            )
        if settings.managed_accounts_only and settings.managed_storage_socket_directory is not None:
            managed.slot_apps = runtime_apps
    elif directory_file is not None:
        managed = ManagedAccountsHTTP(
            directory_file,
            neutral,
            tuple(internal_digests),
            prebound_personal_subjects=frozenset(personal),
        )
    else:
        managed = None
    if managed is not None:
        managed.site_model_policy = live_policy
    origin = neutral.public_origin
    assert origin is not None  # Validated by MultiuserSettings.
    external_origin = settings.server.external_https_origin if settings.server is not None else None
    external_host = httpx.URL(external_origin).netloc if external_origin is not None else None
    # Native binding is presentation only. Never accept the persisted loopback
    # Host on a direct HTTPS socket, even when supplied by a non-browser client.
    direct_tls = listener_origin is not None and listener_origin == external_origin
    local = origin.rstrip("/")
    if listener_origin is not None and not direct_tls:
        url = httpx.URL(listener_origin)
        if (
            listener_origin != "http://" + url.netloc.decode("ascii")
            or not ipaddress.ip_address(url.host).is_loopback
            or url.port == 0
        ):
            raise ValueError("expected a canonical local listener origin")
        local = listener_origin
    expected_host = httpx.URL(local).netloc
    canonical_origin = local.encode("ascii")
    module_directory = os.environ.get("EAR_API_DEVICE_MODULE_DIR")
    from ear_api import device_never

    profile = os.environ.get(device_never.ENV)
    if settings.account_directory_only and any(
        item is not None
        for item in (
            profile,
            exchange_config,
            exchange_socket_config,
            module_directory,
            device_exchange,
            os.environ.get("EAR_API_ACCOUNT_PURGE"),
        )
    ):
        raise ValueError("directory-only profile does not provide device or purge workers")
    if profile is not None or (
        directory_file is not None and device_never.marked(directory_file.parent)
    ):
        if not (
            settings.managed_accounts_only
            and not settings.accounts
            and directory_file == device_never.DIRECTORY / "accounts.json"
            and (
                (exchange_socket_config is None and module_directory is None)
                or profile == device_never.MANAGED
            )
            and exchange_config is None
            and device_exchange is None
        ):
            raise ValueError("device exchange not available in this generation")
        device_never.genesis(admitted=False)
    if (
        module_directory is not None
        and os.environ.get("EAR_API_ACCOUNT_PURGE") == "1"
        and profile != device_never.MANAGED
    ):
        raise ValueError("device exchange not available in this generation")
    if module_directory is not None and exchange_socket_config is None:
        raise ValueError("managed device worker requires private socket mode")
    if portable_controller is not None and (
        settings.portable_storage_socket_directory is None
        or device_exchange is None
        or module_directory is not None
        or profile is not None
        or os.environ.get("EAR_API_ACCOUNT_PURGE") is not None
    ):
        raise ValueError("portable device control requires an isolated portable exchange")
    module = (
        device_module.DeviceModule(module_directory)
        if module_directory is not None
        else portable_controller
    )
    ingress_rewrites = os.environ.get("EAR_API_DEVICE_REWRITTEN_INGRESS")
    if ingress_rewrites is not None and (ingress_rewrites != "1" or exchange_socket_config is None):
        raise ValueError("rewritten device ingress requires explicit private socket mode")
    if (
        sum(item is not None for item in (exchange_config, exchange_socket_config, device_exchange))
        > 1
    ):
        raise ValueError("device exchange must have exactly one composition source")
    if any(item is not None for item in (exchange_config, exchange_socket_config, device_exchange)):
        if not production or managed is None or not external_origin:
            raise ValueError(
                "device exchange requires managed production accounts and an HTTPS origin"
            )
        if exchange_config is not None:
            from ear_api.device_config import configured_exchange

            device_exchange = configured_exchange(
                exchange_config,
                origin=external_origin,
                directory=managed.directory,
                prebound=personal,
            )
        if exchange_socket_config is not None:
            from ear_api.device_config import configured_socket_exchange

            device_exchange = configured_socket_exchange(exchange_socket_config)
    # The independent metadata-only port is usable on the configured personal Web
    # origin even on an installation with no external device ingress at all.
    local_receipts = receipt_reader is not None and external_origin is None
    if receipt_reader is None and device_exchange is not None:
        receipt_reader = device_exchange.list_materials
    if original_port is None and device_exchange is not None:
        original_port = device_exchange.originals
    device_management_limits = neutral.model_copy(
        update={"max_body_bytes": min(neutral.max_body_bytes, device_admin.MAX_BYTES)}
    )
    allowed_headers = (
        _REQUEST_HEADERS | {CONFIRM.encode("ascii")} if production else _REQUEST_HEADERS
    )
    if settings.managed_materials_directory is not None:
        allowed_headers = allowed_headers | {
            b"x-ear-material-" + n
            for n in (b"kind", b"version", b"id", b"captured-at", b"ended-at", b"capture-id")
        }
    public_recording_entry = Boundary(_recording_entry, neutral)

    @asynccontextmanager
    async def lifespan(_router):
        async with AsyncExitStack() as stack:
            for app in (public, *account_apps):
                await stack.enter_async_context(app.router.lifespan_context(app))
            try:
                if device_exchange is not None:
                    stack.push_async_callback(device_exchange.close)
                    await device_exchange.start()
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

    def is_user_business(method: str, path: str) -> bool:
        return (
            application_get(method, path)
            or _production_user_route(
                method,
                admission_path(method, path),
                profiles=bool(profile_files) or registry is not None,
            )
            or (
                settings.managed_materials_directory is not None
                and (
                    (method == "POST" and path == "/api/v1/source-materials")
                    or (
                        method == "GET"
                        and re.fullmatch(rf"/v1/module-results/{MODULE_ID}", path) is not None
                    )
                )
            )
        )

    @contextmanager
    def personal_admission(
        identity: AccountRecord, bearer: SecretStr, lane: _InternalRoute
    ) -> Iterator[None]:
        assert managed is not None
        prebound = identity.subject in personal
        # Reject a revoked login before inspecting (and potentially exposing) lane readiness.
        if managed.directory.authenticate(bearer).subject != identity.subject:
            raise GatewayError(401, "unauthenticated")
        if not prebound and (
            runtime_apps is None or runtime_apps.load(identity.subject, bearer) is not lane
        ):
            raise GatewayError(503, LANE_UNAVAILABLE)
        with managed.directory.personal_admission(bearer, identity, prebound=prebound):
            yield

    private_modules = ModuleTaskDispatch(
        settings,
        neutral,
        ModuleTasks(
            controls_root=module_root,
            catalog=packaged,
            grants=settings.managed_module_grants,
            materials_root=settings.managed_materials_directory,
            prebound=frozenset(personal),
            directory=managed.directory if managed is not None else None,
            runtime=runtime_apps,
            registry=registry,
        ),
        production=production,
        paths=paths,
        accounts=settings.accounts,
    )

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
        if (
            path == "/api/v1/source-materials"
            and settings.managed_materials_directory is not None
            and any(
                k.lower().startswith(b"x-ear-material-") and k.lower() not in allowed_headers
                for k, _ in raw
            )
        ):
            await reject(422, "invalid_material_metadata")
            return
        headers = [(k.lower(), v) for k, v in raw if k.lower() in allowed_headers]
        hosts = [v for k, v in headers if k == b"host"]
        request_external_origin = None
        if not direct_tls and hosts == [expected_host]:
            expected_origin = canonical_origin
        elif (
            external_origin is not None
            and hosts == [external_host]
            and (not direct_tls or scope.get("scheme") == "https")
        ):
            request_external_origin = external_origin
            expected_origin = external_origin.encode("ascii")
        else:
            await reject(403, "host_denied")
            return
        sites = [v for k, v in headers if k == b"sec-fetch-site"]
        request_origins = [v for k, v in headers if k == b"origin"]
        if sites not in ([], [b"same-origin"], [b"none"]) or request_origins not in (
            [],
            [expected_origin],
        ):
            await reject(403, "cross_origin_denied")
            return
        if request_external_origin is not None and (
            scope["method"] not in {"GET", "HEAD", "OPTIONS"} and not request_origins
        ):
            await reject(403, "origin_required")
            return
        scope = {
            **scope,
            VERIFIED_EXTERNAL_ORIGIN: request_external_origin,
            VERIFIED_LOCAL_ORIGIN: local if listener_origin and not direct_tls else None,
        }
        supplied = [v for k, v in headers if k == b"authorization"]
        external = (
            supplied[0][7:]
            if len(supplied) == 1 and re.fullmatch(rb"Bearer [A-Za-z0-9_-]{43}", supplied[0])
            else None
        )

        # Resolve only the reserved private realm; never fall back to account auth.
        if await private_modules.handle(
            scope, receive, no_cookies, bearer=external, headers=headers
        ):
            return

        method = scope["method"]
        origin_supplied = any(k == b"origin" for k, _ in headers)
        device_route = device_exchange is not None and device_http.handles(method, path)
        module_route = (
            module is not None and path == device_module.PATH and method in {"GET", "PUT"}
        )
        device_management = module_route or (
            device_exchange is not None and (method, path) in device_admin.OPERATIONS
        )
        if device_route or device_management:
            # A private ingress can supply the pinned loopback Host/Origin pair.
            # Never derive the invitation origin or authority from forwarded headers.
            if (request_external_origin is None and ingress_rewrites != "1") or (
                scope.get("raw_path", path.encode()) != path.encode()
            ):
                await reject(404, "not_found")
                return
            if method not in {"GET", "HEAD"} and not origin_supplied:
                await reject(403, "origin_required")
                return
            if path == device_http.REDEEM:
                if supplied:
                    await reject(400, "unexpected_authorization")
                    return
                assert device_exchange is not None
                await device_http.dispatch(
                    device_exchange,
                    {**scope, "headers": headers},
                    receive,
                    no_cookies,
                    account=None,
                )
                return
        if managed is not None:
            if (
                path in {ACCOUNT_RUNTIME, SITE_MODEL_POLICY}
                and scope.get("raw_path", path.encode()) != path.encode()
            ):
                await reject(404, "not_found")
                return
            system_alias = _system_alias(method, path)
            system_route = None
            if system_alias is not None:
                key = (
                    MODULE_CONTROLS
                    if system_alias.startswith(MODULE_CONTROLS + "/")
                    else system_alias
                )
                system_route = system.get(key)
                if system_route is None and not managed.handles_system(method, system_alias):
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
            if device_management:
                if identity is None or bearer is None:
                    await reject(401, "unauthenticated")
                    return
                if identity.role != "admin":
                    await reject(403, "admin_required")
                    return
                assert device_exchange is not None and external_origin is not None

                async def recheck() -> None:
                    assert managed is not None and bearer is not None
                    if (await managed.authenticate(bearer)).role != "admin":
                        raise GatewayError(403, "admin_required")

                if module_route and module is not None:
                    endpoint = partial(module.dispatch, recheck=recheck)
                    await Boundary(endpoint, device_management_limits)(
                        clean_scope, receive, no_cookies
                    )
                    return
                endpoint = partial(
                    device_admin.dispatch,
                    device_exchange,
                    public_origin=external_origin,
                    recheck=recheck,
                )
                await Boundary(endpoint, device_management_limits)(clean_scope, receive, no_cookies)
                return
            if device_route:
                assert device_exchange is not None
                await device_http.dispatch(
                    device_exchange,
                    clean_scope,
                    receive,
                    no_cookies,
                    account=identity.subject if identity is not None else None,
                )
                return
            if managed.handles(method, path) or system_alias is not None:
                if identity is None or bearer is None:
                    await reject(401, "unauthenticated")
                    return
                if (system_alias is not None or path not in {ME, ACCOUNT_RUNTIME}) and (
                    identity.role != "admin"
                ):
                    await reject(403, "admin_required")
                    return
                if method in {"POST", "PUT", "PATCH"} and not origin_supplied:
                    await reject(403, "origin_required")
                    return
                if system_route is not None:
                    await system_route.dispatch(clean_scope, receive, no_cookies, path=system_alias)
                else:
                    await managed.handle(
                        clean_scope,
                        receive,
                        no_cookies,
                        identity=identity,
                        bearer=bearer,
                        system_alias=system_alias,
                    )
                return
            original_route = original_port is not None and material_http.handles(method, path)
            if original_route and (
                scope.get("raw_path", path.encode()) != path.encode()
                or (
                    external_origin is not None
                    and request_external_origin is None
                    and ingress_rewrites != "1"
                )
            ):
                await reject(404, "not_found")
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
                    original_route
                    or is_user_business(method, path)
                    or (module_root is not None and _production_control_route(method, path))
                ):
                    await reject(404, "not_found")
                    return
            if identity is None:
                await reject(401, "unauthenticated")
                return
            if (
                method in {"POST", "PUT", "PATCH"} or (original_route and method == "DELETE")
            ) and not origin_supplied:
                await reject(403, "origin_required")
                return
            if (
                path == ACCOUNT_MODEL
                and identity.subject in personal
                and identity.subject not in profile_files
            ):
                await reject(404, "not_found")
                return
            assert bearer is not None
            # Lease covers construction, the entire downstream ASGI operation and its
            # response. It is per-account, not a directory lock held across an upload.
            lease = None
            if runtime_apps is not None or managed.purge_enabled:
                # Participate in draining during staggered feature enablement too.
                lease = managed.directory.personal_request_lease(
                    bearer, identity.subject, prebound=identity.subject in personal
                )
                try:
                    await run_in_threadpool(lease.__enter__)
                except GatewayError as exc:
                    await reject(exc.status, exc.code)
                    return
            try:
                if lane is None and runtime_apps is not None:
                    try:
                        lane = await run_in_threadpool(runtime_apps.load, identity.subject, bearer)
                    except GatewayError as exc:
                        await reject(exc.status, exc.code)
                        return
                if lane is None:
                    await reject(503, LANE_UNAVAILABLE)
                    return
                if original_route:
                    assert original_port is not None
                    range_headers = [
                        (k.lower(), v) for k, v in raw if k.lower() in {b"range", b"if-range"}
                    ]
                    await material_http.dispatch(
                        original_port,
                        identity.subject,
                        {**clean_scope, "headers": headers + range_headers},
                        receive,
                        no_cookies,
                        lane=lane.dispatch,
                    )
                    return
                # Compatibility URL plus independently approved, account-scoped receipt
                # routes. Other applications receive no receipt accessor in ASGI scope.
                candidate = path.split("/", 4)[3] if application_get(method, path) else None
                if method == "GET" and (
                    path == "/v1/raw-materials"
                    or (
                        candidate is not None
                        and packaged is not None
                        and candidate in packaged
                        and not packaged[candidate].external
                        and receipt_reader is not None
                        and requires_receipts(packaged[candidate], include_optional=True)
                        and (
                            (
                                candidate == "raw_materials"
                                and settings.application_query_grants is None
                            )
                            or (settings.application_query_grants or {})
                            .get(candidate, {})
                            .get("query.receipts")
                            == 1
                        )
                    )
                ):
                    if (
                        receipt_reader is None
                        or (
                            not local_receipts
                            and request_external_origin is None
                            and ingress_rewrites != "1"
                        )
                        or scope.get("raw_path", path.encode()) != path.encode()
                    ):
                        await reject(404, "not_found")
                        return
                    clean_scope["ear_api.receipts"] = partial(receipt_reader, identity.subject)
                if method == "POST" and path == "/api/v1/source-materials":
                    clean_scope["ear_api.managed_admission"] = partial(
                        personal_admission, identity, bearer, lane
                    )
                await lane.dispatch(clean_scope, receive, no_cookies)
            finally:
                if lease is not None:
                    lease.__exit__(None, None, None)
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
        if method == "POST" and path == "/api/v1/source-materials" and production:
            # Static credentials and subject binding are immutable for this app generation.
            scope = {**scope, "ear_api.managed_admission": nullcontext}
        if production:
            admin_route = (method == "GET" and _PRODUCTION_ADMIN_GET.fullmatch(path)) or (
                method == "PUT" and _PRODUCTION_ADMIN_PUT.fullmatch(path)
            )
            user_route = is_user_business(method, path)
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
            if method in {"POST", "PUT", "PATCH"} and not origin_supplied:
                await reject(403, "origin_required")
                return
            target = selected
        elif (
            application_get(method, path)
            or _transcript_edit(method, path)
            or _PRIVATE.fullmatch(admission_path(method, path))
            or (user_modules is not None and _INTERACTION.fullmatch(path))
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
