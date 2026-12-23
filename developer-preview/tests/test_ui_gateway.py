"""Reference interactions over loopback + in-memory admission; no outside service."""

import json
import threading
import unittest
from copy import deepcopy
from http.client import HTTPConnection
from unittest.mock import patch

from ui.bindings import Editor, demo, new_id
from ui.engine import Problem
from ui.gateway import ROOT, Gateway
from ui.server import PREFIX, PreviewServer
from ui.validate import read_json

CALLS = {v["id"]: v for v in read_json(ROOT / "examples/calls.json")}
ACCESS = read_json(ROOT / "examples/access.json")
DAY = "2026-12-21"


class CompatibilityTests(unittest.TestCase):
    def test_extra_item_fields_read_only_for_both_domains(self):
        gateway = Gateway()
        fixtures = read_json(ROOT / "cases/interactions.json")
        for page in ("report", "rehearsal"):
            case = next(c for c in fixtures if c["id"] == page + "-unknown-field")
            call = CALLS[page + ".load"]
            module = gateway.accounts["alpha"][call["request"]["installation_id"]]
            editor = Editor(module, read_json(ROOT / f"examples/{page}.page.json"), DAY)
            current = call["response"]
            extended = case["initial"]["loaded_value"]
            editor.receive(editor.seq, extended)
            self.assertEqual(editor.loaded, extended)
            self.assertEqual(editor.read_only, case["expect"]["read_only"])
            with self.assertRaises(ValueError):
                editor.edit()
            for slot in editor.page["calls"].keys() - {"load", "index"}:
                with self.assertRaises(ValueError):
                    editor.request(slot, confirmed=True)
            editor.receive(editor.seq, current)
            self.assertFalse(editor.read_only)
            rows = editor.edit()
            rows.reverse()
            sent = editor.request("save")
            editor.receive(editor.seq, extended)
            self.assertEqual(editor.pending, sent)
            assert editor.draft is not None
            self.assertEqual(editor.draft["list"], rows)
            with self.assertRaises(ValueError):
                editor.retry_save()
            for corrupt in (None, 1):
                invalid = deepcopy(extended)
                row = invalid[editor.doc][editor.field][0]
                field = editor.layout["edit"][0]["bind"].split(".")[1]
                if corrupt is None:
                    del row[field]
                else:
                    row[field] = corrupt
                with self.assertRaises(ValueError):
                    editor.receive(editor.seq, invalid)
            self.assertTrue(editor.read_only)
            editor.receive(editor.seq, current)
            self.assertEqual(editor.retry_save(), sent)

    def test_policy_and_runtime_target_are_distinct(self):
        g = Gateway()
        req = CALLS["report.generate"]["request"]
        ident = req["installation_id"]
        path = f"/modules/{ident}/access"
        entry = g.accounts["alpha"][ident]
        cases = {v["id"]: v for v in read_json(ROOT / "cases/access.json")}
        policy = cases["bad-target-policy"]
        update = {
            "base_policy_revision": entry["policy_revision"],
            "enabled": True,
            "granted_permissions": policy["grants"],
            "granted_scope_ids": [],
        }
        with self.assertRaises(Problem) as rejected:
            g.dispatch("alpha", "PUT", path, update)
        self.assertEqual(rejected.exception.status, policy["context"]["status"])
        update["granted_scope_ids"] = ["model-demo-r1"]
        g.dispatch("alpha", "PUT", path, update)
        entry["egress_scopes"] = []
        with self.assertRaises(Problem) as denied:
            g.dispatch("alpha", "POST", "/app-calls", req)
        self.assertEqual(denied.exception.status, cases["bad-target-expired"]["context"]["status"])


