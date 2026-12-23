"""Generic dated-list consumer: no domain IDs, field names or service names."""

from copy import deepcopy
from datetime import date

from .ids import new_id


def select_variant(module, client, capabilities):
    """Honor an explicit override even if default would be easier to render."""
    variants = module["ui"]
    variant = client if client in variants else "default"
    spec = variants.get(variant)
    if not spec or spec["schema_version"] != 1 or not set(spec["requires"]).issubset(capabilities):
        raise ValueError("unsupported capability or version")
    return variant


def _match(condition, flags, data):
    if "flag" in condition:
        return condition["flag"] in flags and flags[condition["flag"]] is condition["is"]
    value = data
    for field in condition["path"].split("."):
        if not isinstance(value, dict) or field not in value:
            return False
        value = value[field]
    if condition["op"] == "empty":
        return value is None or value == "" or value == []
    return (
        condition["op"] == "eq"
        and type(value) is type(condition["value"])
        and value == condition["value"]
    )


class Editor:
    """Deterministic reference for binding, stale reads and draft/ack semantics, not a renderer."""

    def __init__(
        self,
        module,
        page,
        day,
        timezone="Asia/Shanghai",
        *,
        account=("mock", "alpha"),
        capabilities=None,
    ):
        if not module["enabled"]:
            raise ValueError("module disabled")
        if capabilities is not None and not set(page["requires"]).issubset(capabilities):
            raise ValueError("unsupported capability")
        self.account = account
        self.frozen = False
        self.original = None
        self.index = None
        self.module = deepcopy(module)
        self.page = page
        self.day = day
        self.timezone = timezone
        self.doc = page["document"]["source"].split(".")[-1]
        self.field = page["document"]["list_field"]
        self.layout = page["content"][0]["content"][0]
        self.key = self.layout.get("key", "id")
        self.date_key = next(
            k for k, v in page["calls"]["load"]["arguments"].items() if v == "view.date"
        )
        self.seq = 0
        self.loaded = None
        self.read_only = False
        self.draft = None
        self.pending = None
        self.conflict = False

    @property
    def scope(self):
        return [
            *self.account,
            self.module["installation_id"],
            self.module["app_revision"],
            self.page["id"],
            self.day,
        ]

    @property
    def dirty(self):
        return self.draft is not None and (
            self.draft["base_revision"] is None or self.draft["list"] != self.original
        )

    def snapshot(self):
        """Synthetic state for a trusted test adapter; never store tokens or server context."""
        if self.draft is None or self.frozen:
            raise ValueError("no active draft")
        return deepcopy(
            {
                "scope": self.scope,
                "draft": self.draft,
                "original": self.original,
                "pending": self.pending,
            }
        )

    def restore(self, snapshot):
        # The caller must reauthenticate and fetch current data before restoring.
        if (
            self.frozen
            or self.loaded is None
            or self.draft is not None
            or self.scope != snapshot["scope"]
        ):
            raise ValueError("cannot restore into this view")
        self._check_items(snapshot["draft"]["list"])
        self.draft = deepcopy(snapshot["draft"])
        self.original = deepcopy(snapshot["original"])
        self.pending = deepcopy(snapshot["pending"])
        self.receive(self.seq, self.loaded)

    def invalidate(self):
        """Stop using a view on logout, withdrawal of access or delivery change."""
        self.seq += 1
        self.frozen = True
        self.loaded = self.pending = self.original = self.draft = self.index = None

    def select_day(self, day):
        if self.draft is not None or self.frozen:
            raise ValueError("resolve draft or reopen view first")
        self.seq += 1
        self.day = day
        self.loaded = self.index = None
        self.read_only = False

    def rejected(self, request, reason):
        if self.pending is None or self.pending != request:
            raise ValueError("unexpected rejection")
        if reason in ("module-disabled", "app-revision-mismatch", "installation-not-found"):
            # The trusted host can retain a locked copy on temporary disable/upgrade;
            # never transfer it to a different user, installation or delivery revision.
            locked = None if reason == "installation-not-found" else self.snapshot()
            self.invalidate()
            return locked
        elif reason in ("revision-conflict", "validation-error"):
            self.pending = None
            self.conflict = reason == "revision-conflict"
        # Unknown outcome: leave original request untouched; never resubmit here.

    def begin_read(self):
        self.seq += 1
        return self.seq, self.request("load")

    def receive(self, seq, result):
        if self.frozen or seq != self.seq:
            return False
        value = result[self.doc]
        read_only = False
        if value is not None:
            if value[self.date_key] != self.day or not value["id"] or not value["revision"]:
                raise ValueError("wrong read target")
            read_only = self._check_items(value[self.field], allow_extensions=True)
        if self.draft is not None:
            base = self.draft["base_revision"]
            self.conflict = (
                value is not None
                if base is None
                else value is None or (value["id"], value["revision"]) != (self.draft["id"], base)
            )
        self.loaded = deepcopy(result)
        self.read_only = read_only
        return True

    def _check_items(self, items, *, allow_extensions=False):
        fields = {f["bind"].split(".")[1] for f in self.layout["edit"]}
        known = fields | {self.key}
        if not isinstance(items, list) or any(
            not isinstance(row, dict)
            or not known.issubset(row)
            or any(not isinstance(row[k], str) for k in known)
            for row in items
        ):
            raise ValueError("unexpected editable data")
        extended = any(set(row) != known for row in items)
        if extended and not allow_extensions:
            raise ValueError("unexpected editable data")
        ids = [row[self.key] for row in items]
        if any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(ids):
            raise ValueError("missing or duplicate item identity")
        return extended

    def _valid_draft(self):
        if self.draft is None:
            return False
        self._check_items(self.draft["list"])
        for row in self.draft["list"]:
            for field in self.layout["edit"]:
                value = row[field["bind"].split(".")[1]]
                if (
                    not isinstance(value, str)
                    or len(value) > field["max_chars"]
                    or (field["required"] and not value.strip())
                    or (not field["multiline"] and value and value.splitlines() != [value])
                ):
                    return False
        return True

    def allowed(self, intent):
        """A condition may narrow a built-in guard, never enable a forbidden write."""
        if self.frozen or self.read_only or self.loaded is None or self.pending is not None:
            return False
        action = next((a for a in self.page["actions"] if a["intent"] == intent), None)
        if not action:
            return False
        field = self.page["document"].get("generation", "").split(".")[-1]
        status = self.loaded.get(field, {}).get("status")
        exists = self.loaded[self.doc] is not None
        editing = self.draft is not None
        valid = self._valid_draft()
        guard = {
            "edit": not editing,
            "discard": editing,
            "save": editing and valid and self.dirty and not self.conflict,
            "delete": not editing and exists,
            "generate": not editing and status in ("idle", "failed"),
        }
        flags = {
            "exists": exists,
            "editing": editing,
            "dirty": self.dirty,
            "running": status == "running",
            "saving": self.pending is not None,
            "conflict": self.conflict,
            "valid": valid,
        }
        state = {"view": {"date": self.day}, "data": {"load": self.loaded, "index": self.index}}
        return guard[intent] and all(_match(c, flags, state) for c in action.get("when", []))

    def edit(self):
        if self.loaded is None or not self.allowed("edit"):
            raise ValueError("load first or finish existing draft")
        value = self.loaded[self.doc]
        self.draft = {
            "id": value["id"] if value else new_id(),
            "base_revision": value["revision"] if value else None,
            "list": deepcopy(value[self.field]) if value else [],
        }
        self.original = deepcopy(self.draft["list"])
        return self.draft["list"]

    def discard(self, *, confirmed=False):
        if not self.allowed("discard"):
            raise ValueError("discard unavailable")
        if self.dirty and not confirmed:
            raise ValueError("confirmation required")
        self.original = self.draft = None
        self.conflict = False

    def request(self, slot, *, confirmed=False):
        if self.frozen:
            raise ValueError("view unavailable")
        call = self.page["calls"][slot]
        if slot not in ("index", "load"):
            if not self.allowed(slot):
                raise ValueError("operation unavailable")
            action = next(a for a in self.page["actions"] if a["intent"] == slot)
            if (action["destructive"] or slot in ("delete", "generate")) and not confirmed:
                raise ValueError("confirmation required")
        start = date.fromisoformat(self.day).replace(day=1)
        end = date(start.year + int(start.month == 12), start.month % 12 + 1, 1)
        values = {
            "view": {
                "date": self.day,
                "timezone": self.timezone,
                "start_date": str(start),
                "end_date": str(end),
            },
            "draft": self.draft,
            "data": (self.loaded or {}).get(self.doc) or {"id": None, "revision": None},
        }
        args = {}
        for arg, src in call["arguments"].items():
            namespace, key = src.split(".")
            args[arg] = deepcopy(values[namespace][key])
        if slot not in ("index", "load"):
            args["request_id"] = new_id()
        result = {
            "app_id": self.module["id"],
            "installation_id": self.module["installation_id"],
            "app_revision": self.module["app_revision"],
            **call,
            "arguments": args,
        }
        if slot == "save":
            self.pending = deepcopy(result)
        return result

    def retry_save(self):
        if self.frozen or self.read_only or self.loaded is None or self.pending is None:
            raise ValueError("retry unavailable")
        return deepcopy(self.pending)

    def ack(self, request, value):
        if self.read_only:
            raise ValueError("read-only: reconcile before clearing draft")
        if self.pending is None or self.pending != request or self.draft is None:
            raise ValueError("unexpected acknowledgement")
        if (
            value["id"] != self.draft["id"]
            or value[self.date_key] != self.day
            or not value["revision"]
            or value["revision"] == self.draft["base_revision"]
        ):
            raise ValueError("wrong save target")
        self._check_items(value[self.field])
        self.seq += 1
        submitted = request["arguments"][
            next(k for k, v in self.page["calls"]["save"]["arguments"].items() if v == "draft.list")
        ]
        if submitted != value[self.field] or self.draft["list"] != submitted:
            raise ValueError("changed since submission")
        # A replay receipt may predate a different server edit: reload before editing again.
        self.loaded = None
        self.draft = self.pending = self.original = None
        self.conflict = False


def demo(gateway, user):
    def get(path):
        return gateway.dispatch(user, "GET", path)[1]

    def post(req):
        return gateway.dispatch(user, "POST", "/app-calls", req)[1]

    result = []
    for mod in get("/modules")["modules"]:
        if not mod["enabled"]:
            continue
        page = get("/modules/{installation_id}/resources/{app_revision}/default".format(**mod))
        editor = Editor(mod, page, "2026-12-21", account=("mock", user))
        seq, req = editor.begin_read()
        editor.receive(seq, post(req))
        items = editor.edit()
        for n in (1, 2):
            row = {f["bind"].split(".")[1]: f"{f['label']} {n}" for f in editor.layout["edit"]}
            items.append({editor.key: new_id(), **row})
        req = editor.request("save")
        editor.ack(req, post(req))
        seq, req = editor.begin_read()
        editor.receive(seq, post(req))
        editor.edit().reverse()
        update = editor.request("save")
        editor.ack(update, post(update))
        seq, req = editor.begin_read()
        editor.receive(seq, post(req))
        result.append(
            {"page": page["title"], "result": editor.loaded, "index": post(editor.request("index"))}
        )
    return result
