"""Single tick of a remotely bound, least-privilege material consumer.

No automatic retry, polling loop or tenant selector. A handler must durably commit
its effect before returning. An exception (including a lost reply) is not completion.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Callable
from io import BytesIO
from typing import BinaryIO, Literal, Self
from uuid import UUID

import httpx
from ear_contracts.source_material import IDENTIFIER, KIND, Material
from ear_materials import Delivery


class ManagedMaterialError(RuntimeError):
    """Outcome may be unknown; never treat this as permission to repeat work."""


class ManagedMaterialConsumer:
    def __init__(self, origin: str, caller_token: str, module_id: str) -> None:
        url = httpx.URL(origin)
        if (
            url.scheme not in {"https", "http"}
            or not url.host
            or (url.scheme == "http" and url.host not in {"127.0.0.1", "::1"})
            or url.userinfo
            or url.raw_path != b"/"
            or url.fragment
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", caller_token)
            or not re.fullmatch(KIND, module_id)
        ):
            raise ValueError(
                "expected a trusted canonical API origin, caller credential and module ID"
            )
        self.module_id = module_id
        self._client = httpx.Client(
            base_url=url,
            headers={"Authorization": "Bearer " + caller_token},
            timeout=15.0,
            follow_redirects=False,
            trust_env=False,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self._client.close()

    def _post(self, action: Literal["claim", "complete"], body: dict) -> dict:
        try:
            with self._client.stream("POST", "/v1/module-tasks/" + action, json=body) as response:
                if response.status_code != 200:
                    raise ManagedMaterialError(
                        f"material {action} returned HTTP {response.status_code}"
                    )
                data = bytearray()
                for chunk in response.iter_bytes(16384):
                    if len(data) + len(chunk) > 128 * 1024:
                        raise ManagedMaterialError("material reply exceeds bound")
                    data.extend(chunk)
                result = json.loads(data)
            if not isinstance(result, dict):
                raise ValueError
            return result
        except (httpx.HTTPError, ValueError, RecursionError):
            # No response body, header or token in public errors.
            raise ManagedMaterialError(f"material {action} outcome unavailable") from None

    def run_once(
        self, handle: Callable[[Delivery, BinaryIO], None], *, ticket: dict
    ) -> Literal["idle", "done"]:
        return self.run_configured_once(
            lambda delivery, stream, _settings: handle(delivery, stream), ticket=ticket
        )

    def run_configured_once(
        self, handle: Callable[[Delivery, BinaryIO, dict], None], *, ticket: dict
    ) -> Literal["idle", "done"]:
        """Use the scheduler-issued one-use ticket; never manufacture or retry one."""
        response = self._post("claim", {"ticket": ticket})
        if response == {"job": None}:
            return "idle"
        try:
            job = response["job"]
            if (
                set(response) != {"job"}
                or not isinstance(job, dict)
                or set(job)
                != {"id", "claim_token", "source", "material", "payload_base64", "settings"}
                or not isinstance(job["settings"], dict)
                or set(job["settings"]) != {"admin", "user"}
            ):
                raise ValueError
            if not all(
                isinstance(job[key], str)
                for key in ("id", "claim_token", "source", "payload_base64")
            ):
                raise ValueError
            identifier = UUID(job["id"])
            if (
                str(identifier) != job["id"]
                or identifier.version != 4
                or not re.fullmatch(r"[A-Za-z0-9_-]{43}", job["claim_token"])
                or not re.fullmatch(IDENTIFIER, job["source"])
            ):
                raise ValueError
            material = Material.model_validate(job["material"])
            raw = base64.b64decode(job["payload_base64"], validate=True)
            if not 1 <= len(raw) <= 64 * 1024:
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise ManagedMaterialError("invalid material claim reply") from None
        with BytesIO(raw) as stream:
            handle(
                Delivery(job["id"], job["source"], self.module_id, material),
                stream,
                job["settings"],
            )
        if self._post("complete", {"id": job["id"], "claim_token": job["claim_token"]}) != {
            "state": "dispatched"
        }:
            raise ManagedMaterialError("invalid material completion reply")
        return "done"
