"""校验 dated_list 页面及方法映射；不负责安装或运行时授权。"""

import json
import math
import re
from pathlib import Path
from typing import Any, cast

Object = dict[str, Any]

_LIMIT = 128 * 1024
_UNSAFE = {"__proto__", "prototype", "constructor"}
_RESERVED = {
    "user_id",
    "user_context",
    "task_context",
    "subject",
    "proof",
    "session",
    "session_id",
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
    "settings",
    "settings_schema",
    "settings_revision",
    "base_settings_revision",
    "granted_permissions",
    "granted_scope_ids",
    "granted_scopes",
}
_PROTECTED = _RESERVED | {
    "id",
    "revision",
    "base_revision",
    "created_at",
    "updated_at",
    "request_id",
}


class Invalid(ValueError):
    def __init__(self, stage: str, reason: str):
        self.stage = stage
        super().__init__(f"{stage}: {reason}")


def _require(test: bool, reason: str, stage: str = "semantic") -> None:
    if not test:
        raise Invalid(stage, reason)


def _unique(pairs: list[tuple[str, Any]]) -> Object:
    obj = dict(pairs)
    _require(len(obj) == len(pairs), "duplicate JSON key", "schema")
    return obj


def _check_json(value: Any, depth: int = 0, *, arguments: bool = False) -> None:
    _require(depth <= 32, "excessive nesting", "schema")
    if isinstance(value, dict):
        for key, item in cast(Object, value).items():
            _require(key not in _UNSAFE, "invalid field", "schema")
            _require(
                not arguments or key not in _RESERVED, "reserved argument", "schema"
            )
            _check_json(key, depth + 1)
            _check_json(item, depth + 1, arguments=arguments)
    elif isinstance(value, list):
        for item in cast(list[Any], value):
            _check_json(item, depth + 1, arguments=arguments)
    elif isinstance(value, str):
        _require(
            not re.search(r"[\x00\ud800-\udfff]", value), "invalid Unicode", "schema"
        )
    else:
        _require(
            value is None
            or isinstance(value, int)
            or (isinstance(value, float) and math.isfinite(value)),
            "invalid JSON value",
            "schema",
        )


def _text(path: Path) -> str:
    _require(
        not path.is_symlink() and path.is_file(), "expected regular file", "schema"
    )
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
    except OSError, ValueError, RecursionError:
        raise Invalid("schema", "unreadable or invalid UTF-8 JSON") from None


# Only these two trusted schemas supply keywords, patterns and local definitions. No URI lookup.
_SCHEMAS = Path(__file__).resolve().parents[3] / "contracts/ui"
_PAGE = read_json(_SCHEMAS / "page.schema.json")
_CALL = read_json(_SCHEMAS / "call.schema.json")
_TYPES: dict[type[Any], str] = {
    str: "string",
    int: "integer",
    bool: "boolean",
    type(None): "null",
    list: "array",
    dict: "object",
}


def _fits(x: Any, rule: Object) -> bool:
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
    if kind and _TYPES.get(type(cast(object, x))) not in (
        kind if isinstance(kind, list) else [kind]
    ):
        return False
    if isinstance(x, dict):
        x = cast(Object, x)
        if (
            not rule.get("minProperties", 0)
            <= len(x)
            <= rule.get("maxProperties", len(x))
        ):
            return False
        if not x.keys() >= set(rule.get("required", [])):
            return False
        for key, value in x.items():
            if "propertyNames" in rule and not _fits(key, rule["propertyNames"]):
                return False
            sub = rule.get("properties", {}).get(
                key, rule.get("additionalProperties", True)
            )
            if sub is False or (
                isinstance(sub, dict) and not _fits(value, cast(Object, sub))
            ):
                return False
    elif isinstance(x, list) and kind == "array":
        x = cast(list[Any], x)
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
            return bool(re.fullmatch(rule["pattern"], x)) and not _UNSAFE.intersection(
                x.split(".")
            )
        if rule.get("minLength") and not x.strip():
            return False
    elif isinstance(x, int) and kind == "integer":
        return rule["minimum"] <= x <= rule["maximum"]
    return True


def _version(value: str) -> tuple[int, int]:
    _require(
        _fits(value, _CALL["properties"]["version"]),
        "invalid service version",
        "schema",
    )
    a, b = map(int, value.split("."))
    _require(max(a, b) < 2**32, "service version overflow", "schema")
    return a, b


def _route(row: Object) -> tuple[str, str, str]:
    _version(row["version"])
    _require(
        all(len(v) <= 64 for v in row["service"].split(".")),
        "service segment too long",
        "schema",
    )
    return row["service"], row["version"], row["method"]


def validate_output(result: Object) -> None:
    # 与输入保留同一组控制字段，禁止模块把受控上下文当作客户端业务字段。
    _check_json(result, arguments=True)


def validate_call(request: Object) -> None:
    """Check the envelope, not ownership, exported routes, request IDs or business values."""
    _check_json(request)
    _require(_fits(request, _CALL), "invalid call envelope", "schema")
    _require(
        all(len(x) <= 64 for x in request["app_id"].split(".")),
        "app segment too long",
        "schema",
    )
    _route(request)
    _check_json(request["arguments"], arguments=True)


