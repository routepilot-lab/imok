"""Local cross-window, recovery and interrupted write regressions."""

import fcntl
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_operator_recovery as operator
from test_v52 import fixture, manual, tr, bt, gate, b, e
from test_request_binding import put
import settings_write as sw


class SettingsTests(unittest.TestCase):
    def test_loss_of_guard_requires_exact_confirmation(self):
        mac = "02:00:00:00:00:01"
        policy = {
            ".type": "policy",
            "enabled": "1",
            "egress_guard": "1",
            "mac": mac,
            "name": "test",
            "ip": "192.168.1.5",
            "mode": "bypass_cn",
        }
        values = {"main": {".type": "main", "scope": "devices"}, "p": policy}
        ack = [["p", mac, policy["ip"], policy["name"]]]
        for edits in [
            {"main": [{"scope": "devices"}, {"scope": "lan"}]},
            {"p": [sw.fields(policy), dict(sw.fields(policy), enabled="0")]},
            {"p": [sw.fields(policy), dict(sw.fields(policy), mode="direct")]},
            {"p": [sw.fields(policy), None]},
            {"p": [sw.fields(policy), dict(sw.fields(policy), mac="02:00:00:00:00:02")]},
        ]:
            with self.subTest(edits=edits):
                for invalid in ([], [["p", mac, "", ""]], ack + ack):
                    with self.assertRaisesRegex(b.ControlError, "断网保护"):
                        sw.merge(values, edits, "a" * 32, False, invalid)
                self.assertTrue(sw.merge(values, edits, "a" * 32, False, ack))
        with self.assertRaisesRegex(b.ControlError, "断网保护"):
            sw.merge(
                dict(values, q=dict(policy, mac="02:00:00:00:00:03")),
                {"main": [{"scope": "devices"}, {"scope": "lan"}]},
                "a" * 32,
                False,
                ack,
            )
        self.assertTrue(sw.merge(values, {}, "a" * 32, True))

    def test_lost_reply_only_confirms_committed_nonce(self):
        with fixture(bt.ConfigBackup) as t:
            owner = "a" * 32
            gate.reserve(owner + ":0")
            gate.prepare(owner + ":0")
            main = {".type": "main", "enabled": "0"}

            def read(*args, **kwargs):
                if owner in b.UCI.read_text():
                    main["apply_nonce"] = owner
                return SimpleNamespace(stdout=json.dumps({"values": {"main": main}}))

            with (
                patch.object(sw, "command", side_effect=read),
                patch.object(b, "command", side_effect=t.fake_uci),
                patch.object(e, "sync_directory", side_effect=[OSError(), None]) as sync,
            ):
                with self.assertRaises(OSError):
                    sw.write(dict(owner=owner, epoch="0", edits={}, update=False))
                self.assertFalse(sw.result(owner + ":update")["saved"])
                self.assertFalse(sw.result("b" * 32 + ":apply")["saved"])
                self.assertTrue(sw.result(owner + ":apply")["saved"])
                self.assertEqual(sync.call_count, 2)
                with self.assertRaises(b.ControlError):
                    sw.result("invalid")

    def test_lookup_fences_delayed_write_without_cancelling_other_owner(self):
        with fixture(bt.ConfigBackup) as t:
            owner = "b" * 32
            gate.reserve(owner + ":0")
            gate.prepare(owner + ":0")
            old = b.UCI.read_bytes()
            raw = json.dumps({"values": {"main": {".type": "main", "enabled": "0"}}})
            with (
                patch.object(sw, "command", return_value=SimpleNamespace(stdout=raw)),
                patch.object(b, "command", side_effect=t.fake_uci),
            ):
                self.assertFalse(sw.result("c" * 32 + ":apply")["saved"])
                self.assertEqual(gate.read_lease(e.RUN)["owner"], owner)
                self.assertFalse(sw.result(owner + ":apply")["saved"])
                with self.assertRaises(e.ControlError):
                    sw.write(dict(owner=owner, epoch="0", edits={}, update=False))
                self.assertEqual(b.UCI.read_bytes(), old)

    def test_mode_and_schedule_are_independent(self):
        for first in (True, False):
            with self.subTest(first=first), fixture(manual.Endpoints):
                e.store_preferences(dict(mode="auto", hours=24, revision="initial"))
                tag = e.preference_tag(e.settings())

                def mode():
                    return e.save(put(e.INPUT, "a" * 32, dict(mode="preserve", base=tag)))

                def schedule():
                    return e.save_schedule(
                        put(
                            e.RUN / "endpoint-schedule-input",
                            "b" * 32,
                            dict(hours=72, base_hours=24),
                        )
                    )

                for apply in (schedule, mode) if first else (mode, schedule):
                    self.assertTrue(apply()["saved"])
                self.assertEqual(e.settings()["hours"], 72)
                self.assertEqual(e.settings()["mode"], "preserve")
                for apply in (mode, schedule):
                    with self.assertRaisesRegex(e.ControlError, "刷新"):
                        apply()
                with self.assertRaisesRegex(e.ControlError, "刷新"):
                    e.save(put(e.INPUT, "c" * 32, dict(mode="auto", hours=24)))
                self.assertEqual(e.settings()["hours"], 72)

    def test_staged_import_changes_with_empty_revision(self):
        with fixture(manual.Endpoints):
            e.store_preferences(dict(mode="auto", staged=True))
            tag = e.preference_tag(e.settings())
            e.store_preferences(dict(mode="auto", staged=True, staged_recovery=True))
            with self.assertRaisesRegex(e.ControlError, "刷新"):
                e.save(put(e.INPUT, "a" * 32, dict(mode="preserve", base=tag)))
            self.assertTrue(e.settings()["staged_recovery"])


