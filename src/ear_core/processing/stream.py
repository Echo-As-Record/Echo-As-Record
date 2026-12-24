"""原有 ear.speech_input 1.0 兼容适配。通用 Task Context 不依赖这些业务检查。"""

import asyncio
import hmac
import json
import secrets
import time
from datetime import timedelta

from modules.speech import audio_layout
from modules.speech import speech_contract as speech
from src.tenon_rpc import Frame, Link, Rejected

from ..database import Database
from ..raw_data.models import RawData
from .context import WINDOW, TaskContext, TaskLane
from .registry import SPEECH
from .worker import Claim, renew, stream_authorized

__all__ = ["STALLED", "WINDOW", "Attempt", "StreamLane", "reuse_scope"]
STALLED = 45.0
_SCOPE_KEY = secrets.token_bytes(32)


def reuse_scope(claim: Claim, binding: str, instance: str) -> str:
    # 只比较同一授权代，不是凭据，不跨 Core 重启或 Tenon 重新绑定。
    identity = [
        claim.user_id,
        str(claim.policy_revision),
        *map(str, claim.delivery),
        binding,
        instance,
    ]
    return hmac.digest(_SCOPE_KEY, json.dumps(identity).encode(), "sha256").hex()


class Attempt(TaskContext):
    service = "ear.speech_input"
    prefix = "ear-g1-"  # 已交付模块检查此前缀。

    def __init__(
        self, db: Database, link: Link, claim: Claim, binding: str, raw: RawData
    ):
        super().__init__(db, link, claim, binding, raw, SPEECH)
        self.decoding = False
        self.model: str | None = None
        self.resident = False
        self.frames = 0
        self.voiced: list[bool] = []

    def current(self) -> bool:
        return super().current() and time.monotonic() - self.last_progress < (
            75.0 if self.frames else STALLED
        )

    def authorized(self, proof: str | None) -> bool:
        return stream_authorized(self.db, self.claim, proof)

    async def heartbeat(self) -> bool:
        return await asyncio.to_thread(renew, self.db, self.claim, self.current)

    async def accept(self, args: Frame) -> Frame:
        fields_required = {"ticket", "proof", "model"}
        if "mode" in args:
            fields_required.update({"mode", "sha256"})
        if set(args) != fields_required:
            raise Rejected()
        proof = args["proof"]
        if "mode" in args and args["mode"] != speech.RESIDENT:
            raise Rejected()
        try:
            proof += speech.proof_suffix(
                args["model"], args.get("mode"), args.get("sha256")
            )
        except ValueError:
            raise Rejected() from None
        await self.check(proof)
        self.model = args["model"]
        self.resident = "mode" in args
        fields = self.raw.model_dump(
            mode="json", include={"started_at", "ended_at", "file_size_bytes"}
        )
        fields["media_type"] = self.raw.media_type
        fields["tolerance_us"] = self.tolerance_us()
        return fields

    def extension(self, method: str, args: Frame) -> Frame:
        if (
            method == "decode"
            and set(args) == {"handle", "size", "sha256"}
            and not self.decoding
        ):
            if not self.received(args):
                self.abort("invalid-result")
                raise Rejected("invalid-result")
            self.decoding = True
            self.last_progress = time.monotonic()
            return {"admitted": True}
        if self.decoding:
            if (
                method == "recognize"
                and not self.frames
                and set(args) == {"handle", "frames"}
            ):
                n = args["frames"]
                if (
                    type(n) is not int
                    or not audio_layout.RATE <= n <= speech.MAX_FRAMES
                    or self.raw.ended_at is None
                    or abs(
                        self.raw.ended_at
                        - self.raw.started_at
                        - audio_layout.duration(n)
                    )
                    > timedelta(microseconds=self.tolerance_us())
                ):
                    raise Rejected("invalid-input")
                self.frames = n
                self.last_progress = time.monotonic()
                if self.resident:
                    if not self.instance:
                        raise Rejected()
                    return {
                        "admitted": True,
                        "scope": reuse_scope(self.claim, self.binding, self.instance),
                    }
                return {"admitted": True}
            if (
                method == "window"
                and self.frames
                and set(args) == {"handle", "index", "voiced"}
            ):
                index = args["index"]
                if (
                    type(index) is not int
                    or type(args["voiced"]) is not bool
                    or index != len(self.voiced)
                    or index >= len(audio_layout.ranges(self.frames))
                ):
                    raise Rejected("invalid-input")
                self.voiced.append(args["voiced"])
                self.last_progress = time.monotonic()
                return {"admitted": True}
        if method == "check" and self.decoding and set(args) == {"handle"}:
            return {}
        raise Rejected()

    def tolerance_us(self) -> int:
        return (
            200_000
            if self.raw.source_type in ("phone", "desktop")
            and self.raw.media_type == "audio/mp4"
            else 1_000
        )

    def validate(self, args: Frame) -> list[dict[str, object]]:
        rows = super().validate(args)
        if not self.model or not self.decoding or not self.frames:
            raise ValueError
        speech.validate(rows, self.raw.started_at, self.model, self.frames, self.voiced)
        return rows


class StreamLane(TaskLane):
    def __init__(self, db: Database, link: Link):
        super().__init__(db, link, SPEECH)

    def context(self, claim: Claim, binding: str, raw: RawData) -> Attempt:
        if raw.file_size_bytes == 0 or raw.ended_at is None:
            raise Rejected("invalid-input")
        if raw.ended_at - raw.started_at > timedelta(
            seconds=60.2
        ) or raw.file_size_bytes > min(
            self.db.max_upload_bytes, audio_layout.MAX_INPUT
        ):
            raise Rejected("input-too-large")
        return Attempt(self.db, self.link, claim, binding, raw)
