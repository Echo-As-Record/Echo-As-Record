"""Opt-in preview: one ordinary account per independently deployed Storage."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import re
import socket
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.responses import RedirectResponse
from starlette.routing import Router
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ear_api.app import create_app
from ear_api.boundary import USER_MODULES, Boundary, failure, response
from ear_api.config import Settings
from ear_api.interaction_paths import InteractionPaths
from ear_api.module_manifests import InstalledCatalog, discover_installed_modules
from ear_api.module_web_paths import ASSET_BASENAME, MODULE_ID
from ear_api.module_worker import (
    WORKER_PATHS,
    InteractionWorker,
    validate_worker_provisioning,
    worker_endpoint,
)
from ear_api.upstream import GatewayError
from ear_api.user_modules import UserModules


class MultiuserSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    accounts: tuple[Settings, ...] = Field(min_length=2, max_length=8)
    interaction_catalog_directory: Path | None = None
    interaction_roots: dict[str, Path] | None = Field(default=None, repr=False)
    interaction_workers: tuple[InteractionWorker, ...] = Field(default=(), repr=False)

    @model_validator(mode="after")
    def isolated_accounts(self) -> Self:
        first = self.accounts[0]
        if first.public_origin is None:
            raise ValueError("explicit preview origin required")
        origin = httpx.URL(first.public_origin)
        canonical_origin = f"{origin.scheme}://{origin.netloc.decode('ascii')}"
        if first.public_origin.rstrip("/") != canonical_origin or (
            origin.scheme == "http" and origin.host not in {"127.0.0.1", "::1", "localhost"}
        ):
            raise ValueError("canonical HTTPS or loopback preview origin required")
        subjects, credentials, endpoints = set(), set(), set()
        spools = []
        for account in self.accounts:
            if (
                account.public_origin != first.public_origin
                or account.static_dir != first.static_dir
                or len(account.bindings) != 1
                or account.test_no_auth
                or account.execution_action_v2
                or any(
                    option is not None
                    for option in (
                        account.execution_journal,
                        account.model_settings_file,
                        account.module_settings_file,
                        account.module_center_directory,
                        account.external_modules_directory,
                        account.external_modules_runtime_directory,
                        account.location_upload_storage_token,
                    )
                )
            ):
                raise ValueError("unsupported multiuser account configuration")
            (binding,) = account.bindings
            if binding.role != "user" or binding.token is None or binding.subject in subjects:
                raise ValueError("distinct ordinary account bindings required")
            subjects.add(binding.subject)
            for token in (binding.token, binding.storage_token):
                credential = token.get_secret_value()
                if credential in credentials:
                    raise ValueError("aliased multiuser credentials")
                credentials.add(credential)
            endpoint = _endpoint(account.storage_url)
            if endpoint in endpoints:
                raise ValueError("distinct Storage endpoints required")
            endpoints.add(endpoint)
            if account.recording_intake_root is not None:
                spool = account.recording_intake_root.resolve()
                for other in spools:
                    if spool.is_relative_to(other) or other.is_relative_to(spool):
                        raise ValueError("recording spools must be disjoint")
                    if spool.exists() and other.exists() and spool.samefile(other):
                        raise ValueError("aliased recording spools")
                spools.append(spool)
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


def _endpoint(address: str) -> tuple[str, int]:
    """Reject obvious aliases; the operator must still provision independent databases."""
    url = httpx.URL(address)
    host = url.host.lower().rstrip(".")
    # Different schemes on an identical listener aren't separate Storage instances.
    port = url.port if url.port is not None else (443 if url.scheme == "https" else 80)
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        try:
            # POSIX connectors accept legacy short, octal, and hex IPv4 spellings.
            ip = ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return host, port
    if isinstance(ip, ipaddress.IPv6Address):
        ip = ip.ipv4_mapped or ip
    host = "localhost" if ip.is_loopback else str(ip)
    return host, port


# Only audited presentation endpoints can use the shared app. In particular, a
# '/v1/' prefix is never sufficient to make a route public.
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


async def _preview_session(scope: Scope, receive: Receive, send: Send) -> None:
    if scope["query_string"] or scope["ear_api.body"]:
        raise GatewayError(422, "invalid_input")
    await response({"test_no_auth": False, "multiuser_preview": True})(scope, receive, send)


async def _recording_entry(scope: Scope, receive: Receive, send: Send) -> None:
    # A new page cannot inherit a credential from the results shell's JS memory.
    await RedirectResponse("/results/?view=module&item=recording", status_code=307)(
        scope, receive, send
    )


def create_multiuser_app(settings: MultiuserSettings) -> ASGIApp:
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
    accounts = []
    for account in settings.accounts:
        token = account.bindings[0].token
        assert token is not None  # Validated by MultiuserSettings.
        digest = hashlib.sha256(token.get_secret_value().encode("ascii")).digest()
        accounts.append(
            (digest, create_app(account, user_modules=user_modules, installed_catalog=packaged))
        )

    # Reuse trusted packaged presentation only. The public routes below cannot
    # reach an account or its Storage, even when account capabilities differ.
    neutral = settings.accounts[0].model_copy(
        update={
            "chat_evidence_read": False,
            "source_evidence_read": False,
            "recording_intake_root": None,
            "recording_intake_owner": None,
            "recording_upload_trial_capacity": None,
        }
    )
    public = create_app(neutral, installed_catalog=packaged)
    preview_session = Boundary(_preview_session, neutral)
    origin = neutral.public_origin
    assert origin is not None  # Validated by MultiuserSettings.
    expected_host = httpx.URL(origin).netloc
    origins = ([], [origin.rstrip("/").encode("ascii")])
    public_recording_entry = Boundary(_recording_entry, neutral)

    @asynccontextmanager
    async def lifespan(_router):
        async with AsyncExitStack() as stack:
            for app in (public, *(app for _, app in accounts)):
                await stack.enter_async_context(app.router.lifespan_context(app))
            yield

    lifecycle = Router(lifespan=lifespan)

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
        headers = [(k.lower(), v) for k, v in raw if k.lower() in _REQUEST_HEADERS]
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
        digest = None
        if len(supplied) == 1 and re.fullmatch(rb"Bearer [A-Za-z0-9_-]{43}", supplied[0]):
            digest = hashlib.sha256(supplied[0][7:]).digest()

        # Exact worker paths and a separate credential table. Neither application
        # receives the other realm's Authorization header, even on public routes.
        if path in WORKER_PATHS:
            if not workers:
                await reject(404, "not_found")
                return
            worker_app = None
            if digest is not None:
                for expected, candidate in workers:
                    if hmac.compare_digest(expected, digest):
                        worker_app = candidate
            if worker_app is None:
                await reject(401, "unauthenticated")
                return
            worker_headers = [(k, v) for k, v in headers if k != b"authorization"]
            await worker_app({**scope, "headers": worker_headers}, receive, no_cookies)
            return

        selected = None
        if supplied:
            if digest is not None:
                for expected, account_app in accounts:
                    if hmac.compare_digest(expected, digest):
                        selected = account_app
            if selected is None:
                await reject(401, "unauthenticated")
                return

        method = scope["method"]
        if method == "GET" and path == "/v1/session":
            target = selected if selected is not None else preview_session
        elif method == "GET" and path in _PUBLIC_GET:
            target = selected if path == "/v1/web-views" and selected is not None else public
        elif method == "GET" and path == "/recording-upload/" and neutral.static_dir is not None:
            target = public_recording_entry
        elif method in {"GET", "HEAD"} and (
            _STATIC.fullmatch(path) or _MODULE_ASSET.fullmatch(path)
        ):
            target = public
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
        if target is not selected:
            headers = [(k, v) for k, v in headers if k != b"authorization"]
        await target({**scope, "headers": headers}, receive, no_cookies)

    return dispatch
