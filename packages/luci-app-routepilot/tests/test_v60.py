"""Acceptance gates. Local clocks, temporary ledgers, synthetic data only."""

import json
from pathlib import Path
import signal
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_v52 import fixture, trial, et, lc, service
import test_v56
import test_speed_compare
import speed_compare as compare
import speed_test as speed
import diagnostics as diag
import dns_runtime
import incident
import recovery_watch
import native


class RecoveryContracts(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.run = Path(self.tmp)
        self.clock = 1000
        self.enterContext(patch.object(time, "monotonic", side_effect=lambda: self.clock))

    def budget(self):
        i = incident.Incident(self.run)
        self.addCleanup(i.workers.shutdown)
        return i

    def test_r01_flaps_survive_recreation_and_release(self):
        i = self.budget()
        calls = []
        with patch.object(lc, "missing_uplink", return_value=False):
            for t in range(0, 600, 3):
                self.clock = 1000 + t
                if t % 6:
                    retry = recovery_watch.ConnectRetry()
                    retry.incident = i
                    retry.disconnected(lambda *a, **kw: calls.append(t) or Mock(returncode=0))
                else:
                    i.healthy()
                if t == 6:
                    i = self.budget()
        self.assertEqual(calls[:5], [3, 15, 39, 87, 183])
        self.assertEqual(len(calls), 8)
        i.degraded()
        self.assertFalse(i.healthy())
        self.clock += 29
        self.assertFalse(i.healthy())
        self.clock += 1
        self.assertTrue(i.healthy())
        self.assertEqual(i.attempts, 0)

    def test_r02_revalidate_after_short_loss(self):
        for duration in (3, 12):
            s = service.Service()
            s.compiled = {"vnet": "example"}
            s.exit_ip = "1.1.1.1"
            s.connected_since = 900
            s.plane = Mock()
            s.plane.probe.return_value = s.exit_ip
            with patch.object(service, "read_status") as status:
                status.return_value = service.TunnelStatus.CONNECTING
                s.tunnel_ready()
                self.clock += duration
                status.return_value = service.TunnelStatus.CONNECTED
                s.tunnel_ready()
                s.plane.probe.assert_called_once_with(strict=True, timeout=2)
                self.assertIsNone(s.transient_pending_since)
                s.transient_pending_since = self.clock - 3
                s.plane.probe.return_value = "9.9.9.9"
                with self.assertRaises(service.TunnelPending):
                    s.tunnel_ready()

    def test_r02_after_withdrawal_status_alone_is_not_proof(self):
        for duration in (3, 12, 18):
            for proof in ("1.1.1.1", "9.9.9.9", None):
                s = service.Service()
                s.exit_ip = "1.1.1.1"
                s.connected_since = None
                s.recovery_started = self.clock - duration
                s.recovery_reason = service.TunnelStatus.DISCONNECTED
                s.plane = Mock()
                s.plane.probe.return_value = proof
                with patch.object(
                    service, "read_status", return_value=service.TunnelStatus.CONNECTED
                ):
                    s.tunnel_ready()
                    self.assertIsNotNone(s.recovery_started)
                    self.assertIsNone(s.connected_since)
                    s.compiled = {"vnet": "example"}
                    if s.exit_ip == proof:
                        s.tunnel_ready()
                        self.assertIsNone(s.recovery_started)
                    else:
                        with self.assertRaises(service.TunnelPending):
                            s.tunnel_ready()
                        self.assertIsNotNone(s.recovery_started)

    def test_r06_offline_never_spends_budget(self):
        i = self.budget()
        i.offline = True
        self.assertFalse(i.attempt())
        self.assertFalse(i.action())
        self.assertEqual(i.attempts, 0)
        self.assertFalse(i.ledger.exists())
        i.offline = False
        self.assertTrue(i.attempt())

    def test_r08_r09_stalled_probe_does_not_hold_renewal(self):
        i = self.budget()
        gate = threading.Event()
        try:
            start = time.perf_counter()
            for k in range(4):
                self.assertIsNone(i.observe(k, lambda: gate.wait(2)))
            self.assertLess(time.perf_counter() - start, 0.5)
            self.assertEqual(len(i.jobs), 3)
            self.assertTrue(i.action())
            self.assertTrue(i.action())
            self.assertFalse(self.budget().action())
            self.clock += 600
            self.assertTrue(i.action())
        finally:
            gate.set()

    def test_r09_rate_cap_and_priority(self):
        i = self.budget()
        for k in range(27):
            self.assertTrue(i.observe(k, lambda: True))
        self.assertIsNone(i.observe("normal", lambda: True))
        for k in range(3):
            self.assertTrue(i.observe(k, lambda: True, final=True))
        self.assertIsNone(i.observe("extra", lambda: True, final=True))
        self.clock += 60
        self.assertTrue(i.observe("normal", lambda: True))

    def test_r09_restart_retains_budget_and_delayed_direct_fallback(self):
        i = self.budget()
        with patch.object(i, "observe", side_effect=[False, None, True]) as observe:
            self.assertIsNone(i.direct("same"))
            self.clock += 3
            self.assertTrue(i.direct("same"))
            self.assertEqual(
                [c.args[0][-1] for c in observe.call_args_list], ["baidu", "taobao", "taobao"]
            )
        self.assertTrue(i.observe("probe", lambda: True))
        self.assertEqual(self.budget().probes, i.probes)

    def test_e01_e02_restart_full_ledger_and_clock_reset(self):
        path = self.run / "endpoints"

        def reserve(key=None):
            return incident.reserve(path, key, self.clock + 1800, self.clock, 1800, 1)

        reserve("edge")
        self.clock += 131
        self.assertIn("edge", reserve())
        with self.assertRaises(ValueError):
            reserve("another")
        with patch.object(incident, "boot_id", return_value="reboot"):
            self.clock = 5
            self.assertIn("edge", reserve())
            self.clock += 1799
            self.assertIn("edge", reserve())
            self.clock += 1
            self.assertEqual({}, reserve())

    def test_e02_reconcile_crash_after_commit_without_losing_prior_cooldowns(self):
        for match in (False, True):
            path = self.run / str(match)
            trial = dict(generation="new", target="target", previous="old")
            incident.reserve(path, "other", self.clock + 1800, self.clock, 1800, 128)
            incident.reserve(path, "target", self.clock + 1800, self.clock, 1800, 128, intent=trial)
            final = dict(trial, state="applied", exit_verified=True)
            if not match:
                final["generation"] = "foreign"
            recovered = incident.reserve(path, None, 0, self.clock + 1, 1800, 128, applied=final)
            self.assertEqual(set(recovered), {"other", "old" if match else "target"})
            self.assertNotIn("intent", json.loads(path.read_text()))
            self.assertEqual(
                recovered, incident.reserve(path, None, 0, self.clock + 2, 1800, 128, applied=final)
            )

    def test_e01_refresh_and_selector_recreation(self):
        with fixture(et.Automatic) as a:
            a.outage()
            a.s.plane.probe.return_value = "1.1.1.1"
            self.assertTrue(a.tick())
            a.now += 1
            a.s.compiled = {"devices": []}
            a.s.recovery_started = None
            a.cache(et.PORT)
            a.tick()
            a.manager.selector = None
            a.now += 130
            a.cache(et.PRIMARY)
            a.s.compiled = None
            a.s.recovery_started = a.now - 31
            a.tick()
            a.complete([et.row(et.ALT, 12, 0), et.row(et.PRIMARY, None, 3)])
            self.assertFalse(a.tick())
            self.assertIn(et.ALT, a.manager.selector.hard)
            self.assertEqual(a.s.plane.connect.call_count, 1)

    def test_e03_offline_trial_veto_before_budget(self):
        with trial() as (a, c):
            c.budget = Mock()
            c.budget.direct.return_value = False
            self.assertFalse(a.tick())
            c.budget.action.assert_not_called()
            self.assertNotIn(("disconnect",), a.t.calls)

    def test_e03_last_allowed_tick_and_late_rejection(self):
        for elapsed in (36, 37, 42):
            with trial() as (a, c):
                a.now += elapsed - 31
                self.assertEqual(c.can_commit(), elapsed <= 36)
                if elapsed > 36:
                    self.assertFalse(a.tick())
                    self.assertNotIn(("disconnect",), a.t.calls)

    def test_d09_timeout_and_valid_replies(self):
        from dns_diagnostics import make_query

        for failed in (False, True):
            w = dns_runtime.Outcomes()
            policy = dict(_outcomes=w, mark=1, dns_foreign="127.0.0.1", china_domains=["test"])
            with patch.object(
                native,
                "exchange_reply",
                side_effect=TimeoutError if failed else None,
                return_value=(bytes((0, 0, 129, 128)), None),
            ):
                for i in range(20):
                    try:
                        native.fetch_response(make_query(f"a{i}.test"), policy, False)
                    except TimeoutError:
                        self.assertTrue(failed)
            self.assertEqual(
                w.snapshot()["domestic"],
                dict(total=20, failed=20 if failed else 0, degraded=failed),
            )

    def test_d09_d10_observation_is_path_specific(self):
        w = dns_runtime.Outcomes()
        policy = dict(_outcomes=w, mark=1, dns_foreign="127.0.0.1", china_domains=["test"])
        from dns_diagnostics import make_query

        for _ in range(20):
            native.observe(policy, make_query("one.test"), None)
        self.assertFalse(w.snapshot()["domestic"]["degraded"])
        for i in range(20):
            native.observe(policy, make_query(f"d{i}.test"), None)
            native.observe(policy, make_query(f"d{i}.invalid"), b"\0\0\x81\x83")
        self.assertFalse(w.snapshot()["proxy"]["degraded"])
        state = dict(
            runtime_id="a", table_epoch="e", policies=[dict(index=1, outcomes=w.snapshot())]
        )
        (self.run / "dns-state.json").write_text(json.dumps(state))
        self.assertEqual(service.dns_quality(self.run, "a", "e"), ((1, "domestic"),))
        self.assertFalse(service.dns_quality(self.run, "b", "e"))
        self.clock += 31
        self.assertFalse(w.snapshot()["domestic"]["degraded"])


class Interleaving(unittest.TestCase):
    def test_r04_r05_direct_fallback_and_fresh_proxy_veto(self):
        for veto in (True, False):
            with fixture(test_v56.QualityTests) as q:
                q.direct.side_effect = lambda k: k == "taobao"
                self.assertTrue(q.tick())
                q.now += 12
                self.assertTrue(q.tick())
                q.now += 3
                if veto:
                    q.service.plane.probe.side_effect = None
                    q.service.plane.probe.return_value = q.service.exit_ip
                    self.assertFalse(q.tick())
                else:
                    with self.assertRaises(diag.ForwardingFailure):
                        q.tick()
                self.assertEqual(q.direct.call_count, 2)

    def test_r03_busy_and_expired_reports(self):
        for busy in (0, 42, 45, 66, 240):
            with fixture(test_v56.QualityTests) as q:
                start = q.now
                for delta in range(0, busy + 33, 3):
                    q.now = start + delta
                    if delta >= busy:
                        result = diag.snapshot("connectivity.json", q.run)
                        if diag.needs_check(result, result, q.now):
                            q.save()
                    try:
                        q.tick(busy=delta < busy)
                    except diag.ForwardingFailure:
                        self.assertLessEqual(delta - busy, 30)
                        break
                else:
                    self.fail("no recovery")

    def test_s01_queued_job_must_match_session_and_age(self):
        for age, kind in (
            (21, "runtime_id"),
            (21, "exit_ip"),
            (21, "backend"),
            (21, "table_epoch"),
            (21, "dns_degraded"),
            (31, "age"),
        ):
            with fixture(test_speed_compare.SpeedComparisonTests) as c:
                with patch.object(time, "time", return_value=1000) as clock:
                    c.submit()
                    if kind != "age":
                        setattr(c.service, kind, "replacement")
                    clock.return_value += age
                    with patch.object(compare, "read_config", return_value=c.cfg):
                        self.assertIsNone(compare.execute(c.service, c.cfg, lambda: False, Mock()))
                    record = compare.load(compare.RESULT)
                    self.assertFalse(record["executed"])
                    self.assertFalse(record["restored"])
                    c.service.suspend_capture.assert_not_called()

    def test_s02_foreign_session_while_suspended(self):
        with fixture(test_speed_compare.SpeedComparisonTests) as c:
            c.submit()

            def swap(**kw):
                c.service.runtime_id = "unrelated"
                return True

            c.service.suspend_capture.side_effect = swap
            with (
                patch.object(compare, "read_config", return_value=c.cfg),
                patch.object(compare, "trial_row") as trial,
            ):
                record = compare.execute(c.service, c.cfg, lambda: False, Mock())
            self.assertEqual(record["outcome"], "config_changed")
            trial.assert_not_called()
            self.assertFalse(record["restored"])

    def test_s02_watchdog_interrupts_pause_without_false_restore(self):
        with fixture(test_speed_compare.SpeedComparisonTests) as c:
            c.submit()

            def expire(*a, **kw):
                left = signal.getitimer(signal.ITIMER_REAL)[0]
                self.assertTrue(0 < left <= 9)
                signal.raise_signal(signal.SIGALRM)

            with (
                patch.object(compare, "read_config", return_value=c.cfg),
                patch.object(compare, "trial_row", side_effect=expire),
            ):
                record = compare.execute(c.service, c.cfg, lambda: False, Mock())
            self.assertEqual("timeout", record["outcome"])
            self.assertEqual(signal.getitimer(signal.ITIMER_REAL)[0], 0)
            self.assertEqual(compare.load(compare.RESULT)["state"], "restoring")
            compare.finish(record, False)
            self.assertFalse(compare.load(compare.RESULT)["restored"])

    def test_s02_helper_stops_on_lease_loss_or_expiry(self):
        import subprocess
        import os

        # No protocol program, no network. A disposable child in its own process group.
        for disconnected in (False, True):
            rd, wr = os.pipe()
            with os.fdopen(rd, "rb"), os.fdopen(wr, "wb") as sender:
                code = (
                    "import sys,time;sys.path.insert(0,sys.argv[1]);"
                    "import speed_compare as m;m.watch_trial(int(sys.argv[2]));"
                    "print('ready',flush=True);time.sleep(10)"
                )
                with subprocess.Popen(
                    [sys.executable, "-c", code, str(Path(compare.__file__).parent), str(rd)],
                    pass_fds=(rd,),
                    start_new_session=True,
                    stdout=subprocess.PIPE,
                ) as helper:
                    try:
                        expiry = time.monotonic_ns() + 1_500_000_000
                        os.write(wr, expiry.to_bytes(8, "big"))
                        self.assertEqual(helper.stdout.readline(), b"ready\n")
                        if disconnected:
                            sender.close()
                        else:
                            os.write(wr, (time.monotonic_ns() + 250_000_000).to_bytes(8, "big"))
                        self.assertEqual(helper.wait(timeout=1), -signal.SIGKILL)
                    finally:
                        if helper.poll() is None:
                            helper.kill()

    def test_s03_tail_stall_timeout_and_normal_cap(self):
        for tail, reason in [
            ([8] * 5, "duration"),
            ([40, 0, 0, 0, 0], "duration"),
            ([0] * 5, "timeout"),
        ]:
            rates = speed.download_rates(
                [(i + 0.1, rate * 125000) for i, rate in enumerate([8] * 3 + tail)], 8
            )
            with (
                patch.object(speed, "trace_ip", return_value="1.1.1.1"),
                patch.object(speed, "request", return_value=Mock(returncode=0, stdout="0.1")),
                patch.object(speed, "cpu_times", return_value={}),
                patch.object(
                    speed,
                    "stream_download",
                    return_value=(512 if reason == "timeout" else 8000000, 8, reason, rates),
                ),
            ):
                row = speed.measure_path("masque", "proxy", "1.1.1.1", time.monotonic() + 20)
            self.assertEqual(row["ranking_eligible"], tail == [8] * 5)
            self.assertEqual(row["state"], "error" if reason == "timeout" else "done")
            if reason == "duration":
                self.assertEqual(row["stable_mbps"], 8)
                self.assertEqual(row["stalled_seconds"], 4 if tail[0] == 40 else 0)
