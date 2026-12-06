"""Ear 模块间约定的 Python 类型。

语义以 docs/ 为准，字段以 contracts/ 的 JSON Schema 为准；本包与二者的一致性由测试检查。
"""

from ear_contracts.base import (
    ID_PATTERN,
    MODULES,
    SYSTEM,
    DataType,
    Id,
    ModuleName,
    RootFeedbackId,
    UtcDatetime,
    format_utc,
    is_id,
    new_id,
    utcnow,
)
from ear_contracts.calls import LLMCallRecord, LLMUsage
from ear_contracts.completion import ReevaluationResult
from ear_contracts.events import (
    Cause,
    DataChanged,
    Event,
    Operation,
    ReevaluationRequested,
    TracedCause,
    parse_event,
    to_json_dict,
)
from ear_contracts.records import (
    DataKind,
    DependencyRecord,
    FieldName,
    FileRef,
    NewRawRecord,
    RawRecord,
    Record,
    SemanticRecord,
    Source,
    SystemRecord,
    VersionRef,
    VersionStatus,
    record_from_dict,
)
from ear_contracts.registry import (
    DEFAULT_REGISTRY,
    DataTypeSpec,
    Registry,
    UnknownDataTypeError,
)
from ear_contracts.sequential import NewSequentialRecord, SequentialRecord

__all__ = [
    "DEFAULT_REGISTRY",
    "ID_PATTERN",
    "MODULES",
    "SYSTEM",
    "Cause",
    "DataChanged",
    "DataKind",
    "DataType",
    "DataTypeSpec",
    "DependencyRecord",
    "Event",
    "FieldName",
    "FileRef",
    "Id",
    "LLMCallRecord",
    "LLMUsage",
    "ModuleName",
    "NewRawRecord",
    "NewSequentialRecord",
    "Operation",
    "RawRecord",
    "Record",
    "ReevaluationRequested",
    "ReevaluationResult",
    "Registry",
    "RootFeedbackId",
    "SemanticRecord",
    "SequentialRecord",
    "Source",
    "SystemRecord",
    "TracedCause",
    "UnknownDataTypeError",
    "UtcDatetime",
    "VersionRef",
    "VersionStatus",
    "format_utc",
    "is_id",
    "new_id",
    "parse_event",
    "record_from_dict",
    "to_json_dict",
    "utcnow",
]
