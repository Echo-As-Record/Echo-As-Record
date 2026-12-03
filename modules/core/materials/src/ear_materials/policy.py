"""Explicit, trusted mappings; clients cannot select worker targets."""

import json
import os
import re
import stat
from pathlib import Path
from typing import Annotated, Self

from ear_contracts.source_material import IDENTIFIER, KIND, MAX_MATERIAL_BYTES
from pydantic import BaseModel, ConfigDict, Field, model_validator


class MaterialRejected(ValueError):
    """No eligible route, or material violates the intake contract."""


class MaterialConflict(MaterialRejected):
    """Same scoped material identity, different metadata or payload."""


class MaterialUnavailable(RuntimeError):
    """Durable acceptance or delivery could not be confirmed."""


class InvalidPayload(ValueError):
    """A destination positively determined that the bytes cannot be processed."""


class Route(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    source: Annotated[str, Field(pattern=IDENTIFIER)]
    kind: Annotated[str, Field(pattern=KIND)]
    versions: Annotated[
        tuple[Annotated[int, Field(ge=1, le=2**31 - 1)], ...],
        Field(strict=False, min_length=1, max_length=32),
    ]
    target: Annotated[str, Field(pattern=KIND)]
    max_bytes: Annotated[int, Field(ge=1, le=MAX_MATERIAL_BYTES)]

    @model_validator(mode="after")
    def version_set(self) -> Self:
        if len(self.versions) != len(set(self.versions)):
            raise ValueError("duplicate route version")
        return self


class Target(BaseModel):
    model_config = Route.model_config
    id: Annotated[str, Field(pattern=KIND)]
    accepts: Annotated[dict[str, list[int]], Field(min_length=1, max_length=32)]

    @model_validator(mode="after")
    def valid_accepts(self) -> Self:
        for kind, versions in self.accepts.items():
            if (
                re.fullmatch(KIND, kind) is None
                or not 1 <= len(versions) <= 32
                or len(set(versions)) != len(versions)
                or any(not 1 <= version <= 2**31 - 1 for version in versions)
            ):
                raise ValueError("invalid target compatibility")
        return self


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    if len(pairs) != len({key for key, _ in pairs}):
        raise ValueError("duplicate key")
    return dict(pairs)


class Policy:
    def __init__(self, routes: list[Route]) -> None:
        self._routes = {(route.source, route.kind): route for route in routes}
        if len(self._routes) != len(routes) or len(routes) > 1024:
            raise ValueError("duplicate or excessive material routes")

    @classmethod
    def from_file(cls, path: Path) -> Self:
        try:
            if not path.is_absolute() or path.resolve(strict=True) != path:
                raise ValueError
            fd = os.open(path, os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDONLY)
            with os.fdopen(fd, "rb") as file:
                info = os.fstat(file.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_nlink != 1
                ):
                    raise ValueError
                raw = file.read((256 << 10) + 1)
            if len(raw) > 256 << 10:
                raise ValueError
            item = json.loads(raw, object_pairs_hook=_unique)
            if not isinstance(item, dict) or set(item) != {"routes", "targets"}:
                raise ValueError
            routes = item["routes"]
            if not isinstance(routes, list) or len(routes) > 1024:
                raise ValueError
            targets = item["targets"]
            if not isinstance(targets, list) or len(targets) > 128:
                raise ValueError
            declared = [Target.model_validate(target) for target in targets]
            by_id = {target.id: target for target in declared}
            mapped = [Route.model_validate(route) for route in routes]
            if len(by_id) != len(declared) or any(
                route.target not in by_id
                or not set(route.versions).issubset(by_id[route.target].accepts.get(route.kind, ()))
                for route in mapped
            ):
                raise ValueError
            return cls(mapped)
        except (OSError, RuntimeError, ValueError):
            raise MaterialUnavailable("invalid material route configuration") from None

    def route(self, source: str, kind: str, version: int) -> Route:
        if re.fullmatch(IDENTIFIER, source) is None:
            raise MaterialRejected("invalid source")
        route = self._routes.get((source, kind))
        if route is None or version not in route.versions:
            raise MaterialRejected("unconfigured material route or version")
        return route

    def limit(self, source: str, kind: str, version: int) -> int:
        return self.route(source, kind, version).max_bytes
