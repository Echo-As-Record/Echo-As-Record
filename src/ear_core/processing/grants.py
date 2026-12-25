"""按模块、账号保存处理器输入授权。升级取集合交集，不按规则名称或顺序继承。"""

from itertools import product

from ..raw_data.models import RawData
from .declarations import InputRule, ProcessorSpec

# 仅编码处理器获准的输入交集；应用外发范围独立保存。
# 三个标识符的语法均不允许 |、独立的 * 或 -。* 是不限，- 是显式无格式。
Atom = tuple[str, str, str]


def atoms(spec: ProcessorSpec) -> set[Atom]:
    values: set[Atom] = set()
    for rule in spec.inputs:
        formats = rule.formats or ["-" if rule.unformatted else "*"]
        for fmt, media in product(formats, rule.media_types or ["*"]):
            values.add((rule.type, fmt, media))
    return values


def _covers(grants: set[Atom], atom: Atom) -> bool:
    kind, fmt, media = atom
    return any((kind, f, m) in grants for f, m in product((fmt, "*"), (media, "*")))


def permits(grants: set[Atom], raw: RawData) -> bool:
    return _covers(grants, (raw.type, raw.format or "-", raw.media_type or "-"))


def needs_confirmation(grants: set[Atom], spec: ProcessorSpec) -> bool:
    return any(not _covers(grants, atom) for atom in atoms(spec))


def encode(grants: set[Atom]) -> list[str]:
    return ["|".join(atom) for atom in sorted(grants)]


def decode(scopes: list[str]) -> set[Atom]:
    result: set[Atom] = set()
    for value in scopes:
        kind, fmt, media = value.split("|")
        result.add((kind, fmt, media))
    return result


def describe(grants: set[Atom]) -> list[InputRule]:
    return [
        InputRule(
            type=kind,
            unformatted=fmt == "-",
            formats=None if fmt in ("-", "*") else [fmt],
            media_types=None if media == "*" else [media],
        )
        for kind, fmt, media in sorted(grants)
    ]


def intersect(grants: set[Atom], scope: set[Atom]) -> set[Atom]:
    result: set[Atom] = set()
    for kind, fmt, media in grants:
        for k, f, m in scope:
            if (
                kind != k
                or (fmt != f and "*" not in (fmt, f))
                or (media != m and "*" not in (media, m))
            ):
                continue
            result.add((kind, f if fmt == "*" else fmt, m if media == "*" else media))
            if len(result) > 512:
                raise ValueError("input scope intersection too large; review upgrade")
    return result
