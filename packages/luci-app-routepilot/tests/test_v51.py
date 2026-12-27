"""5.1 cross-component regression cases. No real tunnels or system settings."""

from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace as NS
import hashlib
import json
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_endpoint_auto as et
import test_config_backup as bt
import test_masque as mt
import config_backup as b
import endpoint_control as e
import line_coordinator as lc
import route_explain as rx
import recovery_watch as watch
import service


class Recovery(unittest.TestCase):
    def setUp(self):
        a = self.a = et.Automatic()
        a.setUp()
        self.addCleanup(a.doCleanups)
        self.c = a.manager.coordinator = lc.Coordinator(e.RUN)
        e.durable(e.CONFIG.with_name("coordinator.json"), {"mode": "active"})
        self.c.active = True
        self.c.deadline = a.now + 60
        self.a.s.runtime_id = "first"

    def prepare(self):
        self.a.outage()
        self.a.now += 31
        self.before = e.APPLIED.read_bytes()

    def cancelled(self):
        self.assertFalse(self.a.tick())
        self.assertFalse(e.TRANSACTION.exists())
        self.assertEqual(e.APPLIED.read_bytes(), self.before)
        self.assertEqual(e.override(), "")
        self.assertFalse([c for c in self.a.t.calls if c[0] in ("disconnect", "tunnel", "connect")])
        self.a.s.plane.connect.assert_not_called()

    def test_power_off_after_precheck(self):
        self.prepare()
        main = dict(self.a.main)

        def withdraw():
            main["enabled"] = "0"
            return True

        self.a.s.suspend_capture.side_effect = withdraw
        with patch.object(e, "read_config", return_value={"main": main}):
            self.cancelled()

    def test_cancel_at_disconnect_boundary(self):
        self.prepare()
        original = et.auto.mplane.cli.side_effect
        main = dict(self.a.main)

        def cli(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[0] == "disconnect":
                main["enabled"] = "0"
            return result

        with (
            patch.object(e, "read_config", return_value={"main": main}),
            patch.object(et.auto.mplane, "cli", side_effect=cli),
            patch.object(e, "set_override") as write,
        ):
            self.assertFalse(self.a.tick())
            write.assert_not_called()
        self.assertTrue(self.c.refresh_required)
        self.assertFalse(e.TRANSACTION.exists())
        self.assertEqual(e.APPLIED.read_bytes(), self.before)
        self.a.s.plane.connect.assert_not_called()

    def test_lock_is_exclusive(self):
        with lc.power_lock(), (e.RUN / "line-power.lock").open("a") as other:
            with self.assertRaises(BlockingIOError):
                lc.fcntl.flock(other, lc.fcntl.LOCK_EX | lc.fcntl.LOCK_NB)

    def test_withdrawal_exhausts_reserve(self):
        self.prepare()

        def withdraw():
            self.a.now += 12
            return True

        self.a.s.suspend_capture.side_effect = withdraw
        self.cancelled()

    def test_deadline_passes_during_journal_write(self):
        self.prepare()
        durable = e.durable

        def slow(path, value):
            durable(path, value)
            if path == e.TRANSACTION:
                self.a.now += 31

        with patch.object(e, "durable", side_effect=slow):
            self.cancelled()

    def test_slow_old_probe_cannot_delay_recovery(self):
        a = self.a
        a.tick()
        old = a.jobs[0][0]
        a.now += 1
        a.s.recovery_started = a.now
        a.s.compiled = None
        a.tick()
        self.assertEqual(len(a.jobs), 2)
        a.now += 6
        a.complete()
        a.tick()
        a.now += 24
        self.assertTrue(a.tick())
        old.set_result(dict(transport="tls", rows=[et.row(et.PRIMARY)]))
        self.assertEqual(e.override(), et.ALT)
        self.assertEqual(self.c.history[-1]["action"], "verified")
        self.assertEqual(a.s.plane.connect.call_count, 1)

    def test_recovery_probe_has_separate_bounded_slot(self):
        future = et.auto.Future()
        future.recovery = True
        with (
            (e.RUN / "endpoint-quality.lock").open("a") as lock,
            patch.object(et.auto.mplane, "net", return_value=NS(stdout="{}")) as net,
        ):
            et.auto.fcntl.flock(lock, et.auto.fcntl.LOCK_EX)
            et.auto.measure_async(future, [et.PRIMARY])
            self.assertEqual(future.result(), {})
            self.assertLessEqual(net.call_args.kwargs["timeout"], 24)
            self.assertEqual(net.call_args.args[0][-1], "--recovery-survey")

    def test_mode_receipt_tied_to_observation(self):
        req = "a" * 32
        e.INPUT.write_text(
            json.dumps(dict(request_id=req, payload=dict(mode="shadow", previous="active")))
        )
        lc.configure(req + ":" + hashlib.sha256(e.INPUT.read_bytes()).hexdigest())
        self.assertFalse(lc.status()["confirmed"])
        self.c.observe(True, self.a.s, watch.RecoveryWatch())
        self.assertTrue(lc.status()["confirmed"])
        self.assertEqual(lc.status()["revision"], req)
        with patch.object(lc.time, "time", return_value=lc.time.time() + 60):
            self.assertFalse(lc.status()["confirmed"])


class Interrupted(BaseException):
    pass


class Migration(unittest.TestCase):
    def setUp(self):
        self.t = t = bt.ConfigBackup()
        t.setUp()
        self.addCleanup(t.doCleanups)
        e.store_preferences(dict(mode="auto", hours=24))
        b.INPUT.write_text(json.dumps(dict(t.doc, base_revision=b.revision())))

    def interrupt(self):
        def cut(args, **kw):
            if "revert" in args:
                raise Interrupted
            return self.t.fake_uci(args, **kw)

        with patch.object(b, "command", side_effect=cut), self.assertRaises(Interrupted):
            self.t.import_input()
        self.assertTrue(b.journal().exists())
        self.assertEqual(e.settings()["hours"], 12)

    def test_new_save_survives_startup(self):
        self.interrupt()
        slot = e.RUN / "endpoint-schedule-input"
        req = "b" * 32
        slot.write_text(json.dumps(dict(request_id=req, payload=dict(hours=72, base_hours=24))))
        result = e.save_schedule(req + ":" + hashlib.sha256(slot.read_bytes()).hexdigest())
        self.assertTrue(result["saved"])
        b.recover_before_start()
        self.assertEqual(e.settings()["hours"], 72)
        self.assertEqual(b.UCI.read_text(), "old config\n")
        self.assertFalse(b.journal().exists())

    def test_external_endpoint_edit_blocks_rollback(self):
        self.interrupt()
        e.store_preferences(dict(mode="auto", hours=72))
        before = b.revision()
        with self.assertRaises(b.ControlError):
            b.recover_before_start()
        self.assertTrue(b.journal().exists())
        self.assertEqual(b.revision(), before)

    def test_external_intent_edit_blocks_rollback(self):
        self.interrupt()
        e.durable(e.intent_path(), dict(hours=6))
        before = b.revision()
        with self.assertRaises(b.ControlError):
            b.recover_before_start()
        self.assertEqual(before, b.revision())

    def test_list_and_field_round_trip(self):
        rows = [
            {
                ".type": "main",
                ".name": "main",
                "organization": "test",
                "lan_interfaces": ["lan", "guest"],
            }
        ]
        valid = b.render(rows)
        b.verify_sections(valid, rows)
        for lost in [
            valid.replace("test", "other"),
            valid.replace("guest", "lan"),
            valid.replace("list ", "option "),
        ]:
            with self.assertRaises(b.ControlError):
                b.verify_sections(lost, rows)

    def test_parser_loses_fields(self):
        def parser(args, **kwargs):
            if "commit" in args:
                (Path(args[2]) / "routepilot").write_text(
                    "config main 'main'\n option enabled '0'\n"
                )
            return NS(stdout="", returncode=0)

        before = b.revision()
        with patch.object(b, "command", side_effect=parser), self.assertRaises(b.ControlError):
            self.t.import_input()
        self.assertEqual(before, b.revision())
        self.assertFalse(b.journal().exists())


class Status(unittest.TestCase):
    def setUp(self):
        self.m = m = mt.MasqueTests()
        m.setUp()
        self.addCleanup(m.tearDown)
        m.cfg["main"].update(enabled="1", apply_nonce="v")
        p = m.cfg["policies"][0]
        p.update(egress_guard="1", mode="global")
        self.state = dict(
            state="running",
            scope="devices",
            devices=[dict(p)],
            egress_guard="ready",
            time=rx.time.time(),
            applied_nonce="v",
            backend="masque",
            runtime_id="session",
            table_epoch="epoch",
            exit="seoul",
            config_digest=service.routing_digest(m.cfg, m.rules),
        )

    def check(self, status):
        return rx.evaluate(self.m.cfg, self.m.rules, "10.77.50.100", "example.org", "TCP", status)

    def test_evidence(self):
        self.assertTrue(self.check(self.state)["captured"])
        for change in [
            dict(backend="worker"),
            dict(devices=[dict(self.state["devices"][0], mode="gfw")]),
            dict(config_digest="old"),
            dict(runtime_id=""),
            dict(recovering=True),
            dict(exit="other"),
        ]:
            with self.subTest(change=change):
                r = self.check(dict(self.state, **change))
                self.assertFalse(r["current"])
                self.assertFalse(r["captured"])
                self.assertIsNone(r["guard"])

    def test_live_prediction_requires_current_dns_session(self):
        m = self.m
        folder = m.rules
        m.cfg["main"]["lan_networks"] = [dict(interface="br-lan", network="10.77.50.0/24")]
        m.cfg["rule_overrides"] = rx.load(folder)
        self.state["config_digest"] = service.routing_digest(m.cfg, folder)
        (folder / "status.json").write_text(json.dumps(self.state))
        payload = dict(source=m.cfg["policies"][0]["ip"], target="example.org", protocol="TCP")
        dns = dict(state="running", runtime_id="session", table_epoch="epoch", time=rx.time.time())
        with (
            patch.object(rx, "RUN", folder),
            patch.object(rx, "claim_request", side_effect=lambda *a: nullcontext(payload)),
            patch.object(rx, "read_config", return_value=m.cfg),
            patch.object(rx, "load", return_value=m.cfg["rule_overrides"]),
            patch.object(rx, "live_lan_networks", return_value=m.cfg["main"]["lan_networks"]),
            patch("lan_discovery.lan_interfaces", return_value=[]),
            patch("rules_update.rule_snapshot", side_effect=lambda: nullcontext(folder)),
        ):
            for mismatch in [
                {},
                dict(table_epoch="old"),
                dict(runtime_id="old"),
                dict(time=0),
                dict(classification_paused=True),
            ]:
                (folder / "dns-state.json").write_text(json.dumps(dict(dns, **mismatch)))
                self.assertEqual(rx.explain("req")["captured"], not mismatch)

    def test_changed_rules_without_nonce(self):
        (self.m.rules / "china.txt").write_text("1.0.2.0/24\n")
        self.assertFalse(self.check(self.state)["current"])
