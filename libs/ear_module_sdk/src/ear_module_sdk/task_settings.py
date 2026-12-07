"""A claimed module's immutable non-secret parameters, never a configuration root."""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType
from typing import Self

Scalar = str | bool | int | float


@dataclass(frozen=True, slots=True)
class TaskSettings:
    system_revision: int
    account_revision: int
    values: Mapping[str, Scalar]

    @classmethod
    def from_claim(cls, settings: object) -> Self:
        if not isinstance(settings, dict) or settings.keys() != {"admin", "user"}:
            raise ValueError("invalid task settings")
        revisions: list[int] = []
        values: dict[str, Scalar] = {}
        for section in (settings["admin"], settings["user"]):
            if not isinstance(section, dict) or section.keys() != {"revision", "values"}:
                raise ValueError("invalid task settings scope")
            revision, fields = section["revision"], section["values"]
            if (
                type(revision) is not int
                or not 1 <= revision <= 2147483647
                or not isinstance(fields, dict)
                or len(fields) > 16
            ):
                raise ValueError("invalid task settings scope")
            for key, value in fields.items():
                if (
                    not isinstance(key, str)
                    or not re.fullmatch(r"[a-z][a-z0-9_]{0,54}", key)
                    or key in values
                    or type(value) not in (bool, float, int, str)
                    or (isinstance(value, str) and len(value) > 512)
                    or (isinstance(value, float) and not math.isfinite(value))
                ):
                    raise ValueError("invalid task settings field")
                values[key] = value
            revisions.append(revision)
        return cls(revisions[0], revisions[1], MappingProxyType(values))

    @contextmanager
    def as_json_file(self, *, directory: Path) -> Iterator[Path]:
        """For synchronous child processes in the same isolated lane; remove on exit."""
        with TemporaryDirectory(prefix="ear-task-", dir=directory) as private:
            path = Path(private) / "settings.json"
            with path.open("x", encoding="utf-8") as stream:
                os.fchmod(stream.fileno(), 0o400)
                json.dump(dict(self.values), stream, ensure_ascii=False, allow_nan=False)
            yield path
