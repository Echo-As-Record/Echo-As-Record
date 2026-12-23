"""Synthetic gateway. Only mock account selectors; no session or network credentials."""

import tomllib
from copy import deepcopy
from pathlib import Path
from threading import RLock
from uuid import uuid4

from .engine import Engine, Problem
from .validate import Invalid, read_json, validate_bundle, validate_call

ROOT = Path(__file__).resolve().parent
USERS = ("alpha", "beta")
MODEL_GRANTS = {"records.read", "data.egress", "model.invoke"}


def _choice_set(values, options):
    if not isinstance(values, list) or not all(isinstance(x, str) for x in values):
        raise Problem(422, "validation-error")
    choices = set(values)
    if len(choices) != len(values) or not choices.issubset(options):
        raise Problem(422, "validation-error")
    return choices


class Gateway:
    """One server lifecycle in memory. All requests share the same admission lock."""

    def __init__(self):
        validate_bundle(ROOT)
        catalog = read_json(ROOT / "examples/catalog.json")["modules"]
        self.pages = {}
        self.accounts = {u: {} for u in USERS}
        self.engine = Engine()
        self.lock = RLock()
        for module in catalog:
            install = module["installation_id"]
            for user in USERS:
                entry = deepcopy(module)
                # alpha represents a user who already enabled the two apps by hand.
                entry["enabled"] = user == "alpha"
                self.accounts[user][install] = entry
        # The file names are a packaging convention for these two fixtures, not dispatch keys.
        for path in sorted((ROOT / "examples").glob("*.package.toml")):
            config = tomllib.loads(path.read_text("utf-8"))
            package = config["package"]
            module = config["modules"][0]
            app_id = f"{package['namespace']}.{package['id']}.{module['id']}"
            ui = module["extensions"]["ear"]["app"]["ui"]
            self.pages[app_id] = {k: read_json(path.parent / v) for k, v in ui.items()}

    def dispatch(self, user, verb, path, body=None):
        with self.lock:
            if user not in self.accounts:
                raise Problem(401, "unauthorized")
            status, value = self._dispatch(user, verb, path, body)
            return status, deepcopy(value)

    def _dispatch(self, user, verb, path, body):
        modules = self.accounts[user]
        if verb == "GET" and path == "/modules":
            return 200, {"modules": sorted(modules.values(), key=lambda m: m["id"])}
        if verb == "POST" and path == "/app-calls":
            try:
                validate_call(body)
            except Invalid:
                raise Problem(422, "validation-error") from None
            entry = modules.get(body["installation_id"])
            if not entry or body["app_id"] != entry["id"]:
                raise Problem(404, "installation-not-found")
            self._access(entry, body["app_revision"])
            for export in entry["exports"]:
                if (body["service"], body["version"]) != (export["service"], export["version"]):
                    continue
                if body["method"] in export["methods"]:
                    if entry["availability"] != "available":
                        raise Problem(503, "service-unavailable")
                    if export["slots"][body["method"]] == "generate":
                        self._allow_generation(entry)
                    return self.engine.call(user, entry, body["method"], body["arguments"])
            raise Problem(404, "method-not-exported")
        if verb == "POST" and path == "/_preview/control":
            return self._control(user, modules, body)
        parts = path.split("/")
        if len(parts) < 3 or parts[:2] != ["", "modules"]:
            raise Problem(404, "not-found")
        entry = modules.get(parts[2])
        if not entry:
            raise Problem(404, "installation-not-found")
        if verb == "GET" and len(parts) == 3:
            return 200, entry
        if verb == "PUT" and parts[3:] == ["access"]:
            return self._update(user, entry, body)
        if verb == "GET" and len(parts) == 6 and parts[3] == "resources":
            self._access(entry, parts[4])
            # Resource paths never flow into filesystem calls.
            page = self.pages[entry["id"]].get(parts[5])
            if page is not None:
                return 200, page
        raise Problem(404, "not-found")

    @staticmethod
    def _access(entry, revision):
        if not entry["enabled"]:
            raise Problem(403, "module-disabled")
        if entry["app_revision"] != revision:
            raise Problem(409, "app-revision-mismatch")

    @staticmethod
    def _allow_generation(entry):
        if (
            not MODEL_GRANTS.issubset(entry["granted_permissions"])
            or "model-demo-r1" not in entry.get("granted_scope_ids", [])
            or not any(scope["id"] == "model-demo-r1" for scope in entry.get("egress_scopes", []))
        ):
            raise Problem(403, "permission-denied")

    def _update(self, user, entry, body):
        keys = {"base_policy_revision", "enabled", "granted_permissions"}
        if (
            not isinstance(body, dict)
            or set(body) not in (keys, keys | {"granted_scope_ids"})
            or type(body["enabled"]) is not bool
        ):
            raise Problem(422, "validation-error")
        if not isinstance(body["base_policy_revision"], str):
            raise Problem(422, "validation-error")
        if body["base_policy_revision"] != entry["policy_revision"]:
            raise Problem(409, "policy-conflict")
        granted = _choice_set(body["granted_permissions"], entry["requested_permissions"])
        scopes = _choice_set(
            body.get("granted_scope_ids", []), [s["id"] for s in entry.get("egress_scopes", [])]
        )
        if bool(scopes) != ("data.egress" in granted):
            raise Problem(422, "validation-error")
        old = set(entry["granted_permissions"])
        previous = set(entry.get("granted_scope_ids", []))
        if not body["enabled"] and (granted - old or scopes - previous):
            raise Problem(403, "permission-denied")
        if not body["enabled"] or (old - granted) & MODEL_GRANTS or previous - scopes:
            self.engine.interrupt(user, entry)
        entry.update(
            enabled=body["enabled"],
            granted_permissions=body["granted_permissions"][:],
            policy_revision="p2" if entry["policy_revision"] == "p1" else str(uuid4()),
        )
        if "egress_scopes" in entry:
            entry["granted_scope_ids"] = body["granted_scope_ids"][:] if scopes else []
        return 200, entry

    def _control(self, user, modules, body):
        if not isinstance(body, dict) or not isinstance(body.get("installation_id"), str):
            raise Problem(422, "validation-error")
        ident = body["installation_id"]
        entry = modules.get(ident)
        if not entry:
            raise Problem(404, "installation-not-found")
        action = body.get("action")
        fields = {"action", "installation_id"}
        if action in ("finish", "fail"):
            if set(body) != fields | {"date", "task_id"} or not all(
                isinstance(body[k], str) and body[k] for k in ("date", "task_id")
            ):
                raise Problem(422, "validation-error")
            self._access(entry, entry["app_revision"])
            if entry["availability"] != "available":
                raise Problem(503, "service-unavailable")
            self._allow_generation(entry)
            return 200, self.engine.finish(
                user, entry, body["date"], fail=action == "fail", task_id=body["task_id"]
            )
        if set(body) != fields or action not in ("restart", "upgrade", "offline", "online"):
            raise Problem(422, "validation-error")
        # Instance-wide events affect both synthetic users, never just the requesting view.
        revision = str(uuid4()) if action == "upgrade" else entry["app_revision"]
        for account, entries in self.accounts.items():
            target = entries[ident]
            if action in ("restart", "upgrade"):
                self.engine.interrupt(account, target)
                target["app_revision"] = revision
            target["availability"] = "unavailable" if action == "offline" else "available"
        return 200, entry
