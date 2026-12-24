"""按安装、账号保存处理器输入授权。升级取集合交集，不按规则名称或顺序继承。"""

from itertools import product
from uuid import UUID, uuid7

from psycopg import Connection
from psycopg.rows import DictRow

from ..raw_data.models import RawData
from .declarations import InputRule, ProcessorSpec

# v4 的 module_access.scopes 按角色解释：App 是外发范围 ID，处理器是输入条件。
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


def _encode(grants: set[Atom]) -> list[str]:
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


def preserve(
    conn: Connection[DictRow], installation_id: UUID, spec: ProcessorSpec
) -> None:
    """仅在安装行排他锁下调用。缩减后再扩回，原先被撤销的部分也须重新确认。"""
    scope = atoms(spec)
    rows = conn.execute(
        "SELECT user_id,scopes FROM module_access WHERE installation_id=%s FOR UPDATE",
        (installation_id,),
    )
    for row in rows:
        remaining = intersect(decode(row["scopes"]), scope)
        conn.execute(
            "UPDATE module_access SET scopes=%s,policy_revision=%s WHERE installation_id=%s AND user_id=%s",
            (_encode(remaining), uuid7(), installation_id, row["user_id"]),
        )


def save_grants(
    conn: Connection[DictRow],
    user: int,
    installation_id: UUID,
    spec: ProcessorSpec,
    *,
    enabled: bool,
    confirm: bool,
) -> None:
    """开关和任务修订仍由 processor_access 唯一决定。范围修订只在批准新范围时变更。"""
    row = conn.execute(
        "SELECT scopes FROM module_access WHERE installation_id=%s AND user_id=%s FOR UPDATE",
        (installation_id, user),
    ).fetchone()
    if row is None:
        if enabled:
            conn.execute(
                """INSERT INTO module_access(installation_id,user_id,subject,policy_revision,enabled,permissions,scopes)
                            VALUES(%s,%s,%s,%s,true,'{}',%s)""",
                (installation_id, user, uuid7(), uuid7(), _encode(atoms(spec))),
            )
        return
    if enabled and confirm and needs_confirmation(decode(row["scopes"]), spec):
        conn.execute(
            "UPDATE module_access SET scopes=%s, policy_revision=%s WHERE installation_id=%s AND user_id=%s",
            (_encode(atoms(spec)), uuid7(), installation_id, user),
        )
    conn.execute(
        "UPDATE module_access SET enabled=%s WHERE installation_id=%s AND user_id=%s",
        (enabled, installation_id, user),
    )
