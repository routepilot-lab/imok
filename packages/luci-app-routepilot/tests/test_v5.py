"""Offline 5.0 acceptance. Uses fake client state, isolated files and simulated time."""

import sys
import json
import hashlib
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_endpoint_auto as et
import test_config_backup as bt
import test_masque as mt
import line_coordinator as lc
import endpoint_quality as q
import endpoint_control as e
import route_explain as rx
import config_backup as b
import service
import runtime
import rules_overrides as ro
import control


class Decisions(unittest.TestCase):
    def setUp(self):
        self.a = a = et.Automatic()
        a.setUp()
        self.addCleanup(a.doCleanups)
        a.s.runtime_id = "A"
        self.c = a.manager.coordinator = lc.Coordinator(e.RUN)
        e.durable(e.CONFIG.with_name("coordinator.json"), {"mode": "active"})
        self.c.active = True
        self.c.deadline = a.now + 60

    def test_priority(self):
        for options, expected in [
            (dict(enabled=False, restoring=True), "stop"),
            (dict(paused=True, overdue=True), "hold"),
            (dict(offline=True, outage=True, ready=True, elapsed=31), "wan"),
            (dict(pressure=True, compare=True), "memory"),
            (dict(compare=True, daily=True), "compare"),
            (dict(busy=True, daily=True), "wait"),
            (dict(low=True, due=True), "healthy"),
            (dict(outage=True, due=True, control_failed=True), "control"),
            (dict(overdue=True, outage=True), "rebuild"),
        ]:
            self.assertEqual(lc.decide(**dict({"enabled": True}, **options)), expected)

    def test_30_incidents_no_duplicate_trial(self):
        c, a = self.c, self.a
        with (
            patch.object(lc, "mode", return_value="active"),
            patch.object(lc, "missing_uplink", return_value=False),
        ):
            a.s.compiled = None
            for _ in range(30):
                a.now += 90
                a.s.recovery_started = a.now
                stall = NS(since=a.now, limit=60)
                c.observe(True, a.s, stall)
                self.assertTrue(c.can_commit())
                trials = 0
                for t in range(60):
                    action = c.select(a.now + t, a.now, t == 0, t > 0, False, "trial")
                    if action == "trial":
                        self.assertEqual(t, 30)
                        c.attempted = True
                        trials += 1
                        c.observe(True, a.s, stall)
                self.assertEqual(trials, 1)
        self.assertEqual(len(c.history), 24)
        self.assertEqual(c.history, e.read(e.RUN / "coordinator.json")["history"])

    def test_default_shadow_and_stop(self):
        c = self.c
        e.CONFIG.with_name("coordinator.json").unlink()
        self.assertEqual(lc.mode(), "shadow")
        c.active = False
        self.assertEqual(c.select(31, 0, False, True, True, "reconnect"), "reconnect")
        self.assertEqual(c.history[-1]["action"], "control")
        c.stopping = lambda: True
        self.assertFalse(c.can_commit())
        self.assertEqual(c.select(31, 0, False, True, False, "trial"), "stop")

    def test_no_uplink_requires_evidence(self):
        with patch.object(
            lc, "command", return_value=NS(returncode=1, stderr="Network is unreachable")
        ):
            self.assertTrue(lc.missing_uplink())
        with patch.object(lc, "command", side_effect=OSError()):
            self.assertFalse(lc.missing_uplink())

    def test_session_invalidates_before_idle_interval(self):
        a = self.a
        a.tick()
        a.complete([et.row(et.PRIMARY, 12), et.row(et.ALT, None, 3)])
        a.tick()
        self.assertEqual(e.info()["automatic"]["rows"][1]["failed"], 3)
        a.s.runtime_id = "B"
        a.now += 1
        a.tick()
        self.assertEqual(len(a.jobs), 2)
        self.assertEqual(e.info()["automatic"]["state"], "measuring")
        a.complete()
        a.tick()
        self.assertEqual(e.info()["automatic"]["runtime_id"], "B")

    def test_lock_contention_then_outage(self):
        a = self.a
        a.tick()
        a.jobs[-1][0].set_exception(BlockingIOError())
        a.tick()
        a.now += 1
        a.s.recovery_started = a.now
        a.s.compiled = None
        a.tick()
        self.assertEqual(len(a.jobs), 2)
        a.jobs[-1][0].set_exception(BlockingIOError())
        a.tick()
        a.now += 1
        a.tick()
        self.assertEqual(len(a.jobs), 3)
        a.complete()
        a.tick()
        self.assertFalse(a.t.calls)

    def test_budget_expired_before_trial(self):
        a = self.a
        a.outage()
        self.c.deadline = a.now + 20
        self.assertFalse(a.tick())
        self.assertFalse(a.t.calls)
        self.assertFalse(self.c.can_commit())

    def test_same_exit_verified(self):
        a = self.a
        a.outage()
        self.assertTrue(a.tick())
        self.assertEqual(e.override(), et.ALT)
        self.assertEqual(self.c.history[-1]["action"], "verified")
        self.assertFalse(self.c.can_commit())

    def test_different_exit_rolls_back(self):
        a = self.a
        a.outage()
        a.s.plane.probe.return_value = "1.1.1.1"
        self.assertTrue(a.tick())
        self.assertEqual(e.override(), "")
        self.assertEqual(self.c.history[-1]["action"], "restored")
        self.assertFalse(e.read(e.APPLIED)["exit_verified"])

    def test_mixed_endpoints(self):
        a = self.a
        udp = "162.159.197.2:500"
        a.cache("162.159.36.1:443", "162.159.193.1:443", et.PRIMARY, udp)
        with (
            patch.object(q, "CACHE", e.CACHE),
            patch.object(q, "command", return_value=NS(stdout="Features: HTTP2")),
            patch.object(q, "tcp_handshake", return_value=10) as tcp,
        ):
            allowed = q.candidates()
            result = q.in_namespace(allowed)
            self.assertEqual(allowed, [et.PRIMARY, udp])
            self.assertEqual(et.auto.pool()[0], allowed)
            self.assertEqual(result["untested"], [udp])
            self.assertEqual(tcp.call_count, 3)
            self.assertEqual(result["recommended"], et.PRIMARY)

    def test_malformed_cache_is_recoverable(self):
        e.CACHE.write_text('{"entries":[null]}')
        self.assertEqual(e.info()["eligible"], [])

    def test_quic_failure_never_becomes_untested(self):
        a = self.a
        udp = "162.159.197.2:500"
        a.cache(et.PRIMARY, udp)
        a.tick()
        a.jobs[-1][0].set_result(dict(transport="tls", rows=[], quic_rows=[et.row(udp, None, 3)]))
        a.tick()
        self.assertEqual(e.info()["automatic"]["fallback"], [])

    def test_revocation_before_switch_preserves_line(self):
        self.a.outage()
        e.CONFIG.with_name("coordinator.json").unlink()
        self.assertFalse(self.a.tick())
        self.assertEqual([call[0] for call in self.a.t.calls], ["settings", "vnet", "status"])
        self.assertEqual(e.override(), "")
        self.assertEqual(self.c.history[-1]["action"], "deferred")

    def test_probe_samples_are_preserved(self):
        samples = iter([4.3, None, 3.1])
        data = q.measure([et.PRIMARY], lambda *args: next(samples))
        self.assertEqual(data["rows"][0]["samples_ms"], [4.3, None, 3.1])
        self.assertEqual(data["rows"][0]["failed"], 1)

    def test_mode_revision_must_match(self):
        request = "a" * 32
        e.INPUT.write_text(
            json.dumps(dict(request_id=request, payload=dict(mode="shadow", previous="active")))
        )
        key = request + ":" + hashlib.sha256(e.INPUT.read_bytes()).hexdigest()
        self.assertEqual(lc.configure(key)["mode"], "shadow")
        with self.assertRaises(lc.ControlError):
            lc.configure(key)

    def test_dns_only_restart_is_throttled(self):
        c = self.c
        s = NS(
            coordinator=c,
            runtime_id="line",
            table_epoch=2,
            egress_guard=Mock(),
            ipv6_guard=Mock(),
            dns=Mock(),
            compiled={"dns": {}},
            _wait_dns_ready=Mock(),
        )
        with patch.object(service, "RUN", e.RUN), patch.object(service, "_write_dns_spec") as write:
            self.assertTrue(service.Service.recover_dns_child(s))
            self.assertFalse(service.Service.recover_dns_child(s))
            s.egress_guard.block.assert_called_once()
            s._wait_dns_ready.assert_called_once_with("line", 2)
            write.assert_called_once_with(dict(runtime_id="line", table_epoch=2))
            s.dns.start.assert_called_once()


