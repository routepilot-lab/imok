import hashlib
import contextlib
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "root/usr/lib/routepilot"))
import config_backup as b
import endpoint_control as e
import worker_backend


class ConfigBackup(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.p = Path(self.temp.name)
        for module, names in [
            (b, {"INPUT": "input", "UCI": "routepilot", "RUN": "run"}),
            (
                e,
                {
                    "CONFIG": "endpoint.json",
                    "TRANSACTION": "txn",
                    "APPLIED": "applied",
                    "RUN": "run",
                    "RECOVERY": "recovery",
                    "PROCESS_BLOCK": "run/process-block",
                },
            ),
        ]:
            for name, file in names.items():
                pt = patch.object(module, name, self.p / file)
                pt.start()
                self.addCleanup(pt.stop)
        b.RUN.mkdir()
        b.UCI.write_text("old config\n")
        self.doc = {
            "format": "routepilot-masque-v3",
            "sections": [
                {
                    ".name": "main",
                    ".type": "main",
                    "enabled": "1",
                    "preparing": "1",
                    "backend": "worker",
                    "organization": "a'b",
                },
                {".name": "phone", ".type": "policy", "enabled": "1", "mode": "direct"},
            ],
            "endpoint": {"mode": "manual", "address": "162.159.197.2:8443", "hours": 12},
        }
        pt = patch.object(worker_backend, "guard", contextlib.nullcontext)
        pt.start()
        self.addCleanup(pt.stop)
        pt = patch.object(b, "boot_config", return_value={"main": {}, "policies": []})
        self.boot_config = pt.start()
        self.addCleanup(pt.stop)

    def import_input(self):
        payload = json.loads(b.INPUT.read_text())
        b.INPUT.write_text(json.dumps({"request_id": "a" * 32, "payload": payload}))
        return b.import_settings("a" * 32 + ":" + hashlib.sha256(b.INPUT.read_bytes()).hexdigest())

    def test_portable_fields_match_preview_and_shipped_defaults(self):
        package = Path(__file__).resolve().parents[1]
        assets = package / "htdocs/luci-static/resources/routepilot"
        source = next(assets.glob("page_backup_*.js")).read_text()
        for kind, fields in (("main", b.MAIN_FIELDS), ("policy", b.POLICY_FIELDS)):
            match = re.search(r"const " + kind + r"Fields = new Set\(\s*'([^']+)'", source)
            self.assertEqual(set(match[1].split()), fields)
        defaults = (package / "root/etc/config/routepilot").read_text()
        self.assertLessEqual(set(re.findall(r"option (\w+)", defaults)), b.MAIN_FIELDS)

    def test_only_portable_fields_cross_a_backup_boundary(self):
        main, policy = self.doc["sections"]
        dynamic = "expected_" + "a" * 32
        known = {dynamic: "192.0.2.10", "vnet_usa": "old", "custom_proxy_domains": ["example.org"]}
        main.update(known)
        main.update(api_token="EXCLUDED", vnet_secret="EXCLUDED", mode="EXCLUDED",
                    expected_password="EXCLUDED")
        policy.update(private_key="EXCLUDED", dns_domestic="EXCLUDED", name="phone")
        policy[".extra"] = "EXCLUDED"
        raw = json.dumps({"values": {row[".name"]: row for row in (main, policy)}})
        with patch.object(b, "command", return_value=SimpleNamespace(stdout=raw)):
            backup = b.export()
        self.assertNotIn("EXCLUDED", json.dumps(backup))
        legacy = dict(format="routepilot-masque-v2", sections=[main, policy])
        for doc in (legacy, self.doc, backup):
            rows, _ = b.validate(doc)
            self.assertNotIn("EXCLUDED", b.render(rows))
            self.assertEqual({key: rows[0][key] for key in known}, known)
            self.assertEqual(rows[1]["name"], "phone")

    def test_smart_backup_round_trip_and_staged_reexport(self):
        values = {"main": self.doc["sections"][0]}
        e.CONFIG.write_text(json.dumps(dict(mode="auto", recovery=True, revision="source")))
        with patch.object(
            b, "command", return_value=SimpleNamespace(stdout=json.dumps({"values": values}))
        ):
            backup = b.export()
            self.assertTrue(backup["endpoint"]["recovery"])
            _, staged = b.validate(backup)
            e.CONFIG.write_text(json.dumps(staged))
            self.assertTrue(e.settings()["staged_recovery"])
            self.assertFalse(e.settings()["recovery"])
            self.assertEqual(e.settings()["revision"], "")
            self.assertEqual(b.export()["endpoint"], backup["endpoint"])
        for key in ("recovery", "staged_recovery"):
            self.doc["endpoint"][key] = True
            with self.assertRaises(ValueError):
                b.validate(self.doc)
            del self.doc["endpoint"][key]

    def test_v3_stages_preferences_and_disables_all_policies(self):
        rows, cfg = b.validate(self.doc)
        self.assertTrue(cfg["staged"])
        self.assertEqual(cfg["revision"], "")
        self.assertEqual(rows[0]["backend"], "masque")
        self.assertTrue(all(x["enabled"] == "0" for x in rows))
        self.assertEqual(cfg["hours"], 12)

    def test_request_ids_never_migrate_or_replay_an_update(self):
        from rules_schedule import Schedule

        main = self.doc["sections"][0]
        main.update(apply_nonce="old", update_nonce="manual", update_hours="48")
        reply = SimpleNamespace(stdout=json.dumps({"values": {"main": main}}))
        with (
            patch.object(b, "command", return_value=reply),
            patch.object(e, "settings", return_value=self.doc["endpoint"]),
        ):
            exported = b.export()["sections"][0]
        self.assertNotIn("apply_nonce", exported)
        self.assertNotIn("update_nonce", exported)
        schedule = Schedule(self.p / "rules", b.RUN)
        schedule.start({}, "local", 1000)
        schedule.finish({}, True, now=1010)
        for doc in (self.doc, dict(format="routepilot-masque-v2", sections=self.doc["sections"])):
            rows, _ = b.validate(doc)
            self.assertNotIn("_nonce", b.render(rows))
            self.assertEqual(rows[0]["update_hours"], "48")
            self.assertFalse(schedule.due(dict(rows[0], enabled="1"), 1100))

    def test_v2_does_not_inherit_target_pending_entry(self):
        d = dict(self.doc)
        d["format"] = "routepilot-masque-v2"
        d.pop("endpoint")
        _, cfg = b.validate(d)
        self.assertEqual(cfg["mode"], "preserve")
        self.assertTrue(cfg["staged"])

    def test_warp_dns_preferences_survive_validation_and_old_backups_use_auto(self):
        from warp_bootstrap_dns import preferences

        rows, _ = b.validate(self.doc)
        self.assertEqual(preferences(rows[0]), ("auto", "", []))

        document = json.loads(json.dumps(self.doc))
        document["sections"][0].update(
            warp_dns_mode="custom",
            warp_dns_pinned="1.1.1.1",
            warp_dns_custom=["8.8.8.8", "9.9.9.9"],
        )
        rows, _ = b.validate(document)
        self.assertEqual(preferences(rows[0]), ("custom", "1.1.1.1", ["8.8.8.8", "9.9.9.9"]))
        self.assertIn("list warp_dns_custom '8.8.8.8'", b.render(rows))

    def test_no_identity_or_transaction_fields_accepted(self):
        for key in ["private_key", "revision", "staged", "api_token"]:
            d = json.loads(json.dumps(self.doc))
            d["endpoint"][key] = "secret"
            with self.assertRaises(ValueError):
                b.validate(d)

    def test_injection_and_invalid_sections_rejected(self):
        for mutate in [
            lambda d: d["sections"][0].update(organization="a\nconfig main evil"),
            lambda d: d["sections"].append(d["sections"][0]),
            lambda d: d["sections"][0].update({".name": "bad"}),
            lambda d: d["endpoint"].update(address="127.0.0.1:443"),
        ]:
            d = json.loads(json.dumps(self.doc))
            mutate(d)
            with self.assertRaises(ValueError):
                b.validate(d)

    def test_uci_quotation_is_literal(self):
        rows, _ = b.validate(self.doc)
        text = b.render(rows)
        self.assertIn("option organization 'a'\\''b'", text)
        self.assertNotIn("enabled '1'", text)

    def fake_uci(self, args, **kw):
        if "import" in args:
            self.staged = kw["data"]
        if "commit" in args:
            (Path(args[2]) / "routepilot").write_text(self.staged)
        return SimpleNamespace(returncode=0, stdout="")

    def test_smart_import_requires_explicit_confirmation_even_after_schedule_save(self):
        self.doc["endpoint"] = dict(mode="auto", hours=24, recovery=True)
        b.INPUT.write_text(json.dumps(self.doc))
        with patch.object(b, "command", side_effect=self.fake_uci):
            result = self.import_input()
        self.assertFalse(result["enabled"])
        self.assertTrue(result["endpoint_staged"])

        def request(path, value):
            path.write_text(json.dumps({"request_id": "b" * 32, "payload": value}))
            return "b" * 32 + ":" + hashlib.sha256(path.read_bytes()).hexdigest()

        def assert_legacy_readable():
            raw = json.loads(e.CONFIG.read_text())
            self.assertEqual(set(raw), {"mode", "address", "hours", "recovery", "staged", "revision"})
            self.assertFalse(raw["staged"] and raw["recovery"])

        assert_legacy_readable()
        self.assertTrue(e.intent_path().exists())
        e.save_schedule(request(e.RUN / "endpoint-schedule-input", dict(hours=12, base_hours=24)))
        assert_legacy_readable()
        self.assertEqual(e.settings()["hours"], 12)
        self.assertTrue(e.settings()["staged_recovery"])
        self.assertFalse(e.settings()["recovery"])
        with patch.object(e, "INPUT", self.p / "confirmation"):
            e.save(request(e.INPUT, dict(mode="auto", recovery=True, base=e.preference_tag(e.settings()))))
        assert_legacy_readable()
        self.assertFalse(e.intent_path().exists())
        self.assertTrue(e.settings()["recovery"])
        self.assertFalse(e.settings()["staged"])
        self.assertFalse(e.settings()["staged_recovery"])

    def test_v6_inline_draft_migrates_without_activating_or_reusing_stale_intent(self):
        draft = dict(mode="auto", staged=True, staged_recovery=True, recovery=False, hours=24)
        e.CONFIG.write_text(json.dumps(draft))
        self.assertTrue(e.settings()["staged_recovery"])
        e.store_preferences(e.settings())
        self.assertNotIn("staged_recovery", json.loads(e.CONFIG.read_text()))
        self.assertTrue(e.settings()["staged_recovery"])
        self.assertFalse(e.settings()["recovery"])
        e.CONFIG.write_text(json.dumps(dict(mode="auto", staged=True, hours=12)))
        self.assertFalse(e.settings()["staged_recovery"])
        e.CONFIG.write_text(json.dumps(dict(draft, staged_recovery=False)))
        self.assertFalse(e.settings()["staged_recovery"])

    def test_draft_write_failure_preserves_previous_intent(self):
        e.store_preferences(dict(mode="auto", staged=True, staged_recovery=True, hours=12))
        before = e.settings()
        real = e.durable

        def fail_config(path, data):
            if path == e.CONFIG:
                raise OSError("disk")
            return real(path, data)

        with patch.object(e, "durable", side_effect=fail_config), self.assertRaises(OSError):
            e.store_preferences(dict(mode="auto", hours=24))
        self.assertEqual(e.settings(), before)

    def test_import_commits_only_after_parser_accepts(self):
        b.INPUT.write_text(json.dumps(self.doc))
        with patch.object(b, "command", side_effect=self.fake_uci):
            r = self.import_input()
        self.assertTrue(r["endpoint_staged"])
        self.assertTrue(e.settings()["staged"])
        self.assertEqual(b.UCI.read_text(), b.render(b.validate(self.doc)[0]))
        self.assertTrue(b.INPUT.exists())

    def test_parser_failure_leaves_both_settings_untouched(self):
        e.CONFIG.write_text("{}")
        b.INPUT.write_text(json.dumps(self.doc))
        with (
            patch.object(b, "command", side_effect=RuntimeError("parse failed")),
            self.assertRaises(RuntimeError),
        ):
            self.import_input()
        self.assertEqual(b.UCI.read_text(), "old config\n")
        self.assertEqual(e.CONFIG.read_text(), "{}")

    def test_second_write_failure_restores_both_settings(self):
        e.store_preferences(dict(mode="auto", staged=True, staged_recovery=True, hours=12))
        previous = e.CONFIG.read_bytes()
        b.INPUT.write_text(json.dumps(self.doc))
        real = b.atomic
        failed = [False]

        def atomic(path, text, *args):
            if path == b.UCI and text.startswith("config main") and not failed[0]:
                failed[0] = True
                raise OSError("disk")
            return real(path, text, *args)

        with (
            patch.object(b, "command", side_effect=self.fake_uci),
            patch.object(b, "atomic", side_effect=atomic),
            self.assertRaises(OSError),
        ):
            self.import_input()
        self.assertEqual(b.UCI.read_text(), "old config\n")
        self.assertEqual(e.CONFIG.read_bytes(), previous)
        self.assertTrue(e.settings()["staged_recovery"])
        self.assertFalse(e.settings()["recovery"])

    def test_unfinished_transaction_prevents_import(self):
        e.TRANSACTION.write_text("{}")
        b.INPUT.write_text(json.dumps(self.doc))
        with patch.object(b, "command") as cmd, self.assertRaises(ValueError):
            self.import_input()
        cmd.assert_not_called()
        self.assertEqual(b.UCI.read_text(), "old config\n")

    def test_ipv6_only_lan_protection_prevents_import(self):
        self.boot_config.return_value = {
            "main": {
                "enabled": "1",
                "scope": "lan",
                "ipv6_mode": "proxy",
                "lan_interfaces": ["br-lan"],
            },
            "policies": [],
        }
        b.INPUT.write_text(json.dumps(self.doc))
        with patch.object(b, "command") as cmd, self.assertRaisesRegex(ValueError, "保护"):
            self.import_input()
        cmd.assert_not_called()
        self.assertEqual(b.UCI.read_text(), "old config\n")

    def test_individual_protection_prevents_import_over_active_policy(self):
        self.boot_config.return_value = {
            "main": {"enabled": "1", "scope": "devices"},
            "policies": [
                {"enabled": "1", "mode": "global", "mac": "02:00:00:00:00:01", "egress_guard": "1"}
            ],
        }
        b.INPUT.write_text(json.dumps(self.doc))
        with patch.object(b, "command") as cmd, self.assertRaisesRegex(ValueError, "断网保护"):
            self.import_input()
        cmd.assert_not_called()
        self.assertEqual(b.UCI.read_text(), "old config\n")

    def test_old_global_and_inherited_protection_do_not_prevent_import(self):
        self.boot_config.return_value = {
            "main": {"enabled": "1", "scope": "devices", "egress_guard": "1"},
            "policies": [
                {
                    "enabled": "1",
                    "mode": "global",
                    "mac": "02:00:00:00:00:01",
                    "egress_guard": "inherit",
                }
            ],
        }
        b.INPUT.write_text(json.dumps(self.doc))
        with patch.object(b, "command", side_effect=self.fake_uci):
            self.assertTrue(self.import_input()["imported"])

    def test_v2_and_v3_keep_only_explicit_device_protection_preference(self):
        sections = [
            {
                ".name": "main",
                ".type": "main",
                "enabled": "1",
                "scope": "devices",
                "egress_guard": "1",
            },
            {
                ".name": "old",
                ".type": "policy",
                "enabled": "1",
                "mode": "global",
                "egress_guard": "inherit",
            },
            {
                ".name": "phone",
                ".type": "policy",
                "enabled": "1",
                "mode": "global",
                "egress_guard": "1",
            },
        ]
        for version in ("v2", "v3"):
            with self.subTest(version=version):
                rows, _ = b.validate(
                    {"format": "routepilot-masque-" + version, "sections": sections}
                )
                self.assertNotIn("egress_guard", rows[0])
                self.assertEqual(rows[1]["egress_guard"], "0")
                self.assertEqual(rows[2]["egress_guard"], "1")
                self.assertTrue(all(row["enabled"] == "0" for row in rows))
        values = {row[".name"]: row for row in sections}
        with patch.object(
            b, "command", return_value=SimpleNamespace(stdout=json.dumps({"values": values}))
        ):
            exported = b.export()["sections"]
        self.assertNotIn("egress_guard", exported[0])
        self.assertEqual(exported[1]["egress_guard"], "0")
        self.assertEqual(exported[2]["egress_guard"], "1")

    def test_export_only_preferences_excludes_journal(self):
        e.CONFIG.write_text(
            json.dumps(
                {
                    "mode": "manual",
                    "address": "162.159.197.2:443",
                    "hours": 6,
                    "revision": "request",
                }
            )
        )
        values = {"main": self.doc["sections"][0]}
        with patch.object(
            b, "command", return_value=SimpleNamespace(stdout=json.dumps({"values": values}))
        ):
            d = b.export()
        self.assertEqual(set(d["endpoint"]), {"mode", "address", "hours", "recovery"})
        self.assertNotIn("revision", d["endpoint"])
        self.assertEqual(d["format"], "routepilot-masque-v3")

    # Regression: ISSUE-003 — configured custom lists must survive export/import.
    # Found by /qa on 2026-11-10; report: .local/imok-qa-20261110/report.md
    def test_supported_custom_list_sizes_roundtrip_export_validation(self):
        for key in (
            "custom_direct_domains",
            "custom_proxy_domains",
            "custom_direct_ips",
            "custom_proxy_ips",
        ):
            for count in (257, 2000):
                with self.subTest(key=key, count=count):
                    entries = (
                        ["site" + str(i) + ".example.com" for i in range(count)]
                        if key.endswith("domains")
                        else ["8.1." + str(i // 256) + "." + str(i % 256) for i in range(count)]
                    )
                    values = {"main": {".type": "main", "enabled": "1", key: entries}}
                    with patch.object(
                        b,
                        "command",
                        return_value=SimpleNamespace(stdout=json.dumps({"values": values})),
                    ):
                        document = b.export()
                    restored, _ = b.validate(document)
                    self.assertEqual(restored[0][key], entries)
                    self.assertEqual(restored[0]["enabled"], "0")
        for key, count in [("custom_direct_domains", 2001), ("unknown_list", 257)]:
            document = json.loads(json.dumps(self.doc))
            document["sections"][0][key] = ["x"] * count
            with self.assertRaises(ValueError):
                b.validate(document)

    # Regression: export must not produce a file the existing import UI rejects.
    def test_export_checks_existing_file_size_boundary_without_truncating(self):
        entries = [
            ("a" * 50) + "." + ("b" * 50) + "." + ("c" * 50) + str(i) + ".example.com"
            for i in range(2000)
        ]
        values = {"main": {".type": "main", "enabled": "1", "custom_direct_domains": entries}}
        with patch.object(
            b, "command", return_value=SimpleNamespace(stdout=json.dumps({"values": values}))
        ):
            with self.assertRaisesRegex(ValueError, "256 KiB"):
                b.export()
        self.assertEqual(len(values["main"]["custom_direct_domains"]), 2000)

    def test_firmware_restore_is_staged_without_replaying_journal(self):
        e.CONFIG.write_text(
            json.dumps({"mode": "manual", "address": "162.159.197.2:443", "revision": "old"})
        )
        e.stage_restored_preferences()
        self.assertTrue(e.settings()["staged"])
        self.assertEqual(e.settings()["revision"], "")

    def test_normal_restart_keeps_applied_preference(self):
        e.CONFIG.write_text(
            json.dumps({"mode": "manual", "address": "162.159.197.2:443", "revision": "old"})
        )
        e.APPLIED.write_text('{"revision":"old","state":"applied"}')
        before = e.CONFIG.read_bytes()
        e.stage_restored_preferences()
        self.assertEqual(e.CONFIG.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
