"""Offline R1 dated-list checks. Not a general schema engine, installer or authorization check."""

import json
import math
import re
import tomllib
from pathlib import Path
from typing import Any

_LIMIT = 128 * 1024
_UNSAFE = {"__proto__", "prototype", "constructor"}
_RESERVED = {
    "user_id",
    "user_context",
    "caller",
    "binding",
    "token",
    "authorization",
    "installation_id",
    "app_revision",
    "app_id",
    "access_token",
    "instance_id",
    "policy_revision",
    "granted_permissions",
    "granted_scope_ids",
}
_PROTECTED = _RESERVED | {
    "id",
    "revision",
    "base_revision",
    "created_at",
    "updated_at",
    "request_id",
}
_PERMISSIONS = {
    "records.read",
    "raw_data.read_metadata",
    "raw_data.read_content",
    "model.invoke",
    "data.egress",
    "background.run",
}


class Invalid(ValueError):
    def __init__(self, stage: str, reason: str):
        self.stage = stage
        super().__init__(f"{stage}: {reason}")


def _require(test: bool, reason: str, stage: str = "semantic") -> None:
    if not test:
        raise Invalid(stage, reason)


def _unique(pairs: list[tuple[str, Any]]) -> dict:
    obj = dict(pairs)
    _require(len(obj) == len(pairs), "duplicate JSON key", "schema")
    return obj


def _check_json(value: Any, depth: int = 0, *, arguments: bool = False) -> None:
    _require(depth <= 32, "excessive nesting", "schema")
    if isinstance(value, dict):
        for key, item in value.items():
            _require(isinstance(key, str) and key not in _UNSAFE, "invalid field", "schema")
            _require(not arguments or key not in _RESERVED, "reserved argument", "schema")
            _check_json(key, depth + 1)
            _check_json(item, depth + 1, arguments=arguments)
    elif isinstance(value, list):
        for item in value:
            _check_json(item, depth + 1, arguments=arguments)
    elif isinstance(value, str):
        _require(not re.search(r"[\ud800-\udfff]", value), "invalid Unicode", "schema")
    else:
        _require(
            value is None
            or isinstance(value, int)
            or (isinstance(value, float) and math.isfinite(value)),
            "invalid JSON value",
            "schema",
        )


def _text(path: Path) -> str:
    _require(not path.is_symlink() and path.is_file(), "expected regular file", "schema")
    with path.open("rb") as stream:
        raw = stream.read(_LIMIT + 1)
    _require(len(raw) <= _LIMIT, "document exceeds 128 KiB", "schema")
    return raw.decode("utf-8")


def read_json(path: Path) -> Any:
    try:
        value = json.loads(_text(path), object_pairs_hook=_unique)
        _check_json(value)
        return value
    except Invalid:
        raise
    except (OSError, ValueError, RecursionError):
        raise Invalid("schema", "unreadable or invalid UTF-8 JSON") from None


# Only these two trusted schemas supply keywords, patterns and local definitions. No URI lookup.
_SCHEMAS = Path(__file__).resolve().parent / "schemas"
_PAGE = read_json(_SCHEMAS / "page.schema.json")
_CALL = read_json(_SCHEMAS / "call.schema.json")
_TYPES = {
    str: "string",
    int: "integer",
    bool: "boolean",
    type(None): "null",
    list: "array",
    dict: "object",
}


