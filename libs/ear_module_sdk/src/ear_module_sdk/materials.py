"""Bind the embedded inbox to operator-configured source and target names."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import BinaryIO, Literal

from ear_contracts.source_material import Material
from ear_materials import Delivery, Inbox, Policy, Receipt


@dataclass(frozen=True, slots=True, repr=False)
class MaterialSender:
    """Trusted embedded ingress with a fixed source and route policy."""

    _inbox: Inbox
    _source: str
    _policy: Policy

    def accept(self, material: Material, stream: BinaryIO) -> Receipt:
        """Persist the material and return its durable intake receipt."""
        return self._inbox.accept(self._source, material, stream, self._policy)


@dataclass(frozen=True, slots=True, repr=False)
class MaterialConsumer:
    """One fixed local inbox target; no selection from a delivery request."""

    _inbox: Inbox
    _target: str

    def deliver_once(
        self, handle: Callable[[Delivery, BinaryIO], None]
    ) -> Literal["idle", "busy", "dispatched", "rejected"]:
        """Dispatch on the caller's thread; acknowledge only after durable acceptance."""
        return self._inbox.deliver_once(self._target, handle)
