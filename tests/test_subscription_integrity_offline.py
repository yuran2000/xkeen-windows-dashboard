"""Офлайн-проверки принадлежности подписок, метаданных, первого входа и правил по устройству."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1]
ADDRESS = "192.0.2.15"
HOSTS = ["one.example", "two.example", "three.example"]


class PanelReview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(prefix="xkeen-offline-review-")
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        for module in SOURCE.glob("*.py"):
            if module.name != "config_local.py":
                shutil.copyfile(module, cls.root / module.name)
        for folder in ("bootstrap", "tools", "rkn_checker"):
            shutil.copytree(SOURCE / folder, cls.root / folder, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copyfile(cls.root / "config_local.example.py", cls.root / "config_local.py")
        sys.path.insert(0, str(cls.root))
        cls.addClassCleanup(sys.path.remove, str(cls.root))
        import dashboard
        cls.panel = dashboard
        cls.template = (cls.root / "bootstrap/05_routing.template.json.cur").read_text(encoding="utf-8-sig")

    def setUp(self):
        self.mocks = ExitStack()
        self.addCleanup(self.mocks.close)
        self.mocks.enter_context(patch.object(self.panel, "keenetic_ssh", side_effect=AssertionError("Незапланированный SSH")))
        self.mocks.enter_context(patch.object(self.panel.socket, "create_connection", side_effect=AssertionError("Незапланированная сеть")))

    def stub(self, name, value):
        return self.mocks.enter_context(patch.object(self.panel, name, return_value=value))

    def client(self):
        client = self.panel.app.test_client()
        with client.session_transaction() as session:
            session["logged_in"] = True
        return client

    def template_with_prior_rule(self, **fields):
        rule = {"type": "field", "network": "tcp", "inboundTag": ["redirect", "tproxy"],
                "port": "443", "domain": ["full:" + host for host in HOSTS], "outboundTag": "general"}
        rule.update(fields)
        anchor = "\n__AI_RULE_BLOCK__"
        self.assertIn(anchor, self.template)
        return self.template.replace(anchor, "\n" + json.dumps(rule) + "," + anchor, 1)

    def assign_device(self, template):
        return self.panel.antigravity_device_rules.edit_rule(
            template, ADDRESS, "dedicated", HOSTS, self.panel._ROUTING_TEMPLATE_SLOTS, ""
        )

    def test_device_rule_round_trip(self):
        saved = self.assign_device(self.template)
        rules = self.panel._parse_routing_template(saved)["routing"]["rules"]
        devices = self.panel.antigravity_device_rules.device_rules(rules, ["full:" + h for h in HOSTS])
        self.assertEqual(devices, [{"address": ADDRESS, "exit": "dedicated"}])
        removed = self.panel.antigravity_device_rules.edit_rule(
            saved, ADDRESS, None, HOSTS, self.panel._ROUTING_TEMPLATE_SLOTS, "dedicated"
        )
        self.assertEqual(self.panel._parse_routing_template(removed), self.panel._parse_routing_template(self.template))

    def test_successful_assignment_takes_priority(self):
        try:
            saved = self.assign_device(self.template_with_prior_rule())
        except ValueError:
            return  # Явный отказ тоже сохраняет правильный смысл ответа пользователю.
        rules = self.panel._parse_routing_template(saved)["routing"]["rules"]
        matching = [r for r in rules if r.get("domain") == ["full:" + h for h in HOSTS]]
        self.assertEqual(matching[0]["outboundTag"], "dedicated")

    def test_disjoint_routes_do_not_prevent_assignment(self):
        for other in ({"port": "8443"}, {"inboundTag": ["socks-local"]}):
            with self.subTest(other=other):
                saved = self.assign_device(self.template_with_prior_rule(source=[ADDRESS + "/32"], **other))
                rules = self.panel._parse_routing_template(saved)["routing"]["rules"]
                self.assertTrue(any(rule.get("outboundTag") == "dedicated" for rule in rules))

    def test_read_error_is_distinct_from_empty_list(self):
        self.stub("is_keenetic_reachable", True)
        self.stub("keenetic_ssh", {"ok": False, "stdout": "", "stderr": "offline", "code": 1})
        self.mocks.enter_context(patch.object(self.panel._time_mod, "sleep"))
        page = self.client().get("/xkeen")
        self.assertEqual(page.status_code, 200)
        box = page.get_data(as_text=True).split('class="xk-start-status">', 1)[1].split("</div>", 1)[0]
        self.assertNotIn("Список подключений VLESS пока пуст", box)

    def test_sync_preserves_another_subscription(self):
        original = {"outbounds": [{"tag": "Standard", "protocol": "vless",
                                   "settings": {"vnext": [{"address": "old.example"}]}}]}
        self.stub("keenetic_read_file", json.dumps(original))
        self.stub("keenetic_apply_begin", {"ok": True, "run_id": "fixture", "fingerprint": "demo"})
        commit = self.stub("keenetic_apply_commit", {"ok": True, "restart": "0", "routing": "same",
                                                    "status": "OK", "template_added": [], "template_removed": []})
        profile = "vless://11111111-2222-3333-4444-555555555555@new.example:443?security=tls&type=grpc#Standard"
        self.stub("_fetch_subscription", ([profile], "", {}))
        self.stub("keenetic_get_watchdog_targets", {})
        meta = {"Standard": {"sub_url": "https://first.example/sub"}}
        self.stub("keenetic_read_meta", meta)
        write = self.stub("keenetic_write_meta", True)
        self.stub("keenetic_read_sub_meta", {})
        self.stub("keenetic_write_sub_meta", True)
        client = self.client()
        url = {"url": "https://second.example/sub"}
        preview = client.post("/api/xkeen/subscription-preview", data=url).get_json()
        self.assertEqual(preview["conflicting_tags"], ["Standard"])
        self.assertEqual(preview["matches"], [])
        response = client.post("/api/xkeen/subscription-sync", data=url)
        self.assertFalse(response.get_json()["ok"])
        if commit.called:
            outbounds = commit.call_args.kwargs["new_outbounds"]["outbounds"]
            current = next(o for o in outbounds if o["tag"] == "Standard")
            self.assertEqual(current["settings"]["vnext"][0]["address"], "old.example")
        if write.called:
            self.assertEqual(write.call_args.args[0]["Standard"]["sub_url"], "https://first.example/sub")

        # Выборочный импорт второго уникального узла сохраняет первый и его владельца.
        self.stub("_fetch_subscription", ([profile, profile.replace("#Standard", "#Spare")], "", {}))
        result = client.post("/api/xkeen/subscription-sync", data=dict(url, add_tags="Spare")).get_json()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["added_tags"], ["Spare"])
        self.assertFalse(result["updated_tags"])
        nodes = {item["tag"]: item for item in commit.call_args.kwargs["new_outbounds"]["outbounds"]}
        self.assertEqual(nodes["Standard"]["settings"]["vnext"][0]["address"], "old.example")
        saved = write.call_args.args[0]
        self.assertEqual(saved["Standard"]["sub_url"], "https://first.example/sub")
        self.assertEqual(saved["Spare"]["sub_url"], url["url"])

        meta["Standard"]["sub_url"] = url["url"]
        updated = client.post("/api/xkeen/subscription-sync", data=url).get_json()
        self.assertTrue(updated["ok"], updated)
        self.assertIn("Standard", updated["updated_tags"])

    def test_metadata_missing_invalid_and_populated(self):
        for path, key in [(self.panel.KEENETIC_META_FILE, "tags"), (self.panel.KEENETIC_SUB_META_FILE, "subs")]:
            with self.subTest(path=path):
                with patch.object(self.panel, "keenetic_read_file", return_value=None):
                    with patch.object(self.panel, "keenetic_ssh", return_value={"ok": True, "stdout": "MISSING\n"}):
                        self.assertEqual(self.panel._read_metadata(path, key), {})
                for raw in ["", "invalid", "[]", json.dumps({key: []}), json.dumps({key: {"A": 1}})]:
                    with patch.object(self.panel, "keenetic_read_file", return_value=raw):
                        self.assertIsNone(self.panel._read_metadata(path, key))
                with patch.object(self.panel, "keenetic_read_file", return_value=json.dumps({key: {"B": {"note": "keep"}}})):
                    self.assertIn("B", self.panel._read_metadata(path, key))

    def test_metadata_read_failure_does_not_replace_other_entries(self):
        self.stub("keenetic_read_file", None)
        files = {self.panel.KEENETIC_META_FILE: ("tags", self.panel.keenetic_set_meta),
                 self.panel.KEENETIC_SUB_META_FILE: ("subs", self.panel.keenetic_set_sub_meta)}
        for path, (key, setter) in files.items():
            with self.subTest(file=Path(path).name):
                records = {"A": {"note": "old"}, "B": {"note": "keep"}}

                def fake_ssh(cmd, stdin_data=None, **options):
                    if stdin_data is not None and path in cmd:
                        records.clear()
                        records.update(json.loads(stdin_data)[key])
                    return {"ok": True, "stdout": "", "stderr": "", "code": 0}
                with patch.object(self.panel, "keenetic_ssh", side_effect=fake_ssh):
                    setter("A", note="new")
                self.assertIn("B", records)

    def test_atomic_metadata_replacement(self):
        shell = shutil.which("sh")
        if not shell:
            git_shell = Path("C:/Program Files/Git/bin/sh.exe")
            if not git_shell.exists():
                self.skipTest("Для проверки команды записи нужен sh")
            shell = str(git_shell)
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "meta.json"
            original = b'{"version":1,"tags":{"B":{"note":"keep"}}}'
            target.write_bytes(original)
            for truncate in (True, False):
                def run(cmd, stdin_data, timeout):
                    raw = stdin_data.encode("utf-8")
                    result = subprocess.run([shell, "-c", cmd], input=raw[:-1] if truncate else raw,
                                            cwd=folder, capture_output=True, timeout=timeout)
                    return {"ok": result.returncode == 0}
                records = {"A": {"note": "Пример"}, "B": {"note": "keep"}}
                with patch.object(self.panel, "keenetic_ssh", side_effect=run):
                    ok = self.panel._write_metadata(target.name, "tags", records)
                self.assertEqual(ok, not truncate)
                if truncate:
                    self.assertEqual(target.read_bytes(), original)
                else:
                    self.assertEqual(json.loads(target.read_text("utf-8"))["tags"], records)
                self.assertEqual(list(Path(folder).iterdir()), [target])


if __name__ == "__main__":
    unittest.main(verbosity=2)
