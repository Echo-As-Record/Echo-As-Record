from __future__ import annotations

import json
import os
import stat
import time
from collections.abc import Callable
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Any, BinaryIO

import httpx
import pytest
from ear_contracts import DataChanged, Event, new_id
from ear_contracts.source_material import Material
from ear_materials import Delivery, MaterialRejected, MaterialUnavailable, Policy, Route
from ear_module_sdk import InteractionUnavailable, ModuleContext, ModuleInteractions
from ear_storage_client import (
    AuthenticationError,
    Context,
    Create,
    MarkProcessed,
    Page,
    PermissionDenied,
    ProtocolError,
    Query,
    ServiceUnavailable,
    WriteResult,
)
from ear_storage_client.wire import decode_request, encode_read_result, encode_result

MODULE = "sample"
STORAGE = "https://storage.example.invalid"
GATEWAY = "https://gateway.example.invalid"
TOKEN = "t" * 43
SOURCE = "sample:collector"
TARGET = "sample_processor"


class Transport(httpx.MockTransport):
    closed = False

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch):
    def install(handler: Callable[[httpx.Request], httpx.Response]) -> list[Transport]:
        clients: list[Transport] = []

        def make(*, retries: int) -> Transport:
            assert retries == 0

            def with_auth(request: httpx.Request) -> httpx.Response:
                assert request.headers["Authorization"] == f"Bearer {TOKEN}"
                return handler(request)

            clients.append(Transport(with_auth))
            return clients[-1]

        monkeypatch.setattr(httpx, "HTTPTransport", make)
        return clients

    return install


def identity(request: httpx.Request) -> httpx.Response:
    assert (request.method, str(request.url)) == ("GET", STORAGE + "/v1/identity")
    return httpx.Response(200, json={"codec": 1, "module": MODULE})


def connect(**options: Any) -> ModuleContext:
    return ModuleContext.connect(MODULE, storage_url=STORAGE, storage_token=TOKEN, **options)


@pytest.mark.parametrize(
    ("status", "payload", "error"),
    [
        (200, {"codec": 1, "module": "other"}, PermissionDenied),
        (200, {"codec": 1, "module": None}, ProtocolError),
        (401, {}, AuthenticationError),
        (403, {}, PermissionDenied),
        (503, {}, ServiceUnavailable),
    ],
)
def test_identity_fails_before_opening_optional_capabilities(
    wire, tmp_path: Path, status: int, payload: dict[str, Any], error: type[Exception]
) -> None:
    def reject(request: httpx.Request) -> httpx.Response:
        identity(request)
        return httpx.Response(status, json=payload)

    runtime = tmp_path.resolve() / MODULE
    runtime.mkdir()
    clients = wire(reject)
    with pytest.raises(error) as caught:
        connect(
            gateway_url=GATEWAY,
            material_root=tmp_path,
            material_target=TARGET,
            runtime_directory=runtime,
        )
    assert TOKEN not in str(caught.value)
    assert len(clients) == 1 and clients[0].closed
    assert list(tmp_path.iterdir()) == [runtime] and not list(runtime.iterdir())


def test_optional_capabilities_and_no_environment_discovery(wire, monkeypatch) -> None:
    clients = wire(identity)
    monkeypatch.setenv("EAR_GATEWAY_URL", GATEWAY)
    monkeypatch.setenv("EAR_STORAGE_TOKEN", TOKEN)
    monkeypatch.setenv("EAR_INTERACTION_DIRECTORY", "/not-configured/interactions")
    monkeypatch.setenv("EAR_RUNTIME_DIRECTORY", f"/not-configured/{MODULE}")
    with pytest.raises(AuthenticationError):
        ModuleContext.connect(MODULE, storage_url=STORAGE, storage_token="")
    with connect() as ctx:
        assert ctx.module_id == MODULE
        assert (
            ctx.models is ctx.material_sender is ctx.material_consumer is ctx.interactions is None
        )
        assert TOKEN not in repr(ctx)
        with pytest.raises(RuntimeError, match="heartbeat is not configured"):
            ctx.report_ready()
    ctx.close()
    assert len(clients) == 1 and clients[0].closed


