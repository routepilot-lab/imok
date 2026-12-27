"""Deterministic 5.3 regressions. Local fake tunnel, private UCI and supervisor."""

import copy
import unittest
from unittest.mock import Mock, patch

from test_v52 import fixture, trial, manual, tr, bt, gate, b, e, service, warp_cli


class Stability(unittest.TestCase):
    def test_retry_rereads_power_before_dispatch(self):
        for change in ("enabled", "apply_nonce", None):
            with (
                self.subTest(change=change),
                fixture(tr.SupervisorRulesTests) as t,
                trial() as (a, _),
            ):
                t.cfg["main"].update(a.main)
                live = copy.deepcopy(t.cfg)

                def reader(**kw):
                    return copy.deepcopy(live)

                def status(*args, **kwargs):
                    if change:
                        live["main"][change] = "0"
                    return warp_cli.TunnelStatus.DISCONNECTED

                def tick(n):
                    if n == 1:
                        s = t.svc
                        s.compiled = None
                        s.recovery_started = a.now
                        s.recovery_reason = None
                        s.suspend_capture = Mock(return_value=True)
                        s.tunnel_ready = lambda: service.Service.tunnel_ready(s)
                        s.plane.ensure_control_firewall = Mock()

                with (
                    patch.object(service, "read_status", side_effect=status),
                    patch.object(service, "cli") as cli,
                    patch.object(e, "read_config", side_effect=reader),
                ):
                    t.run_loop(iterations=2, reader=reader, on_tick=tick)
                self.assertEqual(cli.call_count, int(not change))

    def test_save_waits_and_resumes(self):
        for recovery in (True, False):
            for late in (True, False):
                with (
                    self.subTest(recovery=recovery, late=late),
                    fixture(manual.Endpoints) as t,
                    patch.object(b, "UCI", t.p / "routepilot"),
                ):
                    b.UCI.write_text("config main 'main'")
                    t.config()
                    token = "a" * 32 + ":0"
                    if recovery:
                        r = dict(
                            revision="one",
                            previous="162.159.197.2:8443",
                            target="162.159.197.2:443",
                            baseline="8.8.8.8",
                            vnet=t.main["vnet_usa"],
                            phase="apply",
                            state="applying",
                        )
                        e.durable(e.TRANSACTION, r)
                        e.durable(e.APPLIED, r)
                    if late:
                        t.svc.suspend_capture.side_effect = lambda: gate.reserve(token)
                    else:
                        gate.reserve(token)
                    self.assertFalse(e.Manager().tick(t.svc, t.main))
                    self.assertFalse(e.Manager().pause_reason(t.main))
                    self.assertEqual(e.TRANSACTION.exists(), recovery)
                    t.svc.plane.connect.assert_not_called()
                    t.svc.suspend_capture.side_effect = None
                    gate.release(token)
                    self.assertTrue(e.Manager().tick(t.svc, t.main))
                    self.assertFalse(e.TRANSACTION.exists())
                    self.assertEqual(
                        e.read(e.APPLIED)["state"], "failed" if recovery else "applied"
                    )
                    self.assertFalse(e.Manager().tick(t.svc, t.main))

    def test_reservation_during_verification_keeps_request_until_release(self):
        with fixture(manual.Endpoints) as t, patch.object(b, "UCI", t.p / "routepilot"):
            b.UCI.write_text("test")
            t.config()
            token = "c" * 32 + ":0"

            def busy(**kw):
                gate.reserve(token)
                return "8.8.8.8"

            t.svc.plane.probe.side_effect = busy
            self.assertFalse(e.Manager().tick(t.svc, t.main))
            self.assertFalse(e.TRANSACTION.exists())
            self.assertEqual(e.override(), "162.159.197.2:8443")
            self.assertNotEqual(e.read(e.APPLIED, {}).get("revision"), "one")
            gate.release(token)
            t.svc.plane.probe.side_effect = None
            self.assertTrue(e.Manager().tick(t.svc, t.main))
            self.assertEqual(e.read(e.APPLIED)["state"], "applied")

    def test_cancel_after_override_is_not_preflight(self):
        with fixture(manual.Endpoints) as t:
            t.config()
            t.svc.plane.probe.side_effect = lambda **kw: (t.main.update(enabled="0") or "8.8.8.8")
            e.Manager().tick(t.svc, t.main)
            record = e.read(e.APPLIED)
            self.assertTrue(record["settings_restored"])
            self.assertFalse(record["connected"])
            self.assertEqual(record["phase"], "cancelled")

    def test_sequential_legacy_writer(self):
        with fixture(bt.ConfigBackup):
            token = "a" * 32 + ":0"
            gate.reserve(token)
            gate.validate(token)
            b.UCI.write_text("other version")
            gate.release(token)
            with self.assertRaises(b.ControlError):
                gate.reserve("b" * 32 + ":0")


