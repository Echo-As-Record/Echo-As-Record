"""Trusted recording module adapter. Never hand an inbox to an inference process."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import select
import stat
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    import httpx
    from ear_materials import Inbox
    from ear_module_sdk.lifecycle import ModuleContext

    from ear_adapter.native_worker_cli import Settings, _Shutdown
    from ear_adapter.recording_intake import RecordingIntake


@dataclass(frozen=True, slots=True, repr=False)
class RecordingPublication:
    """Compatibility port for the existing single-writer spool and frozen receipts.

    Only this explicitly granted port retains the original account layout; never
    pass the root or publishing identity through to an inference child.
    """

    lane: Path
    url: str
    token: str = field(repr=False)
    transport: Callable[[], httpx.BaseTransport]


NEEDS_POLICY_PROJECTION = True
APPLY_STATUS = "scheduled_placement"
_TAG = "user.ear-recording-v1"
_DB = "intake.sqlite3"


def mount_http(app, **bindings):
    # No API or FastAPI dependency when installed in a headless runtime.
    from ear_adapter.http_routes import mount

    return mount(app, **bindings)


def open_intake(root: Path) -> RecordingIntake:
    from ear_adapter.recording_intake import RecordingIntake

    return RecordingIntake(root)


def provision(root: Path, *, fresh: bool) -> None:
    """Provisioning isn't authorization to process a pre-existing backlog."""
    from ear_adapter.recording_intake import RecordingIntake

    intake = RecordingIntake(root, create=fresh)
    if fresh:
        intake.arm_new_uploads()
    intake._cutover()


def bind_release(root: Path, options: dict) -> dict:
    from ear_adapter.bundled import Bundle

    return Bundle(root, options)


def readiness(root: Path) -> bool:
    from ear_adapter.bundled import health
    from ear_adapter.recording_intake import RecordingIntake

    return (health(root) or {}).get("state") == "ready" or RecordingIntake.ready_at(root)


def _lane(root: Path, subject: str) -> Path:
    from ear_adapter.native_worker_cli import _private_directory

    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", subject)
        or not root.is_absolute()
        or root.name != "spool"
        or root.parent.name != subject
    ):
        raise ValueError
    _private_directory(root)
    _private_directory(root.parent / "worker-policy")
    return _private_directory(root.parent)


def _allowed(lane: Path) -> bool:
    # The legacy policy reader also accepts v1's implicit allow. A newly
    # activated module requires explicit affirmative, current-format projection.
    from ear_adapter.native_channels import _parent, _parse_manifest, _pin

    with (
        _parent(lane / "worker-policy", ()) as (fd, chain),
        _pin(fd, chain, "module-center-state.json", limit=4096) as policy,
    ):
        if policy.before.st_uid != os.geteuid() or stat.S_IMODE(policy.before.st_mode) != 0o600:
            raise ValueError
        data = _parse_manifest(policy.read_manifest())
        return (
            type(data.get("version")) is int
            and data["version"] == 3
            and data.get("recording_upload_enabled") is True
        )


def _pin_store(path: Path, *, create: bool) -> list[int | str]:
    # Never open/close another descriptor of a SQLite file (POSIX locks).
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
    ):
        raise ValueError
    if create:
        os.setxattr(path, _TAG, secrets.token_bytes(32), os.XATTR_CREATE, follow_symlinks=False)
    generation = os.getxattr(path, _TAG, follow_symlinks=False)
    if len(generation) != 32:
        raise ValueError
    return [info.st_dev, info.st_ino, generation.hex()]