class RecoveryTests(unittest.TestCase):
    def test_resume_cannot_overwrite_or_certify_another_entry(self):
        for case in ("before", "withdraw", "probe", "expected", "target_again"):
            with self.subTest(case=case), fixture(manual.Endpoints) as t:
                t.config()
                record = dict(
                    revision="one",
                    previous=e.override(),
                    target="162.159.197.2:443",
                    baseline="8.8.8.8",
                    vnet=t.main["vnet_usa"],
                    phase="apply",
                    state="applying",
                )
                e.durable(e.TRANSACTION, record)
                e.durable(e.APPLIED, record)
                other = record["target"] if case == "target_again" else "162.159.197.3:443"

                def change(**options):
                    (e.ROOT / "settings.json").write_text(
                        json.dumps({"override_warp_endpoint": other})
                    )
                    return record["baseline"]

                if case == "before":
                    change()
                if case == "withdraw":
                    t.svc.suspend_capture.side_effect = change
                if case == "expected":
                    t.main["expected_usa"] = "1.1.1.1"
                if case in ("probe", "target_again"):
                    t.svc.plane.probe.side_effect = change
                with self.assertRaises(e.ControlError):
                    e.Manager().tick(t.svc, t.main)
                if case != "expected":
                    self.assertEqual(e.override(), other)
                if case not in ("probe", "target_again"):
                    t.svc.plane.connect.assert_not_called()
                self.assertFalse(e.read(e.APPLIED)["rollback_confirmed"])
                self.assertFalse(e.read(e.APPLIED)["exit_verified"])
                self.assertTrue(e.TRANSACTION.exists())
                self.assertTrue(e.classify_recovery(t.main)["startup_pause"])

    def test_power_is_unlocked_while_waiting_and_rechecked_before_connect(self):
        with fixture(manual.Endpoints) as t:
            t.config()
            record = dict(
                revision="one",
                previous=e.override(),
                target="162.159.197.2:443",
                baseline="8.8.8.8",
                vnet=t.main["vnet_usa"],
                phase="apply",
                state="applying",
            )
            e.durable(e.TRANSACTION, record)
            e.durable(e.APPLIED, record)
            unlocked = []

            def change_after_readback(target):
                with (e.RUN / "line-power.lock").open("a") as fd:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    unlocked.append(target)
                (e.ROOT / "settings.json").write_text(
                    json.dumps({"override_warp_endpoint": record["target"]})
                )

            with patch.object(e, "wait_override", side_effect=change_after_readback):
                with self.assertRaises(e.ControlError):
                    e.Manager().tick(t.svc, t.main)
            self.assertEqual(unlocked, [record["previous"]])
            t.svc.plane.connect.assert_not_called()
            self.assertTrue(e.classify_recovery(t.main)["startup_pause"])

    def test_cancel_during_switch_must_not_restore_over_changed_exit(self):
        with fixture(manual.Endpoints) as t:
            t.config()
            live = dict(t.main)
            original = e.set_override
            writes = []

            def switch(address, **kw):
                original(address, **kw)
                writes.append(address)
                live["expected_usa"] = "1.1.1.1"

            with (
                patch.object(e, "read_config", return_value={"main": live}),
                patch.object(e, "set_override", side_effect=switch),
            ):
                with self.assertRaises(e.ControlError):
                    e.Manager().tick(t.svc, t.main)
            self.assertEqual(writes, ["162.159.197.2:443"])
            self.assertTrue(e.TRANSACTION.exists())
            self.assertTrue(e.classify_recovery(live)["startup_pause"])

    def test_operator_cannot_clear_expected_exit_during_verification(self):
        with fixture(operator.OperatorRecovery) as op:
            op.queue()
            t = op.t
            live = dict(t.main)

            def change(**kw):
                live.pop("expected_usa")
                return op.record["baseline"]

            t.svc.plane.probe.side_effect = change
            with patch.object(e, "read_config", return_value={"main": live}):
                self.assertFalse(e.Manager().recover_requested(t.svc, t.main))
            t.svc.plane.probe.assert_called_once()
            self.assertFalse(e.read(e.APPLIED)["rollback_confirmed"])
            self.assertTrue(e.classify_recovery(live)["startup_pause"])

    def test_unbound_rollback_detects_cleared_expected_exit(self):
        for before in (True, False):
            with self.subTest(before=before), fixture(manual.Endpoints) as t:
                t.config()
                live = dict(t.main)
                record = dict(
                    revision="one",
                    previous=e.override(),
                    target="162.159.197.2:443",
                    baseline="8.8.8.8",
                    baseline_source="configured",
                    vnet=t.main["vnet_usa"],
                    phase="apply",
                    state="applying",
                )
                e.durable(e.TRANSACTION, record)

                def clear(**kw):
                    live.pop("expected_usa", None)
                    return record["baseline"]

                if before:
                    clear()
                t.svc.plane.probe.side_effect = clear
                with patch.object(e, "read_config", return_value={"main": live}):
                    with self.assertRaises(e.ControlError):
                        e.Manager().rollback(t.svc, record)
                self.assertEqual(t.svc.plane.connect.call_count, 0 if before else 1)
                self.assertTrue(e.TRANSACTION.exists())
                self.assertFalse(e.read(e.APPLIED).get("rollback_confirmed"))

    def test_busy_recovery_requires_new_confirmation(self):
        for late in (False, True):
            with (
                self.subTest(late=late),
                fixture(operator.OperatorRecovery) as op,
                patch.object(b, "UCI", op.t.p / "routepilot"),
            ):
                b.UCI.write_text("test")
                op.queue()
                token = "a" * 32 + ":0"
                t = op.t
                if late:
                    t.svc.suspend_capture.side_effect = lambda: gate.reserve(token)
                else:
                    gate.reserve(token)
                self.assertFalse(e.Manager().recover_requested(t.svc, t.main))
                gate.release(token)
                self.assertFalse(e.Manager().recover_requested(t.svc, t.main))
                self.assertTrue(e.classify_recovery(t.main)["startup_pause"])
                self.assertIn(
                    "重新确认恢复", e.read(e.RUN / "endpoint-recover-result.json")["message"]
                )
                t.svc.plane.connect.assert_not_called()

    def test_writer_wait_no_reapply_and_stop_wins(self):
        for stop in (False, True):
            with (
                self.subTest(stop=stop),
                fixture(tr.SupervisorRulesTests) as t,
                patch.object(e, "RUN", t.run),
                patch.object(b, "UCI", t.run / "routepilot"),
            ):
                b.UCI.write_text("test")
                run = t.run_loop
                token = "c" * 32 + ":0"

                def run_loop(n, advance, **kw):
                    elapsed = 0

                    def tick(i):
                        nonlocal elapsed
                        elapsed += time.sleep.call_args.args[0]
                        advance(elapsed / 3)
                        if i == 1:
                            gate.reserve(token)
                        if i == 5 and stop:
                            t.cfg["main"]["enabled"] = "0"
                        if i == 31:
                            gate.release(token)

                    return run(n, tick, **kw)

                t.run_loop = run_loop
                calls = t.replay_disconnect(
                    1, iterations=32, status=lambda s: "Disconnected" if s > 0 else "Connected"
                )
                self.assertEqual(calls, [] if stop else [33])
                self.assertEqual(t.svc.apply.call_count, 1)
                self.assertIn("保存", t.events[1]["message"])
                if stop:
                    self.assertEqual(t.events[5]["state"], "disabled")