def test_gateway_uses_explicit_endpoint_and_closes_on_partial_setup_failure(
    wire, tmp_path: Path
) -> None:
    call_id = new_id()

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/identity":
            return identity(request)
        assert (request.method, str(request.url)) == ("POST", GATEWAY + "/v1/complete")
        body = json.loads(request.content)
        assert (body["module"], body["call_id"]) == (MODULE, call_id)
        return httpx.Response(
            200, json={"call_id": call_id, "record_saved": True, "output": {"result": "sample"}}
        )

    clients = wire(handle)
    with connect(gateway_url=GATEWAY) as ctx:
        assert ctx.models is not None
        assert ctx.models.complete(
            dict(
                call_id=call_id,
                module=MODULE,
                purpose="test",
                root_feedback_id="system",
                depth=0,
                data={},
            )
        ) == {"result": "sample"}
    with pytest.raises(MaterialUnavailable):
        connect(gateway_url=GATEWAY, material_root=tmp_path / "missing", material_target=TARGET)
    assert len(clients) == 4 and all(client.closed for client in clients)


def test_storage_query_and_durable_processing_delegate_to_storage_wire(wire) -> None:
    query = Query("sample_result")
    consumer = "sample.worker"
    event = DataChanged(
        event_id=new_id(),
        occurred_at=datetime(2026, 1, 1, tzinfo=UTC),
        data_type="sample_input",
        data_id=new_id(),
        operation="created",
        new_version=1,
        old_version=None,
        root_feedback_id="system",
        depth=0,
        skip_history=False,
    )
    delivery_token = "d" * 43
    request_id = new_id()
    ops = [Create(query.data_type, new_id(), {}), MarkProcessed(consumer, event.event_id)]
    calls: list[str] = []
    processed = False

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal processed
        path = request.url.path
        if path == "/v1/identity":
            return identity(request)
        assert request.url.host == "storage.example.invalid" and request.method == "POST"
        body = json.loads(request.content)
        if path.startswith("/v1/consumers/"):
            assert body["consumer"] == consumer
        if path == "/v1/read":
            method = body["method"]
            calls.append(method)
            if method == "query":
                assert body["args"]["query"]["data_type"] == query.data_type
                return httpx.Response(200, text=encode_read_result(method, Page((), None)))
            assert method == "is_processed"
            assert body["args"] == {"consumer": consumer, "event_id": event.event_id}
            return httpx.Response(200, text=encode_read_result(method, processed))
        operation = path.rsplit("/", 1)[1]
        calls.append(operation)
        if operation == "register":
            assert body["event_types"] == ["data_changed"] and body["from_beginning"] is False
            return httpx.Response(200, json={"codec": 1, "status": "ready"})
        if operation == "fetch":
            return httpx.Response(
                200,
                json={
                    "codec": 1,
                    "status": "delivery",
                    "delivery": {
                        "event": event.model_dump(mode="json"),
                        "delivery_token": delivery_token,
                    },
                },
            )
        if operation == "batches":
            assert not processed and body.pop("request_id") == request_id
            assert decode_request(json.dumps(body)) == (tuple(ops), Context.of(event))
            processed = True
            return httpx.Response(200, text=encode_result(WriteResult(batch_id=new_id())))
        assert operation == "ack" and processed and body["delivery_token"] == delivery_token
        return httpx.Response(200, json={"codec": 1, "status": "acked"})

    wire(handle)
    with connect() as ctx:
        assert ctx.storage.query(query) == Page((), None)

        def process(delivered: Event) -> None:
            assert delivered == event
            ctx.storage.write(ops, Context.of(delivered), request_id=request_id).check()

        ctx.storage.subscribe(consumer, process, event_types=["data_changed"])
        assert ctx.storage.poll_once(consumer) == 1
    with connect() as ctx:
        ctx.storage.subscribe(
            consumer,
            lambda _: pytest.fail("reprocessed committed event"),
            event_types=["data_changed"],
        )
        assert ctx.storage.run_until_idle(max_deliveries=1) == 1
    assert calls == [
        "query",
        "register",
        "fetch",
        "is_processed",
        "batches",
        "ack",
        "register",
        "fetch",
        "is_processed",
        "ack",
    ]


@pytest.mark.parametrize(
    "options",
    [
        {"material_source": SOURCE},
        {"material_source": "../invalid", "material_policy": Policy([])},
        {"material_policy": Policy([])},
        {"material_target": "../invalid"},
        {},
    ],
)
def test_incomplete_or_unsafe_material_configuration_has_no_effect(
    wire, tmp_path: Path, options: dict[str, Any]
) -> None:
    clients = wire(lambda _: pytest.fail("invalid config should fail before any requests"))
    with pytest.raises(ValueError):
        connect(material_root=tmp_path, **options)
    assert not clients and not list(tmp_path.iterdir())