def _boundary(
    root: Path, subject: str, inbox: Inbox | None, *, create: bool = False, split: bool = False
) -> int:
    """The trusted host fences account deletion and supplies only its verified route.

    Serialize activation per lane. A partial initialization (DB marked without
    a matching lane record) fails closed, never adopts a reinitialized store.
    """
    from ear_adapter.native_channels import _parent, _parse_manifest
    from ear_adapter.native_worker_cli import _private_directory
    from ear_adapter.recording_intake import CutoverRequired, RecordingIntake

    lane = _lane(root, subject)
    if inbox is not None:
        _private_directory(inbox.root)
        if (
            inbox.root != lane / "materials"
            and inbox.root.name != hashlib.sha256(subject.encode("ascii")).hexdigest()
        ):
            raise ValueError
    with _parent(lane, ()) as (fd, _):
        fcntl.flock(fd, (fcntl.LOCK_EX if create else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        try:
            state = _parse_manifest(os.getxattr(fd, _TAG))
        except OSError as error:
            if error.errno != errno.ENODATA:
                raise
            if not create:
                raise CutoverRequired from None
            state = None
        if create and not _allowed(lane):
            raise PermissionError
        fresh = state is None
        path = root / _DB
        if not path.is_file():
            raise ValueError
        intake = RecordingIntake(root, create=False)
        intake._cutover()
        # Existing upload and material streams have independent immutable marks.
        # This transaction is never held through a dispatch or the grant wait.
        with intake._db(write=create) as db:
            maximum = db.execute("SELECT coalesce(max(seq), 0) FROM jobs").fetchone()[0]
            pin = _pin_store(path, create=fresh)
            if state is None:
                state = {"subject": subject, "store": pin, "after": maximum, "materials": None}
            after = state["after"]
            if (
                state["subject"] != subject
                or state["store"] != pin
                or type(after) is not int
                or not 0 <= after <= maximum
            ):
                raise ValueError
            changed = fresh
            if inbox is not None:
                material = state["materials"]
                if material is None and not create:
                    raise CutoverRequired
                maximum = inbox.high_watermark()
                pin = _pin_store(inbox.root / "materials.sqlite3", create=material is None)
                if material is None:
                    state["materials"] = material = {"store": pin, "after": maximum}
                    changed = True
                after = material["after"]
                if material["store"] != pin or type(after) is not int or not 0 <= after <= maximum:
                    raise ValueError
            if create and split:
                intake._install_split(db)
            if changed:
                flags = os.XATTR_CREATE if fresh else os.XATTR_REPLACE
                os.setxattr(fd, _TAG, json.dumps(state).encode(), flags)
                os.fsync(fd)
            return after


def arm(root: Path, *, subject: str, inbox: Inbox | None = None, split: bool = False) -> None:
    """Explicit authorization only; initial device attachment can follow Web activation."""
    _boundary(root, subject, inbox, create=True, split=split)


def audio_route(root: Path, subject: str, options: dict, values: Mapping[str, object]) -> str:
    """Called at admission, before a potentially long wait for the next worker pass."""
    from ear_adapter.bundled import Bundle
    from ear_adapter.material_processing import SELECTIONS
    from ear_adapter.native_channels import _parse_manifest
    from ear_adapter.task_placement import processor_phases

    lane = _lane(root, subject)
    try:
        state = _parse_manifest(os.getxattr(lane, _TAG, follow_symlinks=False))
    except OSError as exc:
        if exc.errno != errno.ENODATA:
            raise
        return "originals"
    if state["subject"] != subject:
        raise ValueError("invalid recording admission")
    if state["materials"] is None:
        return "originals"
    if not isinstance(options, Bundle):
        return "speech"
    phases = processor_phases(values)
    if not phases:
        return "originals"
    return next(k for k, v in SELECTIONS.items() if processor_phases(v) == phases)


def material_intake(root: Path, subject: str, inbox: Inbox) -> RecordingIntake:
    """Verify the existing activation pins before resolving a material receipt."""
    from ear_adapter.recording_intake import RecordingIntake

    _boundary(root, subject, inbox)
    return RecordingIntake(root, create=False)


def dispatch(
    root: Path,
    *,
    subject: str,
    inbox: Inbox,
    processor_settings: Mapping[str, object] | None = None,
    reference: bool = False,
) -> str:
    """Trusted, fenced adapter only; no caller-supplied target or unbound material path."""
    from ear_adapter.material_processing import AUDIO, SELECTIONS, enqueue_audio
    from ear_adapter.recording_intake import RecordingIntake

    after = _boundary(root, subject, inbox)
    intake = RecordingIntake(root, create=False)
    if not _allowed(root.parent):
        return "disabled"
    return inbox.deliver_once(
        "speech",
        lambda job, stream: enqueue_audio(
            intake, job, stream, processor_settings=processor_settings, reference=reference
        ),
        after=after,
        kind=AUDIO,
        variants=tuple(SELECTIONS) if reference else (),
    )


def _settings(raw: bytes, *, bundled: bool = False, npu: bool = False) -> tuple[str, Settings]:
    from dataclasses import replace

    from ear_adapter.native_channels import _parse_manifest
    from ear_adapter.native_worker_cli import _MAX_CONFIG_BYTES, _settings_bytes
    from ear_adapter.task_placement import bind_placement, processor_phases

    frame = _parse_manifest(raw)
    if set(frame) != {
        "version",
        "subject",
        "settings",
        "global_settings",
        "global_revision",
        "account_revision",
    }:
        raise ValueError
    revisions = (frame["global_revision"], frame["account_revision"])
    if (
        type(frame["version"]) is not int
        or frame["version"] != 1
        or not isinstance(frame["global_settings"], dict)
        or not all(type(r) is int and 0 <= r < 2**53 for r in revisions)
    ):
        raise ValueError
    config = json.dumps(frame["settings"]).encode()
    _settings_bytes(config)
    bound = bind_placement(config, frame["global_settings"], revisions, npu=bundled and npu)
    if len(bound) > _MAX_CONFIG_BYTES:
        raise ValueError
    settings = _settings_bytes(bound, npu=bundled and npu)
    if bundled:
        # Placement validation above covers this immutable per-task snapshot.
        values = frame["global_settings"]
        settings = replace(
            settings,
            runnable=processor_phases(values, automatic=True),
            resident=values.get("resident", True),
            split_threshold=float(values.get("split_threshold", 1.0)),
            generation=(
                values.get("dynamic_tokens", True),
                values.get("tokens_per_second", 32),
                values.get("max_new_tokens", 2048),
            ),
        )
    lane = _lane(settings.spool_root, frame["subject"])
    if (
        settings.scratch_dir != lane / "scratch"
        or settings.module_state_dir != lane / "worker-policy"
    ):
        raise ValueError
    return frame["subject"], settings


def _receive(stop: _Shutdown, limit: int) -> bytes:
    # stdin is an unbuffered private pipe. A stopped parent must not leave us
    # asleep indefinitely waiting for a grant, even on a partial frame.
    data = bytearray()
    while not stop.requested and len(data) < limit:
        if not select.select([0], [], [], 0.1)[0]:
            continue
        chunk = os.read(0, limit + 1 - len(data))
        if not chunk:
            break
        data.extend(chunk)
        if b"\n" in chunk:
            if len(data) <= limit and data.index(b"\n") == len(data) - 1:
                return bytes(data)
            break
    return b""


def _once(stop: _Shutdown) -> str:
    from ear_adapter import native_worker_cli as cli
    from ear_adapter.task_placement import ProcessingPaused

    try:
        raw = _receive(stop, cli._MAX_CONFIG_BYTES)
        if stop.requested:
            return "stopped"
        subject, settings = _settings(raw)
    except ProcessingPaused:
        return "disabled"
    except (OSError, ValueError, TypeError, RecursionError, KeyError):
        return "invalid_config"

    def grant() -> bool:
        print('{"status":"awaiting_admission"}', flush=True)
        return _receive(stop, 6) == b"grant\n"

    return _execute(subject, settings, stop, grant)


def _execute(
    subject: str,
    settings: Settings,
    stop: _Shutdown,
    grant: Callable[[], bool],
    transport: Callable[[], httpx.BaseTransport] | None = None,
    *,
    bundled: bool = False,
) -> str:
    from ear_adapter import native_worker_cli as cli

    root = settings.spool_root
    if not _allowed(root.parent):
        return "disabled"
    after = _boundary(root, subject, None)

    def admit() -> bool:
        return (
            not stop.requested
            and grant() is True
            and not stop.requested
            and _allowed(root.parent)
            and _boundary(root, subject, None) == after
        )

    status = cli._run(
        settings,
        stop,
        watch=False,
        admit=admit,
        after=after,
        transport_factory=transport,
        bundled=bundled,
    )
    if status == "refused" and stop.requested:
        return "stopped"
    return status


def publication_profile(options: dict) -> str:
    """Public deployment label only, never a secret or a launcher argument."""
    from ear_contracts.native_audio import NATIVE_ADAPTER_VERSION, NATIVE_PROFILE

    version = options.get("adapter_version")
    prefix = NATIVE_ADAPTER_VERSION + "+"
    if not isinstance(version, str) or not version.startswith(prefix):
        raise ValueError("missing publication profile")
    label = version.removeprefix(prefix)
    if not label or not NATIVE_PROFILE.fullmatch(label + ".g2147483647.a2147483647.cuda-cpu-cpu"):
        raise ValueError("invalid publication profile")
    return label


def _publication(context: ModuleContext) -> RecordingPublication:
    port = context.capabilities["storage.recording_publish"]
    if not isinstance(port, RecordingPublication):
        raise ValueError("missing recording publication binding")
    return port


def needs_first_route(context: ModuleContext) -> bool:
    """An existing material pin cannot authorize recreation of a missing route."""
    from ear_adapter.native_channels import _parse_manifest

    try:
        state = _parse_manifest(
            os.getxattr(_publication(context).lane, _TAG, follow_symlinks=False)
        )
    except OSError as error:
        if error.errno != errno.ENODATA:
            raise
        return True
    return state["materials"] is None


def validate(options: dict) -> None:
    """Validate administrator-owned offline assets, never a caller-selected command."""
    from ear_adapter import native_worker_cli as cli
    from ear_adapter.bundled import Bundle

    if isinstance(options, Bundle):
        for key in ("ffmpeg_path", "ffprobe_path"):
            cli._executable(options[key])
        cli._executable(options["launcher_argv"][0])
        return
    if type(options) is not dict or set(options) != {
        "offline_isolated",
        "adapter_version",
        "launcher_argv",
        "ffmpeg_path",
        "ffprobe_path",
        "offline_sockets",
    }:
        raise ValueError("invalid recording options")
    try:
        argv = options["launcher_argv"]
        if (
            options["offline_isolated"] is not True
            or not cli._PROFILE.fullmatch(cli._text(options["adapter_version"], 160))
            or type(argv) is not list
            or not (
                argv == ["/opt/ear-c32/offline/recognize"]
                or (len(argv) == 2 and argv[1] == "--ear-task-settings")
            )
        ):
            raise ValueError
        for path in (argv[0], options["ffmpeg_path"], options["ffprobe_path"]):
            cli._executable(path)
        for path in cli._socket_paths(options["offline_sockets"]):
            cli._private_directory(path.parent)
    except (OSError, ValueError, RuntimeError):
        raise ValueError("invalid recording options") from None


def activate(context: ModuleContext, inbox: Inbox | None = None) -> None:
    """Trusted host holds the account admission fence during activation."""
    if context.stopping():
        raise PermissionError
    from ear_adapter.bundled import Bundle

    arm(
        _publication(context).lane / "spool",
        subject=context.subject,
        inbox=inbox,
        split=isinstance(context.options, Bundle),
    )


def receive(context: ModuleContext, inbox: Inbox) -> str:
    """Called under the same fence, without sharing the inbox with run()."""
    if context.stopping():
        return "stopped"
    from ear_adapter.bundled import Bundle

    processor_settings = context.global_settings if isinstance(context.options, Bundle) else None
    return dispatch(
        _publication(context).lane / "spool",
        subject=context.subject,
        inbox=inbox,
        processor_settings=processor_settings,
        reference=processor_settings is not None
        and "material.recording_audio" in context.capabilities,
    )


def run(context: ModuleContext) -> str:
    """One in-process portable pass. No signal handlers, CLI, TCP fallback or logging changes."""
    from ear_adapter import native_worker_cli as cli
    from ear_adapter.material_processing import reference_reader
    from ear_adapter.recording_intake import CutoverRequired, ReferenceReader, WorkerBusy
    from ear_adapter.task_placement import processor_phases

    try:
        if context.stopping():
            return "stopped"
        try:
            publication = _publication(context)
            if (
                sys.platform != "linux"
                or not callable(publication.transport)
                or not callable(context.admit)
            ):
                raise ValueError
            # Freeze nested launcher/socket options before validating; the host
            # may reload configuration concurrently with this account task.
            from ear_adapter.bundled import Bundle, report

            bundle = context.options if isinstance(context.options, Bundle) else None
            options = json.loads(json.dumps(context.options, allow_nan=False))
            validate(bundle if bundle is not None else options)
            preferences = context.global_settings
            if preferences.get("auto_process", True) is False or (
                bundle is not None and not processor_phases(preferences, automatic=True)
            ):
                # Activation and receive are independent. Do not preflight, recover,
                # claim, or open a publishing transport while processing is paused.
                report(publication.lane / "spool", "paused")
                return "disabled"
            if bundle is not None:
                preferences = bundle.prepare(
                    publication.lane / "spool",
                    cli._private_directory(publication.lane / "scratch"),
                    preferences,
                )
            frame = {
                "version": 1,
                "subject": context.subject,
                "settings": options
                | {
                    "spool_root": str(publication.lane / "spool"),
                    "scratch_dir": str(publication.lane / "scratch"),
                    "module_state_dir": str(publication.lane / "worker-policy"),
                    "storage_url": publication.url,
                    "storage_token": publication.token,
                },
                "global_settings": preferences,
                "global_revision": context.global_revision,
                "account_revision": context.account_revision,
            }
            raw = json.dumps(frame, allow_nan=False).encode()
            if len(raw) > cli._MAX_CONFIG_BYTES:
                raise ValueError
            subject, settings = _settings(
                raw, bundled=bundle is not None, npu=bundle is not None and bundle.npu
            )
        except (OSError, ValueError, TypeError, RecursionError, KeyError):
            return "invalid_config"

        # A failed or paused speech preflight may still leave CPU ambient processing
        # runnable. Do not advertise the accelerator as ready in that case.
        device = preferences["moss_device"] if "speech" in settings.runnable else "cpu"

        def admit() -> bool:
            allowed = context.admit()
            if allowed and bundle is not None:
                report(settings.spool_root, "ready", device)
            return allowed

        reader = context.capabilities.get("material.recording_audio")
        if reader is not None and not callable(reader):
            return "invalid_config"
        with reference_reader(cast(ReferenceReader | None, reader)):
            result = _execute(
                subject,
                settings,
                cli._Shutdown(context.stopping),
                admit,
                publication.transport,
                bundled=bundle is not None,
            )
        if bundle is not None:
            report(
                settings.spool_root,
                "ready" if result in {"idle", "published", "processed"} else "unavailable",
                device,
            )
        return result
    except CutoverRequired:
        return "cutover_required"
    except WorkerBusy:
        return "busy"
    except Exception:
        return "unavailable"


def main(argv: list[str] | None = None) -> int:
    from ear_adapter.native_worker_cli import _shutdown_signals
    from ear_adapter.recording_intake import CutoverRequired, WorkerBusy

    args = sys.argv[1:] if argv is None else argv
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with _shutdown_signals() as stop:
            status = (
                _once(stop) if args == ["--once"] and sys.platform == "linux" else "invalid_config"
            )
    except CutoverRequired:
        status = "cutover_required"
    except WorkerBusy:
        status = "busy"
    except Exception:
        status = "unavailable"
    finally:
        logging.disable(previous)
    print(json.dumps({"status": status}), flush=True)
    if status == "invalid_config":
        return 2
    return int(status in {"commit_unknown", "busy", "cutover_required", "unavailable"})


if __name__ == "__main__":
    raise SystemExit(main())
