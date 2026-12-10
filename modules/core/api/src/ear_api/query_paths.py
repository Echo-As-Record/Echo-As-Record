"""Lightweight routing contract shared by the dispatcher and trusted query mounts."""

import re

from ear_api.module_web_paths import MODULE_ID

NAMESPACE = "/v1/apps/"
_QUERY_PATH = re.compile(rf"{NAMESPACE}{MODULE_ID}/[a-z][a-z0-9-]*(?:/[a-z0-9-]+)*")


def application_get(method: str, path: str) -> bool:
    return method == "GET" and len(path) <= 256 and _QUERY_PATH.fullmatch(path) is not None


def requires_receipts(item, *, include_optional: bool = False) -> bool:
    bindings = item.manifest.bindings
    return bool(
        bindings
        and any(
            r.name == "query.receipts" and (not r.optional or (include_optional and r.version == 1))
            for r in bindings.requires
        )
    )