def _fits(x: Any, rule: dict) -> bool:
    """Subset used by R1 only: scalar enums, local page refs and unique string arrays."""
    if "$ref" in rule:
        return _fits(x, _PAGE["$defs"][rule["$ref"].removeprefix("#/$defs/")])
    if "const" in rule:
        return type(x) is type(rule["const"]) and x == rule["const"]
    if "enum" in rule:
        return x in rule["enum"]
    if "not" in rule and _fits(x, rule["not"]):
        return False
    if "oneOf" in rule:
        return sum(_fits(x, r) for r in rule["oneOf"]) == 1
    if "if" in rule and _fits(x, rule["if"]) and not _fits(x, rule["then"]):
        return False
    if not all(_fits(x, r) for r in rule.get("allOf", [])):
        return False
    kind = rule.get("type")
    if kind and _TYPES.get(type(x)) not in (kind if isinstance(kind, list) else [kind]):
        return False
    if isinstance(x, dict):
        if not rule.get("minProperties", 0) <= len(x) <= rule.get("maxProperties", len(x)):
            return False
        if not x.keys() >= set(rule.get("required", [])):
            return False
        for key, value in x.items():
            if "propertyNames" in rule and not _fits(key, rule["propertyNames"]):
                return False
            sub = rule.get("properties", {}).get(key, rule.get("additionalProperties", True))
            if sub is False or (isinstance(sub, dict) and not _fits(value, sub)):
                return False
    elif isinstance(x, list) and kind == "array":
        if not rule["minItems"] <= len(x) <= rule["maxItems"]:
            return False
        if not all(_fits(item, rule["items"]) for item in x):
            return False
        if rule.get("uniqueItems") and len(x) != len(set(x)):
            return False
    elif isinstance(x, str):
        if not rule.get("minLength", 0) <= len(x) <= rule.get("maxLength", len(x)):
            return False
        if "pattern" in rule:
            return bool(re.fullmatch(rule["pattern"], x)) and not _UNSAFE.intersection(x.split("."))
        if rule.get("minLength") and not x.strip():
            return False
    elif type(x) is int and kind == "integer":
        return rule["minimum"] <= x <= rule["maximum"]
    return True


def _version(value: str) -> tuple[int, int]:
    _require(_fits(value, _CALL["properties"]["version"]), "invalid service version", "schema")
    a, b = map(int, value.split("."))
    _require(max(a, b) < 2**32, "service version overflow", "schema")
    return a, b


def _route(row: dict) -> tuple[str, str, str]:
    _version(row["version"])
    _require(
        all(len(v) <= 64 for v in row["service"].split(".")), "service segment too long", "schema"
    )
    return row["service"], row["version"], row["method"]


def validate_call(request: dict) -> None:
    """Check the envelope, not ownership, exported routes, request IDs or business values."""
    _check_json(request)
    _require(_fits(request, _CALL), "invalid call envelope", "schema")
    _require(
        all(len(x) <= 64 for x in request["app_id"].split(".")), "app segment too long", "schema"
    )
    _route(request)
    _check_json(request["arguments"], arguments=True)


def _strings(items: Any) -> set[str]:
    _require(
        isinstance(items, list) and all(isinstance(x, str) and x.strip() for x in items),
        "expected string list",
    )
    result = set(items)
    _require(len(result) == len(items), "duplicate entry")
    return result


def _exports(module: dict) -> dict:
    result = {}
    for entry in module["exports"]:
        methods = _strings(entry["methods"])
        _require(bool(methods) and methods == entry["slots"].keys(), "methods and slots differ")
        for method in methods:
            route = (entry["service"], entry["version"], method)
            _require(route not in result, "ambiguous export")
            result[route] = entry["slots"][method]
    return result


