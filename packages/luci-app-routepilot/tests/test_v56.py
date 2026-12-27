"""Network quality regression with local clocks, simulated uplinks and no router."""

import json
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_v52 import fixture, et, tr, lc, service
import test_speed_compare
import diagnostics as diag
import endpoint_auto as auto
import speed_test as speed
import speed_compare as compare
import supervisor
from public_errors import ControlError


class QualityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run = Path(tmp.name)
        self.now = 1000
        self.service = NS(
            backend="masque",
            exit_ip="1.1.1.1",
            runtime_id="run",
            table_epoch="epoch",
            compiled={"exit": "alpha"},
            plane=Mock(),
            connect_check=Mock(),
        )
        self.service.plane.probe.side_effect = TimeoutError
        self.watch = diag.QualityWatch(self.run)
        self.direct = self.enterContext(patch.object(diag, "direct_alive", return_value=True))
        self.wan = self.enterContext(patch.object(lc, "missing_uplink", return_value=False))
        self.ready = self.enterContext(patch.object(service, "dns_state_ready", return_value=True))
        for name in ("monotonic", "time"):
            self.enterContext(patch.object(time, name, side_effect=lambda: self.now))
        self.save()

    def save(self, states=None, **overrides):
        rows = [
            dict(id=k, state=(states or {}).get(k, "ok" if v[2] == "direct" else "failed"))
            for k, v in diag.TARGETS.items()
        ]
        result = dict(
            state="done",
            finished_at=self.now,
            runtime_id="run",
            generation="g",
            applied_nonce="n",
            backend="masque",
            exit="alpha",
            exit_ip="1.1.1.1",
            results=rows,
        )
        result.update(overrides)
        (self.run / "connectivity.json").write_text(json.dumps(result))

    def tick(self, busy=False):
        return self.watch.tick(self.service, "g", "n", busy=busy)

    def test_sustained_and_cooldown(self):
        self.assertTrue(self.tick())
        self.now += 11
        self.assertTrue(self.tick())
        self.service.plane.probe.assert_called_once_with(strict=True, timeout=2)
        self.now += 1
        self.assertTrue(self.tick())
        self.now += 3
        with self.assertRaises(diag.ForwardingFailure):
            self.tick()
        self.service.connect_check.assert_called_once()
        self.assertEqual(self.service.plane.probe.call_count, 3)  # Last-moment success must veto a rebuild.
        self.now += 299
        self.save()
        self.assertFalse(self.tick())
        self.now += 1
        self.assertTrue(self.tick())

    def test_ignore_non_forwarding_failures(self):
        for state in (
            {"google": "ok"},
            {"github": "restricted"},
            {"baidu": "failed", "taobao": "failed"},
        ):
            self.save(state)
            self.assertFalse(self.tick())
        for data in (
            dict(stale=True),
            dict(finished_at=901),
            dict(runtime_id="old"),
            dict(generation="old"),
            dict(results=[{}]),
            dict(applied_nonce="old"),
        ):
            self.save(**data)
            self.assertFalse(self.tick())
        self.save()
        self.assertFalse(self.tick(busy=True))
        self.wan.return_value = True
        self.assertFalse(self.tick())
        self.service.plane.probe.assert_not_called()

    def test_recovery_or_direct_loss_aborts_restart(self):
        self.assertTrue(self.tick())
        self.now += 13
        self.assertTrue(self.tick())
        self.direct.return_value = False
        self.assertFalse(self.tick())
        self.direct.return_value = True
        self.save()
        self.assertTrue(self.tick())
        self.now += 13
        self.assertTrue(self.tick())
        self.ready.return_value = False
        self.assertFalse(self.tick())
        self.save()
        self.service.plane.probe.side_effect = None
        self.service.plane.probe.return_value = self.service.exit_ip
        self.assertFalse(self.tick())
        self.assertIsNone(self.watch.pending)

    def test_dns_epoch_change_and_live_control(self):
        s = self.service
        self.ready.return_value = False
        s.recover_dns_child = Mock(return_value=True)
        with patch.object(service, "refresh_heartbeat", return_value=True) as refresh:
            service.check_dns_progress(s)
            self.now += 11
            service.check_dns_progress(s)
            refresh.assert_not_called()
            self.now += 2
            s.table_epoch = "other"
            service.check_dns_progress(s)
            self.now += 12
            service.check_dns_progress(s)
            refresh.assert_called_once()
            s.recover_dns_child.assert_not_called()
            self.now += 12
            refresh.return_value = False
            service.check_dns_progress(s)
            s.recover_dns_child.assert_called_once_with(stalled=True)
            self.ready.return_value = True
            service.check_dns_progress(s)
            self.assertIsNone(s._dns_stale)

    def test_speed_submission_during_recovery(self):
        baseline = dict(state="running", time=self.now, exit_ip="1.1.1.1")
        with patch.object(speed, "RUN", self.run):
            for flags in (
                dict(recovering=True),
                dict(tunnel_status="unknown"),
                dict(tunnel_status="pending"),
                dict(line_wait=True),
                dict(egress_guard="blocking"),
                dict(egress_guard="unverified"),
            ):
                changed = dict(baseline, **flags)
                (self.run / "status.json").write_text(json.dumps(changed))
                with self.assertRaises(ControlError):
                    speed.status()
                self.assertFalse(speed.same_line(baseline, changed))

    def test_speed_keeps_failures_and_short_samples(self):
        for failures in range(6):
            replies = [NS(returncode=28)] * failures + [NS(returncode=0, stdout="0.04")] * (
                5 - failures
            )
            rates = speed.download_rates([(0, 12500000), (1, 25000000)], 2)
            with (
                patch.object(speed, "trace_ip", return_value="1.1.1.1"),
                patch.object(speed, "request", side_effect=replies),
                patch.object(speed, "cpu_times", return_value={}),
                patch.object(
                    speed, "stream_download", return_value=(37500000, 2, "sample_limit", rates)
                ),
            ):
                result = speed.measure_path("masque", "proxy", "1.1.1.1", 1045)
            self.assertEqual(result["connect_successes"], 5 - failures)
            self.assertEqual(result["connect_timeouts"], failures)
            self.assertEqual(result["unstable"], failures >= 2)
            self.assertEqual(result["state"], "error" if failures == 5 else "done")
            if failures < 5:
                self.assertTrue(result["short_sample"])
                self.assertIsNone(result["stable_mbps"])
                self.assertEqual(result["seconds_mbps"], [100, 200])


