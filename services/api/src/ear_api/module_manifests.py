"""Trusted, packaged manifests; never grant authority or mount routes from these."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from types import MappingProxyType
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ear_api.module_settings import SettingSpec, validate_fields


class _ManifestModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ModuleMetadata(_ManifestModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{0,54}$")
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(min_length=1, max_length=300)
    category: Literal["preprocessing", "application"]
    version: str | None = Field(default=None, min_length=1, max_length=40)


_BUNDLED_VIEWS = {"location_upload": "location", "recording_upload": "recording"}


class ModuleFrontend(_ManifestModel):
    label: str = Field(min_length=1, max_length=40)
    # One already hosted root-relative page. No scheme, query, fragment or traversal.
    path: str | None = Field(default=None, pattern=r"^/[a-z][a-z0-9-]{0,54}/$")
    # Selects a packaged view, never a route or a source of code.
    view_id: Literal["location", "recording"] | None = None

    @model_validator(mode="after")
    def check_target(self):
        if self.path is None and self.view_id is None:
            raise ValueError("missing frontend target")
        return self


class ModuleManifest(_ManifestModel):
    metadata: ModuleMetadata
    config: dict[str, SettingSpec] = Field(default_factory=dict, max_length=16, repr=False)
    frontend: ModuleFrontend | None = None

    @model_validator(mode="after")
    def check_config(self):
        validate_fields(self.config)
        if (
            self.frontend is not None
            and self.frontend.view_id is not None
            and _BUNDLED_VIEWS.get(self.metadata.id) != self.frontend.view_id
        ):
            raise ValueError("unexpected bundled frontend")
        return self

    def presentation(self) -> dict:
        # No setting declarations, values, or secret references in the loopback UI yet.
        return {
            "name": self.metadata.name,
            "description": self.metadata.description,
            "version": self.metadata.version,
            "frontend": self.frontend.model_dump(exclude_none=True) if self.frontend else None,
        }


def register_manifests(entries: Iterable[ModuleManifest]) -> Mapping[str, ModuleManifest]:
    result: dict[str, ModuleManifest] = {}
    for item in entries:
        if item.metadata.id in result:
            raise ValueError("duplicate module manifest")
        result[item.metadata.id] = item
    return MappingProxyType(result)


BUILTIN_MANIFESTS = register_manifests(
    (
        ModuleManifest(
            metadata=ModuleMetadata(
                id="librechat",
                name="LibreChat 导入",
                category="preprocessing",
                description="将 LibreChat 会话作为输入记录导入 Ear。",
            )
        ),
        ModuleManifest(
            metadata=ModuleMetadata(
                id="recording_upload",
                name="录音预处理",
                category="preprocessing",
                description="当前仅接收录音；在此启用上传不会启动转写或处理旧录音。",
            ),
            frontend=ModuleFrontend(
                label="打开录音上传", path="/recording-upload/", view_id="recording"
            ),
        ),
        ModuleManifest(
            metadata=ModuleMetadata(
                id="location_upload",
                name="位置信息预处理",
                category="preprocessing",
                description="接收确认上传的 GPS 点；不会启动录音处理或补处理历史。",
            ),
            frontend=ModuleFrontend(label="打开位置上传", view_id="location"),
        ),
        ModuleManifest(
            metadata=ModuleMetadata(
                id="results",
                name="结果浏览",
                category="application",
                description="浏览已有活动、笔记和时间线。停用后，原地址会显示停用提示。",
            ),
            frontend=ModuleFrontend(label="打开结果页", path="/results/"),
        ),
        ModuleManifest(
            metadata=ModuleMetadata(
                id="legacy_ear",
                name="旧 Ear 导入",
                category="preprocessing",
                description="仅按明确选择的录音手动导入；启用不会自动补导历史。",
            )
        ),
    )
)