def test_embedded_sender_and_consumer_bind_to_operator_policy(wire, tmp_path: Path) -> None:
    wire(identity)
    root = tmp_path.resolve()
    root.chmod(0o700)
    material = Material(
        kind="sample_text",
        version=1,
        material_id="example",
        captured_at="2026-01-01T00:00:00Z",
        media_type="text/plain",
    )
    policy = Policy(
        [Route(source=SOURCE, kind=material.kind, versions=(1,), target=TARGET, max_bytes=16)]
    )
    with connect(material_root=root, material_source="other", material_policy=policy) as ctx:
        assert ctx.material_sender is not None
        with pytest.raises(MaterialRejected, match="unconfigured material route"):
            ctx.material_sender.accept(material, BytesIO(b"sample"))
    with connect(material_root=root, material_source=SOURCE, material_policy=policy) as ctx:
        assert ctx.material_sender is not None and ctx.material_consumer is None
        receipt = ctx.material_sender.accept(material, BytesIO(b"sample"))
        assert receipt.state == "accepted" and not receipt.duplicate
        assert ctx.material_sender.accept(material, BytesIO(b"sample")).duplicate
    with connect(material_root=root, material_target="other") as ctx:
        assert ctx.material_consumer is not None
        assert ctx.material_consumer.deliver_once(lambda *_: pytest.fail("wrong target")) == "idle"
    with connect(material_root=root, material_target=TARGET) as ctx:
        assert ctx.material_sender is None and ctx.material_consumer is not None

        def accept(delivery: Delivery, stream: BinaryIO) -> None:
            assert (delivery.id, delivery.source, delivery.target) == (receipt.id, SOURCE, TARGET)
            assert stream.read() == b"sample"

        assert ctx.material_consumer.deliver_once(accept) == "dispatched"
        assert ctx.material_consumer.deliver_once(accept) == "idle"


@pytest.fixture
def runtime_directory(tmp_path: Path) -> Path:
    leaf = tmp_path.resolve() / MODULE
    leaf.mkdir()
    return leaf


def test_heartbeat_is_explicit_atomic_and_preserved_on_close(wire, runtime_directory: Path) -> None:
    wire(identity)
    ready = runtime_directory / "ready"
    with connect(runtime_directory=runtime_directory) as ctx:
        assert not list(runtime_directory.iterdir())
        ctx.report_ready()
        info = ready.lstat()
        assert stat.S_ISREG(info.st_mode)
        assert stat.S_IMODE(info.st_mode) == 0o644
        assert info.st_size == 0
        assert list(runtime_directory.iterdir()) == [ready]
        os.utime(ready, (1, 1))
    stale = ready.lstat()
    assert stale.st_mtime == 1

    with connect(runtime_directory=runtime_directory) as ctx, ready.open("rb") as previous:
        assert ready.stat().st_mtime_ns == stale.st_mtime_ns
        ctx.report_ready()
        fresh = ready.lstat()
        assert fresh.st_ino != os.fstat(previous.fileno()).st_ino
        assert os.fstat(previous.fileno()).st_mtime_ns == stale.st_mtime_ns
        assert stat.S_ISREG(fresh.st_mode) and fresh.st_size == 0
        assert abs(time.time() - fresh.st_mtime) < 5
        assert list(runtime_directory.iterdir()) == [ready]
    assert ready.stat().st_mtime_ns == fresh.st_mtime_ns


@pytest.mark.parametrize(
    "invalid", ["relative", "wrong_leaf", "dotdot", "double_root", "missing", "file", "string"]
)
def test_heartbeat_requires_a_provisioned_canonical_module_directory(
    wire, runtime_directory: Path, invalid: str
) -> None:
    clients = wire(identity)
    other = runtime_directory.parent / "other"
    other.mkdir()
    (other / MODULE).write_text("not a directory")
    directory = {
        "relative": Path(MODULE),
        "wrong_leaf": other,
        "dotdot": other / ".." / MODULE,
        "double_root": Path("/" + str(runtime_directory)),
        "missing": runtime_directory / MODULE,
        "file": other / MODULE,
        "string": str(runtime_directory),
    }[invalid]
    with pytest.raises(ValueError, match="runtime_directory"):
        connect(runtime_directory=directory)
    assert len(clients) == 1 and clients[0].closed
    assert not list(runtime_directory.iterdir())


@pytest.mark.parametrize("link_is_leaf", [False, True])
def test_heartbeat_rejects_symlinked_runtime_paths(
    wire, runtime_directory: Path, link_is_leaf: bool
) -> None:
    wire(identity)
    aliases = runtime_directory.parent / "aliases"
    if link_is_leaf:
        aliases.mkdir()
        (aliases / MODULE).symlink_to(runtime_directory, target_is_directory=True)
    else:
        aliases.symlink_to(runtime_directory.parent, target_is_directory=True)
    with pytest.raises(ValueError, match="without symlinks"):
        connect(runtime_directory=aliases / MODULE)
    assert not list(runtime_directory.iterdir())