class LoopbackTests(unittest.TestCase):
    def setUp(self):
        server = PreviewServer()
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        self.port = server.server_port

    def request(
        self, verb, path, body=None, *, user: str | None = "alpha", status=200, headers=None
    ):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=4)
        params = {"Content-Type": "application/json"}
        if user:
            params["X-Preview-Account"] = user
        try:
            payload = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
            conn.request(
                verb, path if path == "/info" else PREFIX + path, payload, params | (headers or {})
            )
            r = conn.getresponse()
            data = json.loads(r.read())
            self.assertEqual(r.status, status, data)
            self.assertEqual(r.getheader("Cache-Control"), "no-store")
            if status >= 400:
                self.assertEqual(r.getheader("Content-Type"), "application/problem+json")
                self.assertEqual(data["status"], status)
            return data
        finally:
            conn.close()

    def post(self, req, **kw):
        return self.request("POST", "/app-calls", req, **kw)

    def test_transport_boundaries(self):
        self.assertEqual(self.request("GET", "/info", user=None)["mode"], "mock")
        self.request("GET", "/modules", user=None, status=401)
        self.request("GET", "/modules", user="unknown", status=401)
        for key in ("Authorization", "Cookie", "Origin", "Host", "Transfer-Encoding"):
            self.request("GET", "/modules", headers={key: "invalid"}, status=400)
        for invalid in (
            b"[]",
            b'{"test":NaN}',
            b"{}{}",
            b'{"test":1,"test":2}',
            b"\xff",
            b'{"x":"\\ud800"}',
        ):
            self.post(invalid, status=422 if invalid == b"[]" else 400)
        self.post(b"{}", headers={"Content-Type": "text/plain"}, status=415)
        self.post(b" " * 262145, status=413)
        self.request("GET", "/modules/../secrets", status=404)

    def test_two_apps_same_client(self):
        for m in self.request("GET", "/modules")["modules"]:
            path = "/modules/" + m["installation_id"]
            self.assertEqual(self.request("GET", path), m)
            ui = path + "/resources/" + m["app_revision"] + "/default"
            page = self.request("GET", ui)
            self.request("GET", ui, user="beta", status=403)
            self.request("GET", ui + "/extra", status=404)
            editor = Editor(m, page, DAY)
            seq, req = editor.begin_read()
            editor.receive(seq, self.post(req))
            assert editor.loaded is not None
            self.assertIsNone(editor.loaded[editor.doc])
            editor.edit().append(
                {
                    editor.key: new_id(),
                    **{f["bind"].split(".")[1]: "测试" for f in editor.layout["edit"]},
                }
            )
            save = editor.request("save")
            created = self.post(save)
            self.assertEqual(created, self.post(save))
            editor.ack(save, created)
            seq, read = editor.begin_read()
            editor.receive(seq, self.post(read))
            self.assertEqual(
                self.post(editor.request("index")),
                {page["filters"][0]["marks"].split(".")[-1]: [DAY]},
            )
            self.request(
                "PUT",
                path + "/access",
                {"enabled": True, "base_policy_revision": "p1", "granted_permissions": []},
                user="beta",
            )
            self.assertIsNone(self.post(read, user="beta")[editor.doc])
            self.assertEqual(self.post(editor.request("delete", confirmed=True)), {"deleted": True})
            self.assertIsNone(self.post(read)[editor.doc])

    def test_policy_generation_and_revocation(self):
        first = ACCESS[0]["request"]
        path = first["path"]
        grant = first["body"]
        r = deepcopy(CALLS["report.generate"]["request"])
        r["arguments"].update(id=None, base_revision=None)
        self.post(r, status=403)
        self.request("PUT", path, grant | {"granted_scope_ids": ["other"]}, status=422)
        self.request("PUT", path, grant | {"enabled": False}, status=403)
        self.assertEqual(self.request("PUT", path, grant), ACCESS[0]["response"])
        self.request("PUT", path, ACCESS[1]["request"]["body"], status=409)
        self.assertEqual(self.post(r, status=202), self.post(r, status=202))
        get = CALLS["report.load"]["request"]
        task = self.post(get)["generation"]["task_id"]
        ctrl = {
            "installation_id": r["installation_id"],
            "action": "finish",
            "task_id": task,
            "date": DAY,
        }
        control = "/_preview/control"
        got = self.request("POST", control, ctrl)
        self.assertEqual(got["generation"]["status"], "idle")
        self.assertEqual(self.post(get), got)
        self.assertEqual(self.post(r, status=202), {"status": "running"})
        self.assertEqual(self.post(get), got)
        r["arguments"].update(
            id=got["report"]["id"], base_revision=got["report"]["revision"], request_id=new_id()
        )
        self.post(r, status=202)
        newtask = self.post(get)["generation"]["task_id"]
        self.assertNotEqual(task, newtask)
        self.assertEqual(self.request("POST", control, ctrl)["generation"]["task_id"], newtask)
        self.request(
            "PUT",
            path,
            grant
            | {"base_policy_revision": "p2", "granted_permissions": [], "granted_scope_ids": []},
        )
        self.request("POST", control, ctrl | {"task_id": newtask}, status=403)
        self.post(r, status=403)
        current = self.post(get)
        self.assertEqual(current["report"], got["report"])
        self.assertEqual(current["generation"]["status"], "failed")

    def test_control_failure_and_recovery(self):
        grant = ACCESS[0]["request"]
        self.request("PUT", grant["path"], grant["body"])
        start = deepcopy(CALLS["report.generate"]["request"])
        load = CALLS["report.load"]["request"]
        ctrl = "/_preview/control"
        for name, reason in [("fail", "model_unavailable"), ("restart", "interrupted")]:
            start["arguments"].update(id=None, base_revision=None, request_id=new_id())
            self.post(start, status=202)
            task = self.post(load)["generation"]["task_id"]
            body = {"action": name, "installation_id": load["installation_id"]}
            if name == "fail":
                self.request("POST", ctrl, body, status=422)
                body.update(date=DAY, task_id=task)
            self.request("POST", ctrl, body)
            result = self.post(load)
            self.assertIsNone(result["report"])
            self.assertEqual(result["generation"], {"status": "failed", "reason": reason})

    def test_offline_and_upgrade(self):
        req = CALLS["report.load"]["request"]
        control = "/_preview/control"

        def send(action):
            return self.request(
                "POST", control, {"installation_id": req["installation_id"], "action": action}
            )

        send("offline")
        self.post(req, status=503)
        send("online")
        self.post(req)
        moved = send("upgrade")
        self.post(req, status=409)
        self.post(req | {"app_revision": moved["app_revision"]})
        self.request(
            "GET",
            f"/modules/{req['installation_id']}/resources/{req['app_revision']}/default",
            status=409,
        )

    def test_untrusted_fields_and_stale_targets(self):
        req = CALLS["report.load"]["request"]
        self.post(req | {"method": "private"}, status=404)
        self.post(req | {"version": "2.0"}, status=404)
        self.post(req | {"arguments": {"date": DAY, "user_id": "beta"}}, status=422)
        for case in read_json(ROOT / "cases/rejections.json"):
            if case["reject_at"] not in ("gateway", "business"):
                continue
            with self.subTest(case=case["id"]):
                r = deepcopy(CALLS[case["target"]]["request"])
                obj = r
                *parts, last = case["set_pointer"].split("/")[1:]
                for key in parts:
                    obj = obj[int(key)] if isinstance(obj, list) else obj[key]
                obj[last] = case["value"]
                self.post(
                    r,
                    status={
                        "cross-app": 404,
                        "old-delivery": 409,
                        "duplicate-item": 422,
                        "old-revision": 409,
                    }[case["id"]],
                )