class Settings(unittest.TestCase):
    def setUp(self):
        import settings_write

        self.w = settings_write
        self.token = "a" * 32
        self.payload = dict(
            owner=self.token,
            epoch="0",
            edits={"main": [{"update_hours": "24"}, {"update_hours": "12"}]},
            update=False,
        )
        self.values = {
            "main": {".type": "main", "enabled": "0", "update_hours": "24", "legacy": "kept"},
            "extra": {".type": "connection", "name": "old"},
        }

    def test_two_tabs_same_field_and_independent_edits(self):
        self.values["main"]["update_hours"] = "72"
        with self.assertRaisesRegex(b.ControlError, "update_hours.*24.*72.*12"):
            self.w.merge(self.values, self.payload["edits"], self.token, False)
        result = self.w.merge(
            self.values,
            {"main": [{"update_hours": "24"}, {"update_hours": "24", "dns_cache": "1"}]},
            self.token,
            False,
        )
        self.assertEqual(result[0]["update_hours"], "72")
        self.assertEqual(result[0]["dns_cache"], "1")
        self.assertEqual(result[0]["legacy"], "kept")
        self.assertEqual(result[1]["name"], "old")

    def test_devices_and_rules(self):
        edits = {"cfg12": [None, {"ip": "192.168.1.2", "name": "hello", "enabled": "1"}]}
        result = self.w.merge(self.values, edits, self.token, False)
        self.assertEqual(result[-1]["name"], "hello")
        self.values["cfg12"] = result[-1]
        with self.assertRaises(b.ControlError):
            self.w.merge(self.values, edits, self.token, False)
        with self.assertRaises(b.ControlError):
            self.w.merge(self.values, {"cfg12": [{"name": "old"}, None]}, self.token, False)
        result = self.w.merge(self.values, {"cfg12": [edits["cfg12"][1], None]}, self.token, False)
        self.assertEqual(len(result), 2)
        result = self.w.merge(self.values, {}, self.token, True)
        self.assertEqual(result[0]["update_nonce"], self.token)
        self.assertNotIn("apply_nonce", result[0])

    def test_backend_final_write(self):
        import hashlib
        import json
        from types import SimpleNamespace
        from request_input import prepare_requests

        for moment in ("ok", "expired", "replaced", "disabled", "wrong_owner", "replayed", "stale"):
            with self.subTest(moment=moment), fixture(bt.ConfigBackup) as t:
                owner = self.token + ":0"
                gate.reserve(owner)
                gate.prepare(owner)
                prepare_requests(e.RUN)
                slot = e.RUN / "requests" / ("settings-input-" + self.token + ".json")
                raw = json.dumps(dict(request_id=self.token, payload=self.payload))
                slot.write_text(raw)
                slot.chmod(0o600)
                request = self.token + ":" + hashlib.sha256(raw.encode()).hexdigest()
                if moment == "wrong_owner":
                    gate.release(owner)
                    gate.reserve("b" * 32 + ":0")
                elif moment == "disabled":
                    with gate.writer(stop=True):
                        b.UCI.write_text("disabled")
                elif moment == "stale":
                    gate.invalidate_views(e.RUN)
                now = gate.time.monotonic()

                def stage(args, **kwargs):
                    result = t.fake_uci(args, **kwargs)
                    if "commit" in args:
                        if moment == "expired":
                            clock.return_value = now + 11
                        if moment == "replaced":
                            b.UCI.write_text("newer")
                    return result

                with (
                    patch.object(
                        self.w,
                        "command",
                        return_value=SimpleNamespace(stdout=json.dumps({"values": self.values})),
                    ),
                    patch.object(b, "command", side_effect=stage),
                    patch.object(gate.time, "monotonic", return_value=now) as clock,
                ):
                    if moment in ("ok", "replayed"):
                        self.assertTrue(self.w.commit(request)["saved"])
                        self.assertIn("option update_hours '12'", b.UCI.read_text())
                        self.assertIsNone(gate.read_lease(e.RUN))
                        if moment == "replayed":
                            with self.assertRaises(b.ControlError):
                                self.w.write(self.payload)
                    else:
                        with self.assertRaises(b.ControlError):
                            self.w.commit(request)
                        self.assertEqual(
                            b.UCI.read_text(),
                            {"disabled": "disabled", "replaced": "newer"}.get(
                                moment, "old config\n"
                            ),
                        )
                self.assertFalse(slot.exists())
