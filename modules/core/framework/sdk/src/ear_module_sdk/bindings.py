"""Versioned module service contracts. Declarations are never grants or endpoints."""

from collections.abc import Mapping
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Service(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    name: str = Field(pattern=r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$", max_length=96)
    version: int = Field(ge=1, le=2**31 - 1)


class Requirement(Service):
    optional: bool = False


class Bindings(BaseModel):
    model_config = Service.model_config

    version: int = Field(ge=1, le=1)
    provides: Annotated[tuple[Service, ...], Field(strict=False, max_length=32)] = ()
    requires: Annotated[tuple[Requirement, ...], Field(strict=False, max_length=32)] = ()

    @model_validator(mode="after")
    def unique_names(self) -> Self:
        for group in (self.provides, self.requires):
            if len({s.name for s in group}) != len(group):
                raise ValueError("duplicate service name")
        return self


class MissingCapability(ValueError):
    """A required approved implementation isn't available for this account/task."""


def resolve_bindings(
    declaration: Bindings | None, *, granted: Mapping[str, int], available: Mapping[str, int]
) -> frozenset[str]:
    """Exact version intersection; optional services never satisfy a required one."""
    result: set[str] = set()
    for requirement in declaration.requires if declaration else ():
        key, version = requirement.name, requirement.version
        if all(type(src.get(key)) is int and src[key] == version for src in (granted, available)):
            result.add(key)
        elif not requirement.optional:
            raise MissingCapability(key)
    return frozenset(result)
