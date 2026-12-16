"""Opt-in local EarLink archive consumer. One invocation per account per timer tick."""

import argparse
import io
import json
import re
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from ear_api.account_directory import AccountDirectory
from ear_api.business import feedback_identity
from ear_api.config import Settings
from ear_api.directory_primitives import GatewayError
from ear_api.private_settings import PrivateSettingsFile
from ear_api.upstream import Upstream
from ear_contracts import format_utc, new_id, utcnow
from ear_contracts.source_evidence import EvidenceSubmission
from ear_device_exchange.materials import bind_material_source
from ear_materials import Inbox, MaterialRejected
from ear_materials.context_archive import context_rows

_FIELDS = {"source_id", "revision", "kind", "text", "event_start", "event_end"}
_ROLES = {"user": "text", "assistant": "context"}


def parse_archive(data: bytes) -> list[EvidenceSubmission]:
    """Validate the entire attachment before the first write. Ignore other Context rows."""
    result: dict[str, EvidenceSubmission] = {}
    for row in context_rows(io.BytesIO(data)):
        if row.get("type") != "ai_dialogue":
            continue
        if (
            row.keys() != _FIELDS | {"type", "version", "source", "role"}
            or type(row["version"]) is not int
            or row["version"] != 1
            or row["source"] not in ("codex", "claude")
            or row["role"] not in ("user", "assistant")
            or row["kind"] != _ROLES[row["role"]]
        ):
            raise MaterialRejected("invalid dialogue envelope")
        item = EvidenceSubmission.model_validate({k: row[k] for k in _FIELDS})
        if (
            not re.fullmatch(row["source"] + r":[0-9a-f]{64}", item.source_id)
            or item.revision != 1
            or item.event_start != item.event_end
            or result.setdefault(item.source_id, item) != item
        ):
            raise MaterialRejected("invalid dialogue evidence")
    return list(result.values())


def collect(
    inbox: Inbox,
    state: dict,
    save: Callable[[], None],
    submit: Callable[[EvidenceSubmission], str] | None,
) -> Counter:
    """Snapshot a finite prefix. On transport failure replay the uncommitted receipt."""
    counts = Counter()
    through = inbox.high_watermark()
    after = state["after"]
    if through < after:
        raise RuntimeError("archive cursor regressed")
    while batch := inbox.archived_context(after=after, through=through, prefix="ai-"):
        after, data = batch
        try:
            items = parse_archive(data)
        except ValueError:
            counts["invalid_archives"] += 1
            state["rejected"].append(after)
            items = []
        counts["archives"] += 1
        counts.update(item.source_id.split(":")[0] for item in items)
        if submit is None:
            continue
        for item in items:
            # The storage receipt is authoritative, including on an ambiguous prior write.
            identifier = submit(item)
            if identifier in state["seen"]:
                counts["duplicates"] += 1
                continue
            state["seen"][identifier] = True
            state["waiting"][identifier] = [format_utc(item.event_start), item.kind]
            counts["collected"] += 1
        state["after"] = after
        save()
    return counts


def windows(waiting: dict, zone: tzinfo) -> Iterable[list]:
    """Bound the input range to actual conversations, split at local midnight and idle gaps."""
    group = []
    for at, key, kind in sorted(
        (datetime.fromisoformat(at), key, kind) for key, (at, kind) in waiting.items()
    ):
        if group and (
            at.astimezone(zone).date() != group[-1][0].astimezone(zone).date()
            or at - group[-1][0] > timedelta(minutes=30)
        ):
            yield group
            group = []
        group.append((at, key, kind))
    if group:
        yield group


def plan(state: dict, zone: tzinfo, until: datetime) -> None:
    for group in windows(state["waiting"], zone):
        if group[-1][0] > until:
            continue
        for _, key, _ in group:
            del state["waiting"][key]
        if not any(kind == "text" for _, _, kind in group):
            continue
        start = group[0][0].replace(microsecond=0)
        end = group[-1][0].replace(microsecond=0) + timedelta(seconds=1)
        state["jobs"][new_id()] = {
            "interval": {"start": format_utc(start), "end": format_utc(end)},
            "evidence": [key for _, key, kind in group if kind == "text"],
            "status": "new",
        }


def visible_notes(api: httpx.Client, fid: str, job: dict) -> int:
    """Verify the same authenticated projection used by the desktop, not unrelated notes."""
    params = {"limit": "20", **job["interval"]}
    ids = set()
    cursors = set()
    for _ in range(100):
        page = api.get("/v1/records/artifact", params=params).raise_for_status().json()
        for row in page["items"]:
            payload = row["payload"]
            if (
                row.get("root_feedback_id") == fid
                and row.get("status") == "active"
                and row.get("writer") == "extraction"
                and payload.get("body_md", "").strip()
                and set(job["evidence"]).intersection(payload.get("source_evidence_ids", []))
            ):
                ids.add(row["id"])
        cursor = page["next_cursor"]
        if cursor is None:
            return len(ids)
        if not cursor or cursor in cursors:
            break
        params["cursor"] = cursor
        cursors.add(cursor)
    raise RuntimeError("incomplete artifact query")