class Prediction(unittest.TestCase):
    def setUp(self):
        m = self.m = mt.MasqueTests()
        m.setUp()
        self.addCleanup(m.tearDown)
        self.p = m.cfg["policies"][0]

    def query(self, target, protocol="TCP"):
        return rx.evaluate(self.m.cfg, self.m.rules, self.p["ip"], target, protocol)

    def test_capture_requires_matching_fresh_device(self):
        self.p.update(egress_guard="1")
        self.m.cfg["main"].update(enabled="1", apply_nonce="new")
        state = dict(
            state="running",
            time=rx.time.time(),
            applied_nonce="new",
            scope="devices",
            config_digest=service.routing_digest(self.m.cfg, self.m.rules),
            runtime_id="test",
            table_epoch="epoch",
            backend="masque",
            exit="seoul",
            devices=[self.p],
            egress_guard="ready",
        )

        def read():
            return rx.evaluate(self.m.cfg, self.m.rules, self.p["ip"], "1.0.1.4", "TCP", state)

        self.assertTrue(read()["captured"])
        state["devices"] = []
        self.assertFalse(read()["captured"])
        self.assertIsNone(read()["guard"])
        state.update(devices=[self.p], applied_nonce="older")
        self.assertFalse(read()["current"])

    def test_modes(self):
        for mode, target, want in [
            ("direct", "example.org", "unmanaged"),
            ("bypass_cn", "1.0.1.2", "direct"),
            ("bypass_cn", "example.org", "unknown"),
            ("global", "example.net", "proxy"),
            ("gfw", "x.example.net", "proxy"),
            ("gfw", "x.example.org", "direct"),
            ("whitelist", "x.example.cn", "direct"),
            ("whitelist", "x.example.org", "proxy"),
        ]:
            with self.subTest(mode=mode, target=target):
                self.p["mode"] = mode
                self.assertEqual(self.query(target)["path"], want)

    def test_conflict_explains_precedence(self):
        self.m.cfg["main"].update(
            custom_direct_domains=["example.org"], custom_proxy_domains=["app.example.org"]
        )
        r = self.query("app.example.org")
        self.assertEqual(
            (r["path"], r["reasons"], r["conflicts"]), ("direct", ["direct_set", "proxy_set"], 1)
        )

    def test_ipv6_udp_and_guard(self):
        self.p.update(mode="global", egress_guard="1")
        r = self.query("2606:4700:4700::1111")
        self.assertEqual(r["path"], "block")
        self.assertTrue(r["protected"])
        self.m.cfg["main"].update(backend="worker")
        self.assertEqual(self.query("example.org", "UDP")["path"], "block")
        self.m.cfg["main"].update(scope="lan", lan_network="10.77.50.0/24")
        self.assertFalse(self.query("1.0.1.2")["protected"])


