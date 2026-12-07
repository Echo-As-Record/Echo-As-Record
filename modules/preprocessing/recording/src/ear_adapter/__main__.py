"""② 命令行：内存试运行、远程单轮导入、常驻扫描。凭据只读取环境变量。"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import urllib.error
from functools import partial
from pathlib import Path
from threading import Event

from ear_collect_legacy.selection import InvalidCaptureSelection, capture_selection
from ear_collect_legacy.source import (
    AudioAccessError,
    HttpEarSource,
    InboxAudioLocator,
    SourceProtocolError,
    SourceUnavailable,
)
from ear_contracts.module_policy import policy_enabled
from ear_module_sdk.cli import emit_event, polling_interval
from ear_storage_client import InvalidRequest, MemoryStorage, PermissionDenied, StorageError
from ear_storage_client.remote import RemoteStorageClient
from ear_storage_client.remote_errors import AuthenticationError, ProtocolError, ServiceUnavailable

from ear_adapter._audio_config import AdapterConfig
from ear_adapter.runtime import Failed, Runner, configure_logging

_emit = partial(emit_event, "adapter")


def _legacy_material_command(args: argparse.Namespace, selected: tuple[str, ...]) -> int:
    # Keep the compatibility entry points independent of optional queue initialization/imports.
    from ear_materials import Inbox, MaterialRejected, MaterialUnavailable, Receipt

    from ear_adapter.legacy_material import LegacyMaterialHandoff, validate_source_id

    accepting = args.command == "material-accept"
    required = ["EAR_ADAPTER_STORAGE_URL", "EAR_ADAPTER_STORAGE_TOKEN"]
    if accepting:
        required += ["EAR_ADAPTER_EAR_URL", "EAR_ADAPTER_EAR_TOKEN"]
    else:
        required += ["EAR_ADAPTER_DATA_ROOT"]
    if any(not os.environ.get(name) for name in required):
        _emit("configuration_error", reason="需要环境变量 " + ", ".join(required))
        return 2
    remote: RemoteStorageClient | None = None
    try:
        validate_source_id(args.source_id)
        config = (
            AdapterConfig()
            if accepting
            else AdapterConfig(data_root=Path(os.environ["EAR_ADAPTER_DATA_ROOT"]).expanduser())
        )
        if not accepting and not config.data_root.is_absolute():
            raise MaterialRejected("legacy audio root must be absolute")
        inbox = Inbox(args.materials_root)
        remote = RemoteStorageClient(
            os.environ["EAR_ADAPTER_STORAGE_TOKEN"],
            os.environ["EAR_ADAPTER_STORAGE_URL"],
            module="adapter",
        )
        handoff = LegacyMaterialHandoff(inbox, args.source_id, remote, config)
        status = 0
        if accepting:
            source = HttpEarSource(
                os.environ["EAR_ADAPTER_EAR_URL"], os.environ["EAR_ADAPTER_EAR_TOKEN"]
            )
            for capture_id in selected:
                receipt = handoff.accept(capture_id, source)
                if isinstance(receipt, Receipt):
                    _emit(
                        "material_receipt",
                        state=receipt.state,
                        id=receipt.id,
                        duplicate=receipt.duplicate,
                    )
                    status |= int(receipt.state == "rejected")
                else:
                    _emit("material_receipt", state=receipt)
                    status |= int(receipt != "unchanged")
        else:
            locator = InboxAudioLocator(config.data_root)
            for capture_id in selected:
                state = handoff.deliver_once(capture_id, locator)
                _emit("material_delivery", state=state)
                status |= int(state not in {"dispatched", "idle"})
        return status
    except (ServiceUnavailable, SourceUnavailable, MaterialUnavailable) as exc:
        _emit("material_unavailable", error=type(exc).__name__)
        return 1
    except (
        MaterialRejected,
        SourceProtocolError,
        AudioAccessError,
        StorageError,
        urllib.error.HTTPError,
        ValueError,
        RuntimeError,
    ) as exc:
        _emit("configuration_error", error=type(exc).__name__)
        return 2
    finally:
        if remote is not None:
            remote.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ear-adapter")
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv == ["--dry-run"]:
        argv = ["dry-run"]  # legacy alias；新脚本使用 dry-run。
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("dry-run", "once", "run"):
        subparser = commands.add_parser(command)
        subparser.add_argument("--capture-id", action="append", default=None)
        if command == "run":
            subparser.add_argument("--interval", type=polling_interval, default=60.0)
    managed = commands.add_parser(
        "module-once", help="run selected legacy captures via the Ear module policy"
    )
    managed.add_argument("--module-state-dir", required=True, type=Path)
    managed.add_argument("--capture-id", action="append", required=True)
    for command, help_text in (
        ("material-accept", "durably accept raw Evidence for selected captures; do not deliver"),
        ("material-deliver", "deliver one pending item per selected capture; do not fetch"),
    ):
        subparser = commands.add_parser(
            command,
            help=help_text,
            description=help_text,
            epilog=(
                "Use an existing operator-owned 0700 inbox and the same source ID and Storage "
                "instance for both steps. Delivery uses the existing read-only audio root, "
                "not the old Ear API. Neither command runs recognition or lists captures."
            ),
        )
        subparser.add_argument("--module-state-dir", required=True, type=Path)
        subparser.add_argument("--capture-id", action="append", required=True)
        subparser.add_argument("--materials-root", required=True, type=Path)
        subparser.add_argument(
            "--source-id", required=True, help="Trusted stable source instance ID"
        )
    args = parser.parse_args(argv)
    try:
        selected = capture_selection(args.capture_id)
    except InvalidCaptureSelection:
        _emit("configuration_error", reason="capture ID 必须是非空安全标识")
        return 2
    if args.command in {"module-once", "material-accept", "material-deliver"}:
        try:
            enabled = policy_enabled(args.module_state_dir, "legacy_ear")
        except (OSError, ValueError, RecursionError):
            _emit("module_policy_unavailable")
            return 2
        if not enabled:
            _emit("legacy_ear_disabled")
            return 2
        if args.command != "module-once":
            assert selected is not None
            return _legacy_material_command(args, selected)
        args.command = "once"
    required = ["EAR_ADAPTER_EAR_URL", "EAR_ADAPTER_EAR_TOKEN", "EAR_ADAPTER_COLLECTION_CHANNEL_ID"]
    if args.command != "dry-run":
        required += ["EAR_ADAPTER_STORAGE_URL", "EAR_ADAPTER_STORAGE_TOKEN"]
    if any(not os.environ.get(name) for name in required):
        _emit("configuration_error", reason="需要环境变量 " + ", ".join(required))
        return 2
    data_root = Path(os.environ.get("EAR_ADAPTER_DATA_ROOT", "~/.octopus/local")).expanduser()
    config = AdapterConfig(
        data_root=data_root,
        collection_channel_id=os.environ["EAR_ADAPTER_COLLECTION_CHANNEL_ID"],
    )
    configure_logging()
    stop = Event()
    previous = {}
    remote: RemoteStorageClient | None = None
    if args.command == "run":
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.signal(sig, lambda *_: stop.set())
    try:
        while not stop.is_set():
            try:
                if args.command == "dry-run":
                    storage = MemoryStorage().client("adapter")
                else:
                    remote = RemoteStorageClient(
                        os.environ["EAR_ADAPTER_STORAGE_TOKEN"],
                        os.environ["EAR_ADAPTER_STORAGE_URL"],
                        module="adapter",
                    )
                    storage = remote
                runner = Runner(
                    source=HttpEarSource(
                        os.environ["EAR_ADAPTER_EAR_URL"], os.environ["EAR_ADAPTER_EAR_TOKEN"]
                    ),
                    storage=storage,
                    locator=InboxAudioLocator(data_root),
                    config=config,
                    delivery_db=Path(path).expanduser()
                    if (path := os.getenv("EAR_ADAPTER_DELIVERY_DB"))
                    else None,
                )
                while not stop.is_set():
                    report = runner.run_once(capture_ids=selected, should_stop=stop.is_set)
                    if args.command == "dry-run":
                        rescan = Runner(
                            source=runner.source,
                            storage=storage,
                            locator=runner.locator,
                            config=config,
                        ).run_once(capture_ids=selected)
                        print(
                            json.dumps(
                                {"first": report.summary(), "rescan": rescan.summary()},
                                ensure_ascii=False,
                                indent=2,
                            )
                        )
                        return 0
                    _emit("scan", **report.summary())
                    if args.command == "once":
                        return int(
                            bool(
                                report.source_error
                                or report.storage_error
                                or any(isinstance(o, Failed) for o in report.outcomes)
                            )
                        )
                    stop.wait(args.interval)
            except ServiceUnavailable:
                # SDK 构造时也会请求 identity/registry；启动期间掉线同样重试。
                _emit("scan", storage_error="① 暂时不可用")
                if args.command != "run":
                    return 1
                stop.wait(args.interval)
            finally:
                if remote is not None:
                    remote.close()
                    remote = None
    except (
        AuthenticationError,
        PermissionDenied,
        InvalidRequest,
        ProtocolError,
        SourceProtocolError,
        AudioAccessError,
        InvalidCaptureSelection,
        urllib.error.HTTPError,
    ) as exc:
        # 不记录异常正文、URL 或 HTTP body，避免配置凭据被带入日志。
        _emit(
            "configuration_error",
            error=type(exc).__name__,
            reason="检查身份、adapter 七种原始类型 read_types、旧 Ear 授权及服务配置",
        )
        return 2
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
