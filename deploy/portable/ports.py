"""Portable service implementations. Never select a Storage role from package metadata.

The two historical writers have persisted receipt/consumer identities. These aliases
are deployment policy, not a pattern by which modules can obtain other core tokens.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

from ear_storage_client.remote import RemoteStorageClient

PUBLISH = "storage.recording_publish"
TRANSCRIPTS = "storage.transcript_extraction"
MODEL = "model.generate"
# Never issue a shared business writer to a second logical module. Ordinary
# modules have a private namespace even without any of these privileged ports.
_WRITERS = {PUBLISH: ("recording_upload", "recording"), TRANSCRIPTS: ("activity", "extraction")}


def authorized_writer(name: str, grants: Mapping[str, int]) -> str | None:
    roles = set()
    for key, (owner, role) in _WRITERS.items():
        if key in grants:
            if owner != name or grants[key] != 1:
                raise ValueError("single-writer binding mismatch")
            roles.add(role)
    if len(roles) > 1:
        raise ValueError("ambiguous writer binding")
    return roles.pop() if roles else None


@dataclass(frozen=True, slots=True, repr=False)
class LanePorts:
    tokens: dict[str, str] = field(repr=False)
    rule_id: str
    model_enabled: bool

    def bind(self, item, lane, sockets, stack: ExitStack) -> dict[str, object]:
        ports: dict[str, object] = {}
        token = self.tokens.get(item.identifier)
        if token is None:
            return ports
        transport = sockets.lane(lane.plan.subject, lane.plan.storage_url)
        if PUBLISH in item.granted:
            ports[PUBLISH] = item.adapter.RecordingPublication(
                lane.root, lane.plan.storage_url, token, transport
            )
        if TRANSCRIPTS in item.granted:
            # This factory is in the release-only consumer package, not a JSON path.
            from ear_contracts.native_audio import NATIVE_ADAPTER_VERSION

            storage = stack.enter_context(
                RemoteStorageClient(token, lane.plan.storage_url, transport=transport())
            )
            ports[TRANSCRIPTS] = item.adapter.transcript_tasks(
                storage,
                rule_id=self.rule_id,
                adapter_version=NATIVE_ADAPTER_VERSION + "+" + item.options["recording_profile"],
                previous_recording_sha256=item.options.get("previous_recording_sha256"),
            )
        if MODEL in item.granted and self.model_enabled:
            from ear_llm_gateway.client import GatewayClient

            # Only the owner's private UDS. No fallback to a proxy or loopback TCP.
            from .runtime import http

            tr = stack.enter_context(http(Path(lane.root) / "gateway.sock"))
            gateway = stack.enter_context(
                GatewayClient(
                    lane.plan.gateway_url,
                    token,
                    transport=tr,
                    system=getattr(item.adapter, "MODEL_SYSTEM", ""),
                )
            )
            ports[MODEL] = gateway
        return ports