def _semantics(page: dict, module: dict) -> None:
    calls, doc = page["calls"], page["document"]
    listing = page["content"][0]["content"][0]
    fields = [f["bind"] for f in listing["edit"]]
    _require(
        len(fields) == len(set(fields))
        and sorted(fields) == sorted(f["bind"] for f in listing["read"]),
        "read and edit bindings must pair uniquely",
    )
    key = listing.get("key", "id")
    protected = _PROTECTED | {key}
    _require(
        key not in _PROTECTED - {"id"} and all(f.split(".")[1] not in protected for f in fields),
        "identity or protected field is editable",
    )
    column = doc["list_field"]
    date = next(iter(calls["load"]["arguments"]))
    _require(
        listing["bind"] == "draft." + column and column != date and not {column, date} & _PROTECTED,
        "invalid document fields",
    )
    generation = "generate" in calls
    _require(
        generation == ("generation" in doc) and doc["source"] != doc.get("generation"),
        "generation binding mismatch",
    )
    needs = {"dated_list", "editable_list", "protected_draft"}
    if generation:
        needs.add("async_generation")
    if any(f["format"] == "markdown" for f in listing["read"]):
        needs.add("markdown")
    _require(needs == set(page["requires"]), "missing or unsupported capabilities")
    actions = page["actions"]
    _strings([a["id"] for a in actions])
    intents = _strings([a["intent"] for a in actions])
    _require(
        intents == {"edit", "discard"} | (calls.keys() - {"index", "load"}), "action/slot mismatch"
    )
    allowed = {"view.date", page["filters"][0]["marks"], doc["source"]}
    allowed.update(
        doc["source"] + "." + x
        for x in (date, column, "id", "revision", "created_at", "updated_at")
    )
    if generation:
        allowed.update(
            [doc["generation"], doc["generation"] + ".status", doc["generation"] + ".reason"]
        )
    for action in actions:
        for cond in action.get("when", []):
            _require("path" not in cond or cond["path"] in allowed, "unknown condition path")
    exports = _exports(module)
    _require(len(exports) == len(calls), "unused or missing export")
    for slot, call in calls.items():
        _require(exports.get(_route(call)) == slot, "method not exported for this slot")
        args = call["arguments"]
        _require(not args.keys() & (_RESERVED | {"request_id"}), "host-owned argument")
        _require(len(set(args.values())) == len(args), "repeated source")
        if slot in ("save", "delete", "generate"):
            origin = "draft" if slot == "save" else "data"
            _require(
                args.get("id") == origin + ".id"
                and args.get("base_revision")
                == ("draft.base_revision" if slot == "save" else "data.revision"),
                "identity source mismatch",
            )
            _require(args.get(date) == "view.date", "date source mismatch")
    _require(calls["save"]["arguments"].get(column) == "draft.list", "list source mismatch")


def validate_page(page: dict, module: dict) -> None:
    """module is the catalog entry, not a raw TOML module."""
    _check_json(page)
    _require(_fits(page, _PAGE), "invalid dated_list structure", "schema")
    _require(
        len(json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode()) <= _LIMIT,
        "page exceeds 128 KiB",
        "schema",
    )
    try:
        _semantics(page, module)
    except (KeyError, IndexError, TypeError, AttributeError):
        raise Invalid("semantic", "malformed module exports") from None


def _signature(page: dict) -> tuple:
    listing = page["content"][0]["content"][0]
    return (
        page["id"],
        page["calls"],
        page["document"],
        page["filters"][0]["marks"],
        listing.get("key", "id"),
        set(listing["operations"]),
        {f["bind"]: (f["required"], f["max_chars"], f["multiline"]) for f in listing["edit"]},
        {f["bind"]: f["format"] for f in listing["read"]},
        {a["intent"]: (a["destructive"], a.get("when", [])) for a in page["actions"]},
    )