def dispatch(api: httpx.Client, state: dict, save: Callable[[], None]) -> Counter:
    """Persist the UUID before POST. The API deduplicates a lost reply across restarts."""
    counts = Counter()
    for key, job in list(state["jobs"].items()):
        fid, _ = feedback_identity(state["subject"], key)
        if job["status"] == "new":
            response = api.post(
                "/v1/feedback",
                json={
                    "request_id": key,
                    "module": "extraction",
                    "command": {"kind": "extract", "interval": job["interval"]},
                },
            )
            response.raise_for_status()
            if response.status_code != 202 or response.json().get("feedback_id") != fid:
                raise RuntimeError("unexpected feedback receipt")
            job["status"] = "pending"
            save()
        if job["status"] not in ("failed", "blocked", "no_visible_note"):
            response = api.get(f"/v1/feedback/{fid}/status").raise_for_status().json()
            if response.get("feedback_id") != fid or response.get("status") not in (
                "pending",
                "running",
                "queued",
                "waiting_attribution",
                "retry_wait",
                "succeeded",
                "blocked",
                "failed",
            ):
                raise RuntimeError("unexpected feedback status")
            job["status"] = response["status"]
            if job["status"] == "succeeded":
                total = visible_notes(api, fid, job)
                if total:
                    counts["visible_notes"] += total
                    del state["jobs"][key]
                else:
                    job["status"] = "no_visible_note"
            save()
        counts[job["status"]] += 1
    return counts


def preflight(api: httpx.Client, subject: str) -> None:
    me = api.get("/v1/me").raise_for_status().json()
    if me.get("subject") != subject or me.get("role") != "user":
        raise PermissionError("wrong account")
    caps = api.get("/v1/session").raise_for_status().json()
    if caps.get("account_module_controls"):
        modules = api.get("/v1/settings/module-controls").raise_for_status().json()["modules"]
        if not any(
            m["id"] == "activity" and m["effective_enabled"] and m["ready"] for m in modules
        ):
            raise RuntimeError("activity unavailable")
    if (
        caps.get("account_model_settings")
        and not api.get("/v1/settings/account-model").raise_for_status().json()["configured"]
    ):
        raise RuntimeError("model unavailable")


def initial(subject: str) -> dict:
    return dict(subject=subject, after=0, seen={}, waiting={}, jobs={}, rejected=[])


def process(inbox: Inbox, cfg: Settings, checkpoint: Path, zone: tzinfo) -> Counter:
    subject = cfg.dialogue_upload_owner
    if not subject or len(cfg.bindings) != 1 or not cfg.public_origin:
        raise ValueError("one authenticated owner required")
    binding = cfg.bindings[0]
    for url in map(httpx.URL, (cfg.public_origin, cfg.storage_url)):
        if url.scheme != "https" and url.host not in ("127.0.0.1", "::1"):
            raise ValueError("secure API required")
    if not binding.token:
        raise ValueError("account credential required")
    origin = cfg.public_origin.rstrip("/")
    store = PrivateSettingsFile(
        checkpoint, 32 << 20, "checkpoint_unavailable", trusted_parents=True
    )
    upstream = Upstream(cfg)
    with (
        store.locked(write=True) as fd,
        httpx.Client(
            base_url=origin,
            trust_env=False,
            follow_redirects=False,
            timeout=cfg.timeout,
            headers={
                "Authorization": "Bearer " + binding.token.get_secret_value(),
                "Origin": origin,
            },
        ) as api,
    ):
        raw = store.read(fd)
        state = initial(subject) if raw is None else json.loads(raw)
        if state["subject"] != subject:
            raise PermissionError("wrong checkpoint")
        preflight(api, subject)

        def save():
            store.write(fd, json.dumps(state, separators=(",", ":")).encode())

        def submit(item):
            return upstream.submit_dialogue(binding, item)[0]["id"]

        counts = collect(inbox, state, save, submit)
        plan(state, zone, utcnow().astimezone(UTC) - timedelta(minutes=10))
        save()
        counts.update(dispatch(api, state, save))
        counts["waiting"] = len(state["waiting"])
        counts["quarantined"] = len(state["rejected"])
        return counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--subject", required=True)
    parser.add_argument("--timezone", default="Asia/Shanghai")
    parser.add_argument("--apply", type=Path, metavar="PRIVATE_SETTINGS")
    parser.add_argument("--checkpoint", type=Path)
    args = parser.parse_args()
    if bool(args.apply) != bool(args.checkpoint):
        parser.error("--apply and --checkpoint must be used together")
    directory = AccountDirectory(args.data / "identity/accounts.json")
    with directory.device_admission(args.subject, prebound=False) as allowed:
        if not allowed:
            raise GatewayError(403, "account_unavailable")
        inbox = bind_material_source(args.data).account_inbox(args.subject)
        if inbox is None:
            result = Counter(archives=0)
        elif not args.apply:
            result = collect(inbox, initial(args.subject), lambda: None, None)
        else:
            file = PrivateSettingsFile(args.apply, 65536, "settings_error", trusted_parents=True)
            with file.locked(write=False) as fd:
                cfg = Settings.model_validate_json(file.read(fd) or b"{}")
            if cfg.dialogue_upload_owner != args.subject:
                raise PermissionError("wrong subject")
            result = process(inbox, cfg, args.checkpoint, ZoneInfo(args.timezone))
    print(json.dumps(result, sort_keys=True))
    return int(
        any(
            result[k]
            for k in ("failed", "blocked", "invalid_archives", "quarantined", "no_visible_note")
        )
    )


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        # Never log response bodies, credentials, validation inputs or message text.
        error = {"error": type(exc).__name__}
        if isinstance(exc, GatewayError):
            error["code"] = exc.code
        if isinstance(exc, httpx.HTTPStatusError):
            error["code"] = str(exc.response.status_code)
        print(json.dumps(error))
        raise SystemExit(2) from None