class RecoveryTests(unittest.TestCase):
    def test_supervisor_recovers_once_and_resumes(self):
        with fixture(tr.SupervisorRulesTests) as t:
            t.svc.plane.probe = Mock(side_effect=TimeoutError)
            t.svc.table_epoch = "local"
            clock = [1000]

            def step(index):
                if index == 1:
                    result = {key: t.events[-1][key] for key in diag.IDENTITY}
                    result.update(
                        state="done",
                        finished_at=clock[0],
                        results=[
                            dict(id=k, state="ok" if target[2] == "direct" else "failed")
                            for k, target in diag.TARGETS.items()
                        ],
                    )
                    (t.run / "connectivity.json").write_text(json.dumps(result))
                clock[0] += 3

            with (
                patch.object(supervisor, "schedule_update", return_value=(None, "", None)),
                patch.object(diag, "direct_alive", return_value=True),
                patch.object(lc, "missing_uplink", return_value=False),
                patch.object(service, "dns_state_ready", return_value=True),
                patch.object(time, "time", side_effect=lambda: clock[0]),
                patch.object(time, "monotonic", side_effect=lambda: clock[0]),
            ):
                t.run_loop(15, step)
            self.assertEqual(sum(e.get("cause") == "forwarding_failure" for e in t.events), 1)
            self.assertEqual(t.svc.plane.probe.call_count, 3)  # Last-moment success must veto a rebuild.
            self.assertEqual(t.events[-2]["state"], "running")
            self.assertFalse(t.events[-2]["line_wait"])

    def test_stalled_child_repair_in_default_mode_blocks_until_new_heartbeat(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(service, "RUN", Path(folder)),
            patch.object(service, "_write_dns_spec"),
        ):
            s = NS(
                coordinator=NS(active=False, stopping=lambda: False, record=Mock()),
                dns=Mock(),
                runtime_id="line",
                table_epoch="table",
                egress_guard=Mock(),
                ipv6_guard=Mock(active=True),
                compiled={"dns": {}},
                _wait_dns_ready=Mock(),
            )
            self.assertTrue(service.Service.recover_dns_child(s, stalled=True))
            self.assertFalse(service.Service.recover_dns_child(s, stalled=True))
            s.egress_guard.block.assert_called_once_with("dns_not_ready")
            s.ipv6_guard.block.assert_called_once()
            s.egress_guard.allow.assert_not_called()
            s.dns.start.assert_called_once()
            s._wait_dns_ready.assert_called_once_with("line", "table")

    def test_heartbeat_compact_reply_with_eight_policies(self):
        import dns_runtime as dns

        spec = dict(
            runtime_id="current",
            generation="g",
            table_epoch="a" * 32,
            policies=[dict(port=12100 + i, mark=0, mode="global") for i in range(8)],
        )
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(dns, "root_peer", return_value=True),
            patch("dns_diagnostics.probe", return_value={"state": "ok"}) as lookup,
        ):
            run = Path(temp)
            child = dns.DNSRuntime(spec, run / "dns-control.sock", run / "dns-state.json")
            child.start()
            try:
                self.assertTrue(dns.refresh_heartbeat(run, "current", "a" * 32, spec))
                self.assertFalse(dns.refresh_heartbeat(run, "old", "a" * 32, spec))
                self.assertFalse(dns.refresh_heartbeat(run, "current", "b" * 32, spec))
                lookup.assert_called_once()
                self.assertIn("dns_foreign", lookup.call_args.args[0])
            finally:
                child.stop()

    def test_queued_speed_rechecked_before_withdrawal(self):
        with (
            fixture(test_speed_compare.SpeedComparisonTests) as c,
            patch.object(compare, "read_config", return_value=None) as read,
        ):
            c.submit()
            read.return_value = c.cfg
            c.service.quality_pending = True
            compare.execute(c.service, c.cfg, lambda: False, Mock())
            self.assertTrue(compare.REQUEST.exists())
            c.service.quality_pending = False
            c.service.transient_pending_since = 0
            compare.execute(c.service, c.cfg, lambda: False, Mock())
            c.service.suspend_capture.assert_not_called()
            self.assertTrue(compare.REQUEST.exists())

    def test_do_not_confirm_restore_during_pending(self):
        with fixture(tr.SupervisorRulesTests) as t:
            req = t.run / "request"
            req.touch()
            t.svc.transient_pending_since = None

            def execute(*args):
                req.unlink()
                t.svc.transient_pending_since = 10
                t.svc.reconnect = Mock()
                return dict(id="job")

            with (
                patch.object(compare, "REQUEST", req),
                patch.object(compare, "execute", side_effect=execute) as call,
                patch.object(compare, "finish") as finish,
                patch.object(compare, "discard_interrupted"),
                patch.object(compare, "expire_queued"),
            ):
                t.run_loop(3)
            call.assert_called_once()
            finish.assert_called_once_with(unittest.mock.ANY, restored=False)
            self.assertIn("testing", [event["state"] for event in t.events])

    def test_ranking_and_common_outage(self):
        rows = [et.row(et.PRIMARY, 12), et.row(et.ALT, 760, 1)]
        result = auto.rank(
            dict(transport="tls", rows=rows), [et.PRIMARY, et.ALT], "162.159.197.2:0", {}
        )
        self.assertEqual(result[0]["address"], et.PRIMARY)
        with fixture(et.Automatic) as a:
            for _ in range(3):
                a.tick()
                a.complete([et.row(et.PRIMARY, None, 3), et.row(et.ALT, None, 3)])
                a.tick()
                a.now += 1801
            self.assertFalse(a.manager.selector.cooling)
            a.s.recovery_started = a.now - 31
            a.s.compiled = None
            a.tick()
            a.complete(rows)
            self.assertTrue(a.tick())

    def test_rehabilitation_never_clears_trial_protection(self):
        with fixture(et.Automatic) as a:
            for _ in range(3):
                a.tick()
                a.complete([et.row(et.PRIMARY), et.row(et.ALT, None, 3)])
                a.tick()
                a.now += 1801
            selector = a.manager.selector
            self.assertIn(et.ALT, selector.cooling)
            a.s.recovery_started = a.now - 31
            a.s.compiled = None
            selector.hard[et.PRIMARY] = selector.cooling[et.PRIMARY] = a.now + 1800
            a.tick()
            a.complete()
            self.assertFalse(a.tick())
            self.assertIn(et.ALT, selector.cooling)
            a.now += 5
            a.tick()
            a.complete()
            self.assertTrue(a.tick())
            self.assertNotIn(et.ALT, selector.cooling)
            self.assertIn(et.PRIMARY, selector.cooling)