class ReferenceTests(unittest.TestCase):
    def test_two_distinct_apps(self):
        results = demo(Gateway(), "alpha")
        self.assertEqual(len(results), 2)
        for row in results:
            self.assertEqual(list(row["index"].values()), [[DAY]])

    def test_bound_payloads_and_late_reads(self):
        for name, m in zip(
            ("report", "rehearsal"),
            read_json(ROOT / "examples/catalog.json")["modules"],
            strict=True,
        ):
            page = read_json(ROOT / f"examples/{name}.page.json")
            e = Editor(m, page, DAY)
            old, _ = e.begin_read()
            seq, req = e.begin_read()
            data = CALLS[name + ".load"]
            self.assertEqual(req, data["request"])
            self.assertEqual(e.request("index"), CALLS[name + ".index"]["request"])
            self.assertTrue(e.receive(seq, data["response"]))
            self.assertFalse(e.receive(old, {e.doc: None}))
            for slot in page["calls"].keys() & {"delete", "generate"}:
                with self.assertRaises(ValueError):
                    e.request(slot)
                v = CALLS[name + "." + slot]["request"]
                with patch("ui.bindings.new_id", return_value=v["arguments"]["request_id"]):
                    self.assertEqual(e.request(slot, confirmed=True), v)
            items = e.edit()
            items.reverse()
            items[0][e.layout["edit"][1]["bind"].split(".")[1]] = "修订后的文字"
            expected = CALLS[name + ".save"]
            with patch(
                "ui.bindings.new_id", return_value=expected["request"]["arguments"]["request_id"]
            ):
                save = e.request("save")
                self.assertEqual(save, expected["request"])
            with self.assertRaises(ValueError):
                e.request("save")
            e.ack(save, expected["response"])
            self.assertIsNone(e.draft)
            self.assertFalse(e.receive(seq, data["response"]))

    def test_two_editors_keep_draft_when_save_conflicts(self):
        g = Gateway()
        m = read_json(ROOT / "examples/catalog.json")["modules"][0]

        def call(req):
            return g.dispatch("alpha", "POST", "/app-calls", req)[1]

        a, b = [Editor(m, read_json(ROOT / "examples/report.page.json"), DAY) for _ in range(2)]
        for e in (a, b):
            seq, req = e.begin_read()
            e.receive(seq, call(req))
            e.edit().append({"id": new_id(), "title": "测试", "content": "旧草稿"})
        submit = a.request("save")
        a.ack(submit, call(submit))
        before = deepcopy(b.draft)
        stale = b.request("save")
        with self.assertRaisesRegex(Problem, "revision-conflict"):
            call(stale)
        seq, req = b.begin_read()
        b.receive(seq, call(req))
        self.assertTrue(b.conflict)
        self.assertEqual(b.draft, before)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.module = read_json(ROOT / "examples/catalog.json")["modules"][0]
        self.page = read_json(ROOT / "examples/report.page.json")
        self.cases = {c["id"]: c for c in read_json(ROOT / "cases/interactions.json")}

    def view(self, response=None, **options):
        e = Editor(self.module, self.page, DAY, **options)
        seq, _ = e.begin_read()
        e.receive(seq, response or CALLS["report.load"]["response"])
        return e

    def test_restore_and_late_generation(self):
        e = self.view()
        draft = e.edit()
        self.assertFalse(e.dirty)
        with self.assertRaises(ValueError):
            e.request("save")
        draft[0]["content"] = "修订后的文字"
        snap = json.loads(json.dumps(e.snapshot()))
        e.invalidate()
        restored = self.view()
        restored.restore(snap)
        self.assertTrue(restored.dirty)
        self.assertFalse(restored.conflict)
        self.assertIsNone(restored.pending)
        self.assertEqual(
            restored.snapshot()["draft"]["list"][0]["content"],
            self.cases["offline-restore"]["expect"]["draft_text"],
        )
        late = self.cases["generation-during-draft"]["steps"][-1]["body"]
        seq, _ = restored.begin_read()
        restored.receive(seq, late)
        self.assertTrue(restored.conflict)
        self.assertEqual(restored.snapshot()["draft"], snap["draft"])
        other = self.view(late)
        other.restore(snap)
        self.assertTrue(other.conflict)
        with self.assertRaises(ValueError):
            other.request("save")

    def test_restore_scope_and_access(self):
        e = self.view()
        e.edit()
        snap = e.snapshot()
        seq, _ = e.begin_read()
        e.invalidate()
        self.assertFalse(e.receive(seq, CALLS["report.load"]["response"]))
        self.assertIsNone(e.loaded)
        with self.assertRaises(ValueError):
            e.request("load")
        for i in range(len(snap["scope"])):
            stale = deepcopy(snap)
            stale["scope"][i] = "changed"
            with self.subTest(index=i), self.assertRaises(ValueError):
                self.view().restore(stale)
        with self.assertRaisesRegex(ValueError, "unsupported capability"):
            self.view(capabilities=self.cases["missing-feature"]["initial"]["capabilities"])
        self.module["enabled"] = False
        with self.assertRaises(ValueError):
            self.view()

    def test_stale_read_and_generation_block(self):
        v = self.view()
        first, _ = v.begin_read()
        v.select_day("2026-12-22")
        last, _ = v.begin_read()
        v.receive(last, self.cases["late-load"]["steps"][2]["body"])
        self.assertFalse(v.receive(first, CALLS["report.load"]["response"]))
        self.assertEqual(v.day, "2026-12-22")
        self.assertEqual(v.loaded, {"report": None, "generation": {"status": "idle"}})
        reading = self.view(self.cases["generation-open"]["steps"][-1]["body"])
        with self.assertRaises(ValueError):
            reading.request("generate", confirmed=True)
        reading.request("delete", confirmed=True)
        reading.edit()

    def test_timeout_keeps_original_before_confirmed_rejection(self):
        v = self.view()
        v.edit().reverse()
        sent = v.request("save")
        v.rejected(sent, "timeout")
        clone = self.view()
        clone.restore(json.loads(json.dumps(v.snapshot())))
        self.assertEqual(clone.pending, sent)
        with self.assertRaises(ValueError):
            clone.request("save")
        clone.rejected(sent, "revision-conflict")
        self.assertTrue(clone.conflict)
        self.assertTrue(clone.dirty)
        self.assertIsNone(clone.pending)

    def test_save_response_cannot_discard_newer_input(self):
        v = self.view()
        rows = v.edit()
        rows.reverse()
        req = v.request("save")
        rows[0]["title"] = "新的本地编辑"
        with self.assertRaises(ValueError):
            v.ack(req, CALLS["report.save"]["response"])
        self.assertEqual(v.snapshot()["draft"]["list"][0]["title"], "新的本地编辑")

    def test_view_guards_and_no_compatibility_downgrade(self):
        from ui.bindings import select_variant

        caps = set(self.page["requires"])
        self.assertEqual(select_variant(self.module, "phone", caps), "default")
        self.module["ui"]["phone"] = {"schema_version": 1, "requires": ["unknown"]}
        with self.assertRaisesRegex(ValueError, "unsupported capability"):
            select_variant(self.module, "phone", caps)
        self.page["actions"][0]["when"] = [
            {"path": "view.date", "op": "eq", "value": DAY},
            {"flag": "editing", "is": False},
        ]
        v = self.view()
        self.assertTrue(v.allowed("edit"))
        self.assertFalse(v.allowed("save"))
        entries = v.edit()
        self.assertFalse(v.allowed("save"))
        entries.reverse()
        self.assertTrue(v.allowed("save"))
        self.assertFalse(v.allowed("delete"))
        v.request("save")
        self.assertFalse(v.allowed("save"))
        self.page["actions"][0]["when"] = [{"path": "data.load.report", "op": "empty"}]
        self.assertFalse(self.view().allowed("edit"))
        self.assertTrue(
            self.view({"report": None, "generation": {"status": "idle"}}).allowed("edit")
        )
        self.page["actions"][0]["when"] = [{"path": "data.index.dates", "op": "empty"}]
        self.assertFalse(self.view().allowed("edit"))

    def test_dirty_discard_and_upgrade_require_explicit_handling(self):
        v = self.view()
        v.edit().reverse()
        with self.assertRaises(ValueError):
            v.discard()
        v.discard(confirmed=True)
        self.assertIsNone(v.draft)
        v.edit().reverse()
        write = v.request("save")
        locked = v.rejected(write, "app-revision-mismatch")
        self.assertIsNone(v.loaded)
        self.assertIsNone(v.draft)
        self.assertIsNotNone(locked)
        self.module["app_revision"] = "replacement"
        with self.assertRaises(ValueError):
            self.view().restore(locked)