def test_heartbeat_rechecks_runtime_path_on_report(wire, runtime_directory: Path) -> None:
    wire(identity)
    with connect(runtime_directory=runtime_directory) as ctx:
        moved = runtime_directory.with_name("moved")
        runtime_directory.rename(moved)
        runtime_directory.symlink_to(moved, target_is_directory=True)
        with pytest.raises(ValueError, match="without symlinks"):
            ctx.report_ready()
    assert not list(moved.iterdir())


@pytest.mark.parametrize("marker_type", ["symlink", "dangling_symlink", "directory"])
def test_heartbeat_rejects_a_nonregular_marker(
    wire, runtime_directory: Path, marker_type: str
) -> None:
    wire(identity)
    target = runtime_directory.parent / "untouched"
    ready = runtime_directory / "ready"
    if marker_type == "directory":
        ready.mkdir()
    else:
        if marker_type == "symlink":
            target.write_bytes(b"other file")
        ready.symlink_to(target)
    original = ready.lstat()
    with (
        connect(runtime_directory=runtime_directory) as ctx,
        pytest.raises(ValueError, match="regular file"),
    ):
        ctx.report_ready()
    assert ready.lstat() == original
    assert list(runtime_directory.iterdir()) == [ready]
    if marker_type == "symlink":
        assert target.read_bytes() == b"other file"
    else:
        assert not target.exists()


@pytest.mark.parametrize("operation", ["fchmod", "replace"])
def test_heartbeat_cleans_up_temp_on_error(
    wire, runtime_directory: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    wire(identity)
    ready = runtime_directory / "ready"

    def fail(*_args: object, **_kwargs: object) -> None:
        raise OSError("simulated publication failure")

    with connect(runtime_directory=runtime_directory) as ctx:
        ctx.report_ready()
        original = ready.lstat()
        with monkeypatch.context() as patch:
            patch.setattr(os, operation, fail)
            with pytest.raises(OSError, match="simulated publication failure"):
                ctx.report_ready()
        assert list(runtime_directory.iterdir()) == [ready]
        assert ready.lstat() == original


def test_material_only_collector_uses_no_storage_identity(wire, tmp_path: Path) -> None:
    clients = wire(lambda _: pytest.fail("material-only collector must not use the network"))
    inbox = tmp_path.resolve() / "inbox"
    inbox.mkdir(mode=0o700)
    runtime = tmp_path.resolve() / MODULE
    runtime.mkdir()
    with ModuleContext.connect(
        MODULE,
        material_root=inbox,
        material_source=SOURCE,
        material_policy=Policy([]),
        runtime_directory=runtime,
    ) as ctx:
        assert ctx.material_sender is not None and ctx.models is None
        with pytest.raises(RuntimeError, match="Storage is not configured"):
            _ = ctx.storage
        ctx.report_ready()
        assert (runtime / "ready").is_file()
    assert not clients


@pytest.mark.parametrize(
    "options", [{"storage_url": STORAGE}, {"storage_token": TOKEN}, {"gateway_url": GATEWAY}, {}]
)
def test_storage_credentials_are_paired(wire, options: dict[str, Any]) -> None:
    clients = wire(lambda _: pytest.fail("configuration must be checked before any network call"))
    with pytest.raises(ValueError):
        ModuleContext.connect(MODULE, **options)
    assert not clients


def test_interaction_only_worker_uses_operator_binding_without_network(
    wire, tmp_path: Path
) -> None:
    clients = wire(lambda _: pytest.fail("interaction-only worker must not use the network"))
    directory = tmp_path.resolve() / "interactions"
    directory.mkdir(mode=0o700)
    with ModuleContext.connect(MODULE, interaction_directory=directory) as ctx:
        assert not list(directory.iterdir())  # Connecting creates no persistence or readiness.
        assert ctx.interactions is not None and ctx.models is None
        with pytest.raises(RuntimeError, match="Storage is not configured"):
            _ = ctx.storage
        parent = ModuleInteractions(directory)
        parent.initialize({"volume": 1})
        assert ctx.interactions.settings() == {"revision": 1, "values": {"volume": 1}}
    with ModuleContext.connect(MODULE, interaction_directory=directory) as ctx:
        assert ctx.interactions is not None and ctx.interactions.settings() == parent.settings()
    assert not clients


def test_interaction_setup_failure_closes_existing_clients(wire, tmp_path: Path) -> None:
    clients = wire(identity)
    with pytest.raises(InteractionUnavailable):
        connect(interaction_directory=tmp_path.resolve() / "not-provisioned")
    assert len(clients) == 1 and clients[0].closed
