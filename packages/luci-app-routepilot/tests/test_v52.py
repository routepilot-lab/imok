"""Fault injection for the shared line controller. No network or live UCI."""

import contextlib
import copy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_endpoint_auto as et
import test_endpoints as manual
import test_rules_supervisor as tr
import test_config_backup as bt
import endpoint_control as e
import line_coordinator as lc
import config_backup as b
import config_gate as gate
import service
import warp_cli


@contextlib.contextmanager
def fixture(case):
    obj = case()
    obj.setUp()
    try:
        yield obj
    finally:
        obj.tearDown()
        obj.doCleanups()


@contextlib.contextmanager
def trial(active=True):
    with fixture(et.Automatic) as a, patch.object(lc, "missing_uplink", return_value=False):
        a.s.runtime_id = "A"
        c = a.manager.coordinator = lc.Coordinator(e.RUN)
        if active:
            e.durable(e.CONFIG.with_name("coordinator.json"), {"mode": "active"})
        c.active = active
        c.deadline = a.now + 60
        a.s.recovery_started = a.now
        a.s.compiled = None
        a.tick()
        a.now += 31
        a.complete()
        yield a, c


class Tests(unittest.TestCase):
    def test_fresh_tunnel_before_disconnect(self):
        for active in [True, False]:
            for status in ["Connected", "unknown", "Unavailable"]:
                with self.subTest(status=status, active=active), trial(active) as (a, c):

                    def withdraw():
                        a.status = status
                        return True

                    a.s.suspend_capture.side_effect = withdraw
                    self.assertFalse(a.tick())
                    self.assertNotIn(("disconnect",), a.t.calls)
                    self.assertFalse(e.TRANSACTION.exists())
                    self.assertTrue(c.refresh_required)

    def test_shadow_and_active_deadlines(self):
        for active in [True, False]:
            for seconds in [6, 32]:
                with self.subTest(active=active, seconds=seconds), trial(active) as (a, c):

                    def withdraw():
                        a.now += seconds
                        return True

                    a.s.suspend_capture.side_effect = withdraw
                    self.assertFalse(a.tick())
                    self.assertNotIn(("disconnect",), a.t.calls)
                    self.assertEqual(e.override(), "")

    def test_manual_cancel_on_disabled_or_exit_change(self):
        for cause in ["enabled", "exit", "apply_nonce"]:
            with self.subTest(cause=cause), fixture(manual.Endpoints) as t:
                t.config()
                t.main.update(enabled="1")
                live = dict(t.main)

                def change():
                    live[cause] = "0" if cause == "enabled" else "other"
                    return True

                t.svc.suspend_capture.side_effect = change
                with patch.object(e, "read_config", return_value={"main": live}):
                    e.Manager().tick(t.svc, t.main)
                self.assertNotIn(("disconnect",), t.calls)
                self.assertEqual(e.override(), "162.159.197.2:8443")
                t.svc.plane.connect.assert_not_called()
                self.assertFalse(e.TRANSACTION.exists())
                self.assertNotEqual(e.read(e.APPLIED).get("state"), "applied")

    def test_manual_cancel_after_target_or_during_probe(self):
        for moment in ["write", "probe"]:
            with self.subTest(moment=moment), fixture(manual.Endpoints) as t:
                t.config()
                t.main.update(enabled="1")
                live = dict(t.main)
                write = e.set_override

                def commit(addr, **kw):
                    write(addr, **kw)
                    if moment == "write":
                        live["enabled"] = "0"

                def verify(**kw):
                    if moment == "probe":
                        live["enabled"] = "0"
                    return t.main["expected_usa"]

                t.svc.plane.probe.side_effect = verify
                with (
                    patch.object(e, "read_config", return_value={"main": live}),
                    patch.object(e, "set_override", side_effect=commit),
                ):
                    e.Manager().tick(t.svc, t.main)
                self.assertEqual(e.override(), "162.159.197.2:8443")
                self.assertEqual(t.svc.plane.connect.call_count, int(moment == "probe"))
                self.assertFalse(e.TRANSACTION.exists())

    def test_preserve_interleaved_uci_save(self):
        for phase in ["journal", "preferences"]:
            with self.subTest(phase=phase), fixture(bt.ConfigBackup) as t:
                e.store_preferences(dict(mode="auto", hours=24))
                b.INPUT.write_text(json.dumps(dict(t.doc, base_revision=b.revision())))
                real = e.durable
                new = "config main 'main'\n option enabled '0'\n option update_hours '72'\n"

                def write(path, value):
                    real(path, value)
                    if path == (b.journal() if phase == "journal" else e.CONFIG):
                        b.UCI.write_text(new)

                with (
                    patch.object(e, "durable", side_effect=write),
                    patch.object(b, "command", side_effect=t.fake_uci),
                    self.assertRaises(b.ControlError),
                ):
                    t.import_input()
                self.assertEqual(b.UCI.read_text(), new)
                self.assertEqual(e.settings()["hours"], 24)
                self.assertFalse(b.journal().exists())

    def test_supervisor_stop_after_override_or_during_verify(self):
        for moment in ["before-write", "after-write", "during-verify"]:
            with (
                self.subTest(moment=moment),
                fixture(tr.SupervisorRulesTests) as t,
                trial() as (a, c),
            ):
                t.cfg["main"].update(a.main)
                a.main.update(t.cfg["main"])
                live = copy.deepcopy(t.cfg)
                a.manager.selector = None
                a.now -= 31
                a.tick()
                a.now += 31
                a.complete()
                client = Mock()

                def disable():
                    live["main"].update(enabled="0", apply_nonce="latest")

                def withdraw():
                    if moment == "before-write":
                        disable()
                    return True

                a.s.suspend_capture.side_effect = withdraw
                original = e.set_override

                def commit(addr, **kw):
                    original(addr, **kw)
                    if addr and moment == "after-write":
                        disable()

                def verify(**kw):
                    if moment == "during-verify":
                        disable()
                    return a.main["expected_usa"]

                a.s.plane.probe.side_effect = verify

                def tick(s, main):
                    if not s.recovery_started:
                        return False
                    a.manager.coordinator = s.coordinator
                    return a.manager.tick(a.s, main)

                def reader():
                    e.Manager.return_value.tick.side_effect = tick
                    return copy.deepcopy(live)

                def on_tick(n):
                    if n == 1:
                        s = t.svc
                        s.compiled = None
                        s.recovery_started = a.s.recovery_started
                        s.recovery_reason = None
                        s.suspend_capture = Mock(return_value=True)
                        s.tunnel_ready = lambda: service.Service.tunnel_ready(s)
                        s.plane.ensure_control_firewall = Mock(return_value=None)

                with (
                    patch.object(e, "read_config", side_effect=lambda **kw: copy.deepcopy(live)),
                    patch.object(e, "set_override", side_effect=commit),
                    patch.object(
                        service, "read_status", return_value=warp_cli.TunnelStatus.DISCONNECTED
                    ),
                    patch.object(service, "cli", client),
                ):
                    t.run_loop(iterations=3, reader=reader, on_tick=on_tick)
                self.assertEqual(live["main"]["enabled"], "0")
                client.assert_not_called()
                self.assertIn("disabled", [i["state"] for i in t.events])
                self.assertEqual(e.override(), "")

    def test_session_owner_expiry_and_stop_preemption(self):
        token = "a" * 32 + ":0"
        other = "b" * 32 + ":0"
        with fixture(bt.ConfigBackup):
            gate.reserve(token)
            with self.assertRaises(b.ControlError):
                gate.reserve(other)
            gate.release(other)
            with self.assertRaises(b.ControlError), gate.writer():
                self.fail("import while saving")
            with gate.writer(stop=True):
                pass
            with self.assertRaises(b.ControlError):
                gate.validate(token)
            gate.reserve(other)
            with patch.object(gate.time, "monotonic", return_value=gate.time.monotonic() + 60):
                with self.assertRaises(b.ControlError):
                    gate.validate(other)
                gate.reserve(token)
                gate.validate(token)
                gate.release(token)

    def test_external_write_between_browser_staging_and_commit(self):
        with fixture(bt.ConfigBackup):
            token = "a" * 32 + ":0"
            gate.reserve(token)
            b.UCI.write_text("new UCI")
            with self.assertRaises(b.ControlError):
                gate.validate(token)
            gate.release(token)
            self.assertEqual(b.UCI.read_text(), "new UCI")

    def test_import_and_browser_are_exclusive_in_both_orders(self):
        with fixture(bt.ConfigBackup) as t:
            token = "a" * 32 + ":0"
            gate.reserve(token)
            b.INPUT.write_text(json.dumps(dict(t.doc, base_revision=b.revision())))
            with patch.object(b, "command", side_effect=t.fake_uci) as parser:
                with self.assertRaises(b.ControlError):
                    t.import_input()
                parser.assert_not_called()
                gate.release(token)
                b.INPUT.write_text(json.dumps(dict(t.doc, base_revision=b.revision())))
                self.assertTrue(t.import_input()["imported"])
            with self.assertRaises(b.ControlError):
                gate.reserve(token)
            token = "b" * 32 + ":" + gate.epoch(e.RUN)
            gate.reserve(token)
            gate.validate(token)
            gate.release(token)

    def test_stop_while_rolling_back_never_calls_connect_again(self):
        with fixture(manual.Endpoints) as t:
            t.config()
            live = dict(t.main)
            real = e.set_override

            def write(addr, **kw):
                real(addr, **kw)
                if addr.endswith(":8443"):
                    live["enabled"] = "0"

            t.svc.plane.probe.return_value = "1.1.1.1"
            with (
                patch.object(e, "set_override", side_effect=write),
                patch.object(e, "read_config", return_value=dict(main=live)),
            ):
                e.Manager().tick(t.svc, t.main)
            self.assertEqual(live["enabled"], "0")
            self.assertEqual(t.svc.plane.connect.call_count, 1)
            self.assertEqual(e.override(), "162.159.197.2:8443")
            self.assertFalse(e.TRANSACTION.exists())

    def test_manual_action_with_stale_request_leaves_live_capture_alone(self):
        with fixture(manual.Endpoints) as t:
            t.config()
            with patch.object(e, "read_config", return_value=dict(main=dict(t.main, enabled="0"))):
                self.assertFalse(e.Manager().tick(t.svc, t.main))
            t.svc.suspend_capture.assert_not_called()
            t.svc.plane.connect.assert_not_called()

    def test_operator_request_cannot_reconnect_after_stop(self):
        import test_operator_recovery as recovery

        with fixture(recovery.OperatorRecovery) as op:
            op.queue()
            live = dict(op.t.main)

            def withdraw():
                live["enabled"] = "0"
                return True

            op.t.svc.suspend_capture.side_effect = withdraw
            with patch.object(e, "read_config", return_value=dict(main=live)):
                self.assertFalse(e.Manager().recover_requested(op.t.svc, op.t.main))
            op.t.svc.plane.start.assert_not_called()
            op.t.svc.plane.connect.assert_not_called()
            self.assertTrue(e.RECOVERY.exists())

    def test_uplink_lost_during_withdrawal(self):
        for active in (True, False):
            with self.subTest(active=active), trial(active) as (a, c):

                def lost():
                    lc.missing_uplink.return_value = True
                    return True

                a.s.suspend_capture.side_effect = lost
                self.assertFalse(a.tick())
                self.assertNotIn(("disconnect",), a.t.calls)
                self.assertEqual(e.override(), "")
                self.assertFalse(e.TRANSACTION.exists())