class Migration(unittest.TestCase):
    def setUp(self):
        t = self.t = bt.ConfigBackup()
        t.setUp()
        self.addCleanup(t.doCleanups)

    def test_save_preflight_consumes_its_slot_only_once(self):
        request = "a" * 32
        folder = b.RUN / "requests"
        folder.mkdir(mode=0o700)
        path = folder / ("rules-input-" + request + ".json")
        path.write_text(
            json.dumps(
                dict(request_id=request, payload=dict(kind="main", values=dict(scope="lan")))
            )
        )
        path.chmod(0o600)
        key = request + ":" + hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertTrue(b.check_draft(key)["valid"])
        with self.assertRaises(b.ControlError):
            b.check_draft(key)

    def test_invalid_options_zero_writes(self):
        t = self.t
        for k in ("scope", "dns_transport", "ipv6_mode", "lan_mode"):
            with self.subTest(k=k), patch.object(b, "command") as cmd:
                doc = json.loads(json.dumps(t.doc))
                doc["sections"][0][k] = "invalid"
                b.INPUT.write_text(json.dumps(doc))
                with self.assertRaises(b.ControlError):
                    t.import_input()
                cmd.assert_not_called()
                self.assertEqual(b.UCI.read_text(), "old config\n")
                self.assertFalse(b.journal().exists())

    def test_normal_apply_validates_before_commit(self):
        with (
            patch.object(
                control,
                "read_config",
                return_value=dict(main={"dns_transport": "invalid"}, policies=[]),
            ),
            patch.object(control, "command") as cmd,
        ):
            with self.assertRaises(b.ControlError):
                control.apply_settings()
            cmd.assert_not_called()

    def test_revision_recheck(self):
        t = self.t
        b.INPUT.write_text(json.dumps(dict(t.doc, base_revision=b.revision())))
        b.UCI.write_text("another change")
        with patch.object(b, "command") as cmd, self.assertRaises(b.ControlError):
            t.import_input()
        cmd.assert_not_called()
        self.assertEqual(b.UCI.read_text(), "another change")

    def test_interrupted_migration_recovery_idempotent(self):
        e.durable(
            b.journal(), dict(version=1, config="old", target="new", endpoint="{}", intent=None)
        )
        b.UCI.write_text("new")
        b.recover_before_start()
        b.recover_before_start()
        self.assertEqual(b.UCI.read_text(), "old")
        self.assertEqual(e.CONFIG.read_text(), "{}")
        self.assertFalse(b.journal().exists())

    def test_unknown_edit_pauses_recovery(self):
        e.durable(
            b.journal(), dict(version=1, config="old", target="new", endpoint="{}", intent=None)
        )
        with self.assertRaises(b.ControlError):
            b.recover_before_start()
        self.assertTrue(b.journal().exists())
        self.assertEqual(b.UCI.read_text(), "old config\n")

    def test_personal_rules_merge_replace_conflict(self):
        folder = self.t.p / "rules"

        def submit(rules, strategy):
            request = "a" * 32
            payload = dict(
                format="routepilot-personal-v1",
                strategy=strategy,
                rules=rules,
                revision=ro.revision(rules),
                base_revision=ro.revision(ro.load()),
            )
            b.INPUT.write_text(json.dumps(dict(request_id=request, payload=payload)))
            return b.personal_import(
                request + ":" + hashlib.sha256(b.INPUT.read_bytes()).hexdigest()
            )

        with patch.object(runtime, "RULES", folder), patch.object(ro, "RULES", folder):
            one = ro.normalize(dict(gfw=dict(added=["example.net"])))
            two = ro.normalize(dict(gfw=dict(excluded=["example.net"])))
            self.assertTrue(submit(one, "merge")["imported"])
            with self.assertRaises(b.ControlError):
                submit(two, "merge")
            self.assertEqual(b.personal_export()["rules"], one)
            submit(two, "replace")
            self.assertEqual(b.personal_export()["rules"], two)

    def test_section_limit(self):
        d = self.t.doc
        d["sections"].extend([{".name": "row" + str(i), ".type": "policy"} for i in range(62)])
        self.assertEqual(len(b.validate(d)[0]), 64)
        d["sections"].append({".name": "tooMany", ".type": "policy"})
        with self.assertRaises(b.ControlError):
            b.validate(d)


if __name__ == "__main__":
    unittest.main()