def _strings(items: Any) -> set[str]:
    _require(
        isinstance(items, list)
        and all(isinstance(x, str) and x.strip() for x in cast(list[Any], items)),
        "expected string list",
    )
    items = cast(list[str], items)
    result = set(items)
    _require(len(result) == len(items), "duplicate entry")
    return result


def _exports(module: Object) -> dict[tuple[str, str, str], str]:
    result: dict[tuple[str, str, str], str] = {}
    for entry in module["exports"]:
        methods = _strings(entry["methods"])
        _require(
            bool(methods) and methods == entry["slots"].keys(),
            "methods and slots differ",
        )
        for method in methods:
            route = (entry["service"], entry["version"], method)
            _require(route not in result, "ambiguous export")
            result[route] = entry["slots"][method]
    return result


def _semantics(page: Object, module: Object) -> None:
    calls, doc = page["calls"], page["document"]
    listing = page["content"][0]["content"][0]
    readonly = "readonly_list" in page["requires"]
    fields = [f["bind"] for f in listing["read"]]
    _require(len(set(fields)) == len(fields), "repeated binding")
    if readonly:
        _require(
            set(calls) == {"load", "index"}
            and not page["actions"]
            and not listing["edit"]
            and not listing["operations"],
            "read-only page cannot mutate",
        )
    else:
        _require(
            "save" in calls
            and bool(listing["operations"])
            and sorted(fields) == sorted(f["bind"] for f in listing["edit"]),
            "read and edit bindings must pair uniquely",
        )
    key = listing.get("key", "id")
    protected = _PROTECTED | {key}
    _require(
        key not in _PROTECTED - {"id"}
        and all(f.split(".")[1] not in protected for f in fields),
        "identity or protected field is editable",
    )
    column = doc["list_field"]
    date = next(iter(calls["load"]["arguments"]))
    _require(
        listing["bind"] == (doc["source"] + "." if readonly else "draft.") + column
        and column != date
        and not {column, date} & _PROTECTED,
        "invalid document fields",
    )
    generation = "generate" in calls
    _require(
        generation == ("generation" in doc) and doc["source"] != doc.get("generation"),
        "generation binding mismatch",
    )
    needs = (
        {"dated_list", "readonly_list"}
        if readonly
        else {"dated_list", "editable_list", "protected_draft"}
    )
    if generation:
        needs.add("async_generation")
    if any(f["format"] == "markdown" for f in listing["read"]):
        needs.add("markdown")
    _require(needs == set(page["requires"]), "missing or unsupported capabilities")
    actions = page["actions"]
    _strings([a["id"] for a in actions])
    intents = _strings([a["intent"] for a in actions])
    _require(
        intents
        == (
            set()
            if readonly
            else {"edit", "discard"} | (calls.keys() - {"index", "load"})
        ),
        "action/slot mismatch",
    )
    allowed = {"view.date", page["filters"][0]["marks"], doc["source"]}
    allowed.update(
        doc["source"] + "." + x
        for x in (date, column, "id", "revision", "created_at", "updated_at")
    )
    if generation:
        allowed.update(
            [
                doc["generation"],
                doc["generation"] + ".status",
                doc["generation"] + ".reason",
            ]
        )
    for action in actions:
        for cond in action.get("when", []):
            _require(
                "path" not in cond or cond["path"] in allowed, "unknown condition path"
            )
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
    _require(
        readonly or calls["save"]["arguments"].get(column) == "draft.list",
        "list source mismatch",
    )


def validate_page(page: Object, module: Object) -> None:
    """module is the catalog entry, not a raw TOML module."""
    _check_json(page)
    _require(_fits(page, _PAGE), "invalid dated_list structure", "schema")
    _require(
        len(json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode())
        <= _LIMIT,
        "page exceeds 128 KiB",
        "schema",
    )
    try:
        _semantics(page, module)
    except KeyError, IndexError, TypeError, AttributeError:
        raise Invalid("semantic", "malformed module exports") from None


def _signature(page: Object) -> tuple[Any, ...]:
    listing = page["content"][0]["content"][0]
    return (
        page["id"],
        page["calls"],
        page["document"],
        page["filters"][0]["marks"],
        listing.get("key", "id"),
        set(listing["operations"]),
        {
            f["bind"]: (f["required"], f["max_chars"], f["multiline"])
            for f in listing["edit"]
        },
        {f["bind"]: f["format"] for f in listing["read"]},
        {a["intent"]: (a["destructive"], a.get("when", [])) for a in page["actions"]},
    )


def validate_pages(pages: dict[str, Object], exports: list[Object]) -> None:
    _require(
        "default" in pages and pages.keys() <= {"default", "desktop", "phone"},
        "invalid variants",
    )
    for page in pages.values():
        validate_page(page, {"exports": exports})
        _require(
            _signature(page) == _signature(pages["default"]),
            "variant changes operation semantics",
        )
