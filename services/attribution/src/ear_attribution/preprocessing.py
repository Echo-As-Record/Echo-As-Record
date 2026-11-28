"""Typed boundaries for the shared, sole attribution writer.

A false admission is not a consumed event. A caller that pauses a lane must retain
its deliveries separately; never use it to acknowledge/discard shared deliveries.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

from ear_contracts import DataChanged, RawRecord, Record
from ear_storage_client import Reader, WriteOp

Lane = Literal["recording", "location"]


class RawPlanner(Protocol):
    def __call__(
        self, reader: Reader, item: RawRecord, event: DataChanged
    ) -> Sequence[WriteOp]: ...


@dataclass(frozen=True, slots=True)
class PreprocessingInput:
    lane: Lane
    kind: Literal["voiceprint", "gps_point"]

    def accepts(self, event: DataChanged) -> bool:
        return event.operation == "created" and event.data_type == self.kind

    def process(
        self, event: DataChanged, handle: Callable[[DataChanged], None], *, enabled: bool
    ) -> bool:
        if not self.accepts(event):
            raise ValueError("wrong_preprocessing_input")
        if not enabled:
            return False
        handle(event)
        return True

    def plan(self, planner: RawPlanner, reader: Reader, record: Record, event: DataChanged):
        if (
            not self.accepts(event)
            or not isinstance(record, RawRecord)
            or record.data_type != self.kind
            or record.id != event.data_id
        ):
            raise ValueError("wrong_preprocessing_input")
        return planner(reader, record, event)


RECORDING = PreprocessingInput("recording", "voiceprint")
LOCATION = PreprocessingInput("location", "gps_point")