def _package(path: Path, catalog: dict) -> tuple[str, dict]:
    package = tomllib.loads(_text(path))
    (m,) = package["modules"]
    pkg = package["package"]
    for item in [pkg, m]:
        _require(
            isinstance(item["version"], str)
            and bool(re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", item["version"])),
            "expected R1 three-component software version",
        )
    for part in (pkg["namespace"], pkg["id"], m["id"]):
        _require(_fits(part, _PAGE["properties"]["id"]), "invalid module identity")
    # Check spelling only. R1 manifests intentionally ship without executables.
    cmd = m["command"]
    _require(
        isinstance(cmd, list)
        and bool(cmd)
        and all(isinstance(a, str) and "\x00" not in a for a in cmd)
        and "/" in cmd[0]
        and not cmd[0].startswith("/")
        and not cmd[0].endswith(("/", "/."))
        and ".." not in cmd[0].split("/"),
        "invalid package command",
    )
    deps = m.get("requires", [])
    _strings([dep["service"] for dep in deps])
    for dep in deps:
        _version(dep["version"])
        _require(
            _fits(dep["service"], _CALL["properties"]["service"])
            and type(dep.get("optional", False)) is bool,
            "invalid service dependency",
        )
    _require(
        type(package["manifest_version"]) is int
        and package["manifest_version"] == 1
        and m["protocol"] == "1.0",
        "unsupported manifest/protocol",
    )
    name = ".".join([pkg["namespace"], pkg["id"], m["id"]])
    module = catalog.pop(name)
    ear = m["extensions"]["ear"]
    app = ear["app"]
    _require(
        type(ear["version"]) is int
        and ear["version"] == 1
        and ear["role"] == module["role"] == "app"
        and m["version"] == module["version"]
        and m["name"] == module["name"],
        "module mismatch",
    )
    _require(
        _strings(ear.get("permissions", []))
        == _strings(module["requested_permissions"])
        <= _PERMISSIONS
        and _strings(module["granted_permissions"]) <= set(module["requested_permissions"]),
        "permission mismatch",
    )
    scopes = _strings([s["id"] for s in module.get("egress_scopes", [])])
    granted_scopes = _strings(module.get("granted_scope_ids", []))
    _require(
        granted_scopes <= scopes
        and bool(granted_scopes) == ("data.egress" in module["granted_permissions"]),
        "invalid external data scope",
    )
    _require(_exports(app) == _exports(module), "catalog exports differ")
    for export in app["exports"]:
        versions = _strings(m["provides"][export["service"]])
        offered = dict(_version(v) for v in versions)
        major, minor = _version(export["version"])
        _require(
            len(offered) == len(versions) and offered.get(major, -1) >= minor, "unavailable version"
        )
    _require(
        bool(app["ui"])
        and app["ui"].keys() == module["ui"].keys() <= {"default", "desktop", "phone"},
        "UI variants differ",
    )
    signature = None
    calls = {}
    for variant, resource in app["ui"].items():
        _require(
            bool(re.fullmatch(r"[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)*\.json", resource)),
            "expected local example page basename",
        )
        page = read_json(path.parent / resource)
        validate_page(page, module)
        ui = module["ui"][variant]
        _require(
            type(ui["schema_version"]) is int
            and ui["schema_version"] == page["schema_version"]
            and _strings(ui["requires"]) == set(page["requires"]),
            "UI metadata mismatch",
        )
        current = _signature(page)
        _require(signature is None or signature == current, "variant changes behavior")
        signature = current
        calls = page["calls"]
    return name, calls


def validate_bundle(root: Path) -> None:
    """Check flat example resources and calls. Do not resolve or execute program entries."""
    examples = root / "examples"
    try:
        _require(not examples.is_symlink(), "invalid examples directory")
        modules = read_json(examples / "catalog.json")["modules"]
        catalog = {m["id"]: m for m in modules}
        _require(
            bool(catalog)
            and len(catalog)
            == len(modules)
            == len(_strings([m["installation_id"] for m in modules])),
            "duplicate or missing module",
        )
        remaining = catalog.copy()
        expected = {}
        for path in sorted(examples.glob("*.package.toml")):
            name, calls = _package(path, remaining)
            for slot, call in calls.items():
                keys = set(call["arguments"])
                if slot not in ("load", "index"):
                    keys.add("request_id")
                expected[path.name.removesuffix(".package.toml") + "." + slot] = (
                    name,
                    _route(call),
                    keys,
                )
        _require(not remaining, "missing manifest")
        for case in read_json(examples / "calls.json"):
            r = case["request"]
            validate_call(r)
            m = catalog[r["app_id"]]
            _require(
                all(r[k] == m[k] for k in ("app_revision", "installation_id"))
                and expected.pop(case["id"]) == (m["id"], _route(r), r["arguments"].keys()),
                "wrong example target or parameters",
            )
        _require(not expected, "missing method vector")
    except Invalid:
        raise
    except (KeyError, IndexError, TypeError, AttributeError, ValueError, OSError, RecursionError):
        raise Invalid("semantic", "malformed preview bundle") from None
