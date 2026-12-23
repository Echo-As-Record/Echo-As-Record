"""只用于联调的独立 App。业务数据在模块私有 SQLite，Core 不认识文档字段。"""

import asyncio
import hashlib
import json
import tomllib
from pathlib import Path
from zoneinfo import ZoneInfoNotFoundError

from dated_documents import Documents, check, day, identifier
from tenon_rpc import Frame, Link, Rejected, connect


class Setlists(Documents):
    async def invoke(
        self,
        link: Link,
        binding: str,
        parent: int,
        context: str,
        subject: str,
        params: Frame,
        args: Frame,
    ) -> Frame:
        slots = [
            k
            for k, v in self.page["calls"].items()
            if all(v[x] == params[x] for x in ("service", "version", "method"))
        ]
        check(len(slots) == 1)
        slot = slots[0]
        mapping = self.page["calls"][slot]["arguments"]
        check(
            set(args)
            == set(mapping)
            | ({"request_id"} if slot not in ("index", "load") else set())
        )
        if slot == "index":
            bounds = {v: day(args[k]) for k, v in mapping.items()}
            start, end = bounds["view.start_date"], bounds["view.end_date"]
            check(0 < (end - start).days <= 366)
            dates = self.db.execute(
                "SELECT day FROM docs WHERE subject=? AND day>=? AND day<? ORDER BY day",
                (subject, str(start), str(end)),
            )
            return {
                self.page["filters"][0]["marks"].split(".")[-1]: [r[0] for r in dates]
            }
        stamp = day(args[self.date_key])
        if slot == "load":
            result = {self.doc: self.load(subject, str(stamp))}
            return result
        digest = hashlib.sha256(
            json.dumps([slot, args], sort_keys=True).encode()
        ).hexdigest()
        saved = self.repeat(subject, identifier(args["request_id"]), digest)
        if saved is not None:
            return saved
        rows = args.get(self.field, [])
        check(slot in ("save", "delete"))
        return self.save(subject, slot, args, digest, rows)


async def main() -> None:
    manifest = tomllib.loads(Path("package.toml").read_text(encoding="utf-8"))
    module = manifest["modules"][0]
    page = json.loads(
        Path(module["extensions"]["ear"]["app"]["ui"]["default"]).read_bytes()
    )
    proof = json.loads(Path("ear-delivery.json").read_bytes())["proof"]
    name = (
        f"{manifest['package']['namespace']}.{manifest['package']['id']}.{module['id']}"
    )
    link = await connect("ear.context", "ear.core.main")
    docs: Setlists

    async def start(_: Frame) -> None:
        nonlocal docs
        docs = Setlists(Path(link.resources["data"]) / "documents.sqlite3", page)

    async def handle(i: int, params: Frame) -> Frame:
        binding = link.binding
        if (
            not binding
            or params["caller"]["module"] != "ear.core.main"
            or set(params["arguments"]) != {"user_context"}
        ):
            raise Rejected("permission-denied")
        context = params["arguments"]["user_context"]
        resolved = await link.call(
            binding, "resolve", {"user_context": context, "proof": proof}, parent=i
        )
        try:
            body = await docs.invoke(
                link,
                binding,
                i,
                context,
                resolved["subject"],
                params,
                resolved["input"],
            )
        except (
            KeyError,
            ValueError,
            TypeError,
            AttributeError,
            OverflowError,
            ZoneInfoNotFoundError,
        ):
            raise Rejected("invalid-input") from None
        return {"status": 200, "body": body}

    await link.run(name, module["version"], start, handle, link.stopping.wait)


if __name__ == "__main__":
    asyncio.run(main())
