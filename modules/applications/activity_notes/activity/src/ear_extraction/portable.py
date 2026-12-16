"""One opt-in portable pass: manual feedback bounded by standing account authorization."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timedelta
from math import ceil
from pathlib import Path

from ear_contracts import RawRecord, is_id
from ear_contracts.native_audio import NATIVE_PROFILE
from ear_llm_gateway import GatewayClient
from ear_storage_client.remote import RemoteStorageClient

from ear_extraction.domain import Blocked, Command, Interval
from ear_extraction.managed_notes import MAX_PORTABLE_NOTES_WINDOW, PortableRecordingNotes
from ear_extraction.model_io import SYSTEM as MODEL_SYSTEM
from ear_extraction.orchestration import (
    CONSUMER,
    DEFAULT_TRANSCRIPT_MAX_CALLS,
    TRANSCRIPT_LEASE_OVERHEAD_SECONDS,
    ExtractionService,
)

CONFIRMED_REQUEST_ONLY = True
MANUAL_EXTRACT_MAX_SECONDS = int(MAX_PORTABLE_NOTES_WINDOW.total_seconds())
MAX_PORTABLE_CALLS = 120
# Serial call allowance: 90s gateway + two 35s intent/receipt writes + margin.
_PORTABLE_CALL_SECONDS = 180


def _call_budget(interval: Interval) -> int:
    windows = ceil((interval.end - interval.start) / timedelta(minutes=15))
    return min(MAX_PORTABLE_CALLS, DEFAULT_TRANSCRIPT_MAX_CALLS * windows)


def validate(options: dict) -> None:
    profile = options.get("recording_profile")
    if (
        set(options) - {"recording_profile", "previous_recording_sha256"}
        or not isinstance(profile, str)
        or not NATIVE_PROFILE.fullmatch(profile)
    ):
        raise ValueError("approved recording profile required")
    if "previous_recording_sha256" in options:
        previous = options["previous_recording_sha256"]
        if (
            not isinstance(previous, str)
            or not re.fullmatch(r"[0-9a-f]{64}", previous)
            or not re.fullmatch(r"local-[0-9a-f]{64}", profile)
            or profile == "local-" + previous
        ):
            raise ValueError("distinct previous local recording digest required")


def bind_release(_directory: Path, options: dict) -> dict:
    validate(options)
    return dict(options)


def approved_window(settings: dict) -> Interval | None:
    if settings.get("allow_model_calls") is not True:
        return None
    fields = [settings.get(k) for k in ("window_start", "window_end")]
    if not all(
        isinstance(v, str)
        and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", v)
        for v in fields
    ):
        return None
    try:
        interval = Interval.model_validate(dict(zip(("start", "end"), fields, strict=True)))
    except ValueError:
        return None
    return interval


def saved_extract(values: dict) -> dict[str, str] | None:
    """Settings UI projects only a complete, explicitly authorized UTC scope."""
    return (
        {"start": values["window_start"], "end": values["window_end"]}
        if approved_window(values) is not None
        else None
    )


class _FencedModel:
    model, system = "default", MODEL_SYSTEM

    def __init__(self, model: GatewayClient, authorized: Callable[[], bool]):
        self._client, self._authorized = model, authorized

    def complete(self, call):
        # Re-evaluate the account/module and both settings revisions for every send;
        # no lock lasts across a provider call. DurableCalls already froze this call ID.
        if not self._authorized():
            raise Blocked("model_authorization_revoked")
        return self._client.complete(call)


class _Service(ExtractionService):
    def __init__(self, storage: RemoteStorageClient, *args, **kwargs):
        super().__init__(storage, *args, **kwargs)
        self._remote = storage

    def _evidence_snapshot(self):
        # No downgrade to an unscoped snapshot if the host/Storage lacks this contract.
        return self._remote.snapshot(profile="transcript_extraction")


class _Tasks:
    """A capability object with one operation, not a storage token, URL or unrestricted client."""

    __slots__ = ("__client", "__notes")

    def __init__(self, client: RemoteStorageClient, notes: PortableRecordingNotes):
        self.__client, self.__notes = client, notes

    def run_one(
        self,
        model: GatewayClient,
        scope: Interval,
        *,
        feedback_id: str,
        subject: str,
        admit: Callable[[], bool],
        authorized: Callable[[], bool],
    ) -> str:
        if not is_id(feedback_id):
            return "refused"
        if not model.available():
            return "unavailable"
        if not admit():
            return "refused"
        # Do not subscribe, fetch or acknowledge the shared extraction.jobs stream. Locate
        # only the selected manual command, then use Storage's proof of its *original*
        # published event. Both workers use that same event ID and the ordinary admitted
        # PutSystemRecord + MarkProcessed transaction/CAS; no second run or synthetic ack.
        # The trusted action receipt contains the API's canonical feedback ID for these
        # account/settings revisions. Never discover jobs by matching interval or command.
        feedback = self.__client.get(feedback_id)
        if (
            not isinstance(feedback, RawRecord)
            or feedback.id != feedback_id
            or feedback.data_type != "feedback"
            or feedback.adapter_version != "api-v1"
            or feedback.source.channel != "api"
            or feedback.source.device != "api_" + subject
            or not isinstance(feedback.payload, dict)
            or set(feedback.payload) != {"module", "command"}
            or feedback.payload.get("module") != "extraction"
        ):
            return "refused"
        try:
            cmd = Command.model_validate(feedback.payload["command"])
        except ValueError:
            return "refused"
        if cmd.kind != "extract" or cmd.interval is None:
            return "refused"
        interval = cmd.interval
        expected = Command(kind="extract", interval=interval).model_dump(mode="json")
        if feedback.payload["command"] != expected:
            return "refused"
        if interval.start < scope.start or interval.end > scope.end:
            return "refused"
        if interval.end - interval.start > MAX_PORTABLE_NOTES_WINDOW:
            return "unavailable"
        budget = _call_budget(interval)
        service = _Service(
            self.__client,
            _FencedModel(model, authorized),
            managed_recording_notes=self.__notes.model_copy(update={"approved_interval": interval}),
            transcript_max_calls=budget,
            lease_seconds=max(
                1900, budget * _PORTABLE_CALL_SECONDS + TRANSCRIPT_LEASE_OVERHEAD_SECONDS
            ),
            max_attempts=1,
        )
        event = self.__client.manual_feedback_event(feedback.id)
        if event is None:
            return "unavailable"
        if not authorized():
            return "refused"
        row = self.__client.get_system_record(event.event_id)
        if row is None:
            if self.__client.is_processed(CONSUMER, event.event_id):
                return "unavailable"  # Never reconstruct inconsistent/retired jobs.
            service.handle_event(event)
            row = self.__client.get_system_record(event.event_id)
        if row is None or row.data_type != "extraction_run":
            return "unavailable"
        data = row.payload
        if (
            data.get("event_id") != row.id
            or data.get("root_feedback_id") != feedback.id
            or data.get("command") != expected
            or data.get("scheduled") is not False
            or data.get("request_event_id") is not None
            or data.get("depth") != 0
            or data.get("additional_causes") != []
            or not self.__client.is_processed(CONSUMER, event.event_id)
        ):
            return "refused"
        status = data.get("status")
        deadline = data.get("lease_until" if status == "running" else "retry_at")
        if status not in {"queued", "running", "retry_wait"} or (
            deadline and datetime.fromisoformat(deadline) > service.clock()
        ):
            return "idle"
        if not authorized():
            return "refused"
        service.process(row.id)
        return "processed"


def transcript_tasks(
    client: RemoteStorageClient,
    *,
    rule_id: str,
    adapter_version: str,
    previous_recording_sha256: str | None = None,
) -> _Tasks:
    if client.module != "extraction":
        raise ValueError("extraction account binding required")
    notes = PortableRecordingNotes(
        rule_id=rule_id,
        adapter_version=adapter_version,
        previous_recording_sha256=previous_recording_sha256,
    )
    return _Tasks(client, notes)


def run(context) -> str:
    if context.stopping():
        return "stopped"
    feedback_id = context.request_id
    if feedback_id is None:
        return "idle"
    if not is_id(feedback_id):
        return "refused"
    scope = approved_window(context.account_settings)
    if scope is None:
        return "disabled"
    tasks = context.capabilities.get("storage.transcript_extraction")
    model = context.capabilities.get("model.generate")
    if not isinstance(tasks, _Tasks) or not isinstance(model, GatewayClient):
        return "unavailable"
    return tasks.run_one(
        model,
        scope,
        feedback_id=feedback_id,
        subject=context.subject,
        admit=context.admit,
        authorized=lambda: not context.stopping() and context.authorized(),
    )
