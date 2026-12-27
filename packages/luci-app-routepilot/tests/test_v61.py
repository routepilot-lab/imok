"""Regression cases from the 6.0 delivery replay. All I/O is simulated."""

from test_v52 import fixture, tr, lc
from unittest.mock import patch, Mock
from types import SimpleNamespace as NS
from contextlib import ExitStack
import unittest
import threading
import tempfile
import incident
import dns_runtime
import diagnostics
from pathlib import Path
from threading import Event
from test_v52 import et, e
import endpoint_auto as ea
import endpoint_quality as eq
import speed_test as speed
import time
import json
import supervisor as sv
import service as se
import diagnostics as dg
import speed_compare as sc
from warp_cli import TunnelStatus as TS


def replay(
    case,
    protected=False,
    stall=0,
    gap=3,
    latency=0,
    path="proxy",
    probe_ok=False,
    *,
    fault=None,
    ipv6_down=False,
    poll=None,
):
    with fixture(tr.SupervisorRulesTests) as t, ExitStack() as stack:
        now = [0]

        def st():
            return now[0]

        s = t.svc = se.Service()
        s.egress_guard = Mock(selectors=("test",) if protected else (), state="off")
        s.ipv6_guard = Mock(active=False, state="off")
        s.plane = Mock(
            owned=True,
            protocol_preference="auto",
            protocol="MASQUE",
            client_process=None,
            bootstrap_resolv_active=False,
        )
        s.plane.tunnel_colo.return_value = None
        s.plane.ensure_control_firewall.return_value = "repaired"
        s.dns = Mock()
        s.check_capture = Mock()
        failures = []

        def fail(*args, **kwargs):
            failures.append(st())
            raise RuntimeError("controlled late failure")

        if fault:
            s._wait_dns_ready = Mock(side_effect=fail if fault == "dns" else None)
            s.tunnel_route = Mock(return_value=["dev", "sim"])
            s.install_capture_table = Mock(side_effect=fail if fault == "rules" else None)
            if fault == "forward":
                s.plane.forward.side_effect = fail
        if ipv6_down:
            s.ipv6_guard.active = True
            s.plane.probe_ipv6.side_effect = RuntimeError("IPv6 unavailable")
        s._remove_ipv6_routes = Mock(return_value=True)
        s.plane.connect.return_value = TS.CONNECTED
        s.backend = "masque"
        s.exit_ip = "1.1.1.1"
        calls = []
        direct = []
        verified = []
        rechecks = []
        applies = []
        stops = []
        times = []
        allowed = []
        checks = []
        s.egress_guard.allow.side_effect = lambda: allowed.append(st())

        def withdraw(**kw):
            s.compiled = None
            s.table_epoch = None
            s.transient_pending_since = None
            return True

        s.withdraw = Mock(side_effect=withdraw)
        s.plane.stop.side_effect = lambda: stops.append(st())

        def cli(*args, **kw):
            assert args[0] == "connect"
            calls.append(st())
            return NS(returncode=0)

        def status(*args, **kw):
            if case.startswith("fail_apply"):
                return TS.CONNECTED
            if case == "blip" and st() in [3, 6]:
                return TS.DISCONNECTED
            if case == "churn" and st() % 6 == 3:
                return TS.DISCONNECTED
            if case == "down" and st() > 0:
                return TS.DISCONNECTED
            return TS.CONNECTED

        def probe(*args, **kw):
            verified.append(st())
            if latency:
                Event().wait(latency)
                now[0] += latency
            if case == "blip" or (case == "veto" and st() >= 18):
                return "1.1.1.1"
            raise RuntimeError("controlled exit probe failure")

        def apply(cfg, c):
            applies.append(st())
            if case.startswith("fail_apply") and (case == "fail_apply_cold" or st() > 0):
                now[0] += stall
                c.update(nft="mock")
                if fault:
                    s.plane.probe.side_effect = None
                    s.plane.probe.return_value = "1.1.1.1"
                return se.Service._apply(s, cfg, c)
            s.compiled = c
            if ipv6_down:
                c.update(ipv6_proxy=True, ipv6_proxy_expected=["2001:db8::1"])
            s.table_epoch = "ep"
            s.runtime_id = "run" + str(len(applies))

        s.apply = Mock(side_effect=apply)
        s.plane.probe.side_effect = probe

        def alive(k):
            direct.append((st(), k))
            return case != "secondary" or k == "taobao"

        real = se.dns_quality
        history = dns_runtime.Outcomes()

        def quality(folder, runtime, epoch):
            if case in ("both", "dns_only") and st() > 0:
                for idx in range(10):
                    history.record(path, "offline" + str(idx % 2) + ".test", True)
            (t.run / "dns-state.json").write_text(
                json.dumps(
                    dict(
                        runtime_id=runtime,
                        table_epoch=epoch,
                        policies=[dict(index=1, outcomes=history.snapshot())],
                    )
                )
            )
            return real(t.run, runtime, epoch)

        def newcheck(**kwargs):
            checks.append(st())
            publish()

        def publish():
            event = t.events[-1]
            if event.get("state") != "running" or "exit" not in event:
                return
            r = {k: event[k] for k in dg.IDENTITY}
            r.update(
                state="done",
                finished_at=1000 + st(),
                results=[
                    dict(
                        id=k,
                        state="ok"
                        if (
                            (v[2] == "direct" and not (poll == "wan" and st() < 30))
                            or (poll == "green" and st() < 10)
                            or case == "dns_only"
                        )
                        else "failed",
                        dns_failed=(poll == "dns" and v[2] == "proxy" and st() < 30),
                    )
                    for k, v in dg.TARGETS.items()
                ],
            )
            (t.run / "connectivity.json").write_text(json.dumps(r))

        def step(i):
            event = t.events[-1]
            times.append(st())
            if event.get("state") == "running":
                (t.run / "status.json").write_text(
                    json.dumps(dict(event, time=1000 + st()), default=str)
                )
            if (
                not poll
                and (i == 1 or i % 12 == 0)
                and case not in ("churn", "down", "blip", "fail_apply_cold")
            ):
                publish()
            if case == "fail_apply_cold" and i == 1 and not verified:
                raise AssertionError(str(event))
            if latency:
                if len(verified) > 0 and verified[-1] == st():
                    Event().wait(latency + 0.02)
                now[0] = round(gap * i, 3)
                return
            now[0] += (
                event.get("retry", {}).get("seconds", 3)
                if event.get("retry") and event["retry"].get("action") == "restart"
                else 3
            )
            if st() >= 600:
                sv.STOP = True

        def mock(mod, name, **kwargs):
            stack.enter_context(patch.object(mod, name, create=True, **kwargs))

        mock(sv, "schedule_update", return_value=(None, "", None))
        mock(se, "finish_interrupted_update")
        mock(se, "_write_dns_spec")
        mock(se, "ensure_policy_rule")
        mock(se, "net")
        mock(se, "uci_value", return_value="0")
        mock(se, "WorkerPlane")
        mock(se, "clear_dns_redirects")
        mock(se, "command", return_value=NS(returncode=1, stdout=""))
        mock(se, "cli", side_effect=cli)
        mock(se, "read_status", side_effect=status)
        mock(dg, "direct_alive", side_effect=alive)
        mock(dg, "start", side_effect=newcheck)
        mock(lc, "missing_uplink", return_value=False)
        mock(se, "dns_quality", side_effect=quality)
        mock(se, "verify_dns_path", side_effect=lambda *a: rechecks.append(st()) or probe_ok)
        mock(se, "dns_state_ready", return_value=True)
        mock(time, "time", side_effect=lambda: 1000 + st())
        mock(time, "monotonic", side_effect=lambda: 1000 + st())
        mock(sc, "expire_queued")
        mock(sc, "discard_interrupted")
        t.run_loop(12 if latency else 200, step)
        return NS(
            checks=checks,
            failures=failures,
            v6_blocks=s.ipv6_guard.block.call_count,
            notes=[ev["message"] for ev in t.events if ev["state"] == "running"],
            stops=[v for v in stops[1:-1] if v < 600],
            probes=verified,
            dns=rechecks,
            applies=applies,
        )


def window(lag, delay):
    def direct(*a):
        if delay:
            Event().wait(delay)
        return True

    with (
        fixture(et.Automatic) as a,
        patch.object(lc, "missing_uplink", return_value=False),
        patch.object(diagnostics, "direct_alive", side_effect=direct),
        tempfile.TemporaryDirectory() as tmp,
    ):
        with_budget = incident.Incident(Path(tmp))
        a.s.runtime_id = "a"
        c = a.manager.coordinator = lc.Coordinator(e.RUN)
        c.budget = with_budget
        e.durable(e.CONFIG.with_name("coordinator.json"), {"mode": "active"})
        c.active = True
        c.deadline = a.now + 60
        start = a.s.recovery_started = a.now
        a.s.compiled = None
        a.tick()
        a.manager.selector.cooling[et.ALT] = a.now + 3600
        launched = 0
        switches = []
        results = []
        for elapsed in range(3, 61, 3):
            a.now = start + elapsed
            n = len(a.jobs)
            if not a.jobs[-1][0].done() and elapsed - launched >= lag:
                a.complete([et.row(et.PRIMARY, None, 3), et.row(et.ALT, 15, 0)])
                results.append(elapsed)
            if a.tick():
                switches.append(elapsed)
                break
            if len(a.jobs) > n:
                launched = elapsed
            if with_budget.jobs:
                Event().wait(0.06)
        with_budget.workers.shutdown()
        return switches


class NetworkCore(unittest.TestCase):
    def test_r03_late_result(self):
        r = replay("base", latency=0.045, gap=3.15)
        self.assertTrue(r.stops and r.stops[0] <= 30, r)

    def test_r06_c01_joint_failure(self):
        for path in ("domestic", "proxy"):
            for ok in (True, False):
                with self.subTest(path=path, ok=ok):
                    r = replay("both", path=path, probe_ok=ok)
                    self.assertTrue(r.dns)
                    self.assertTrue(r.probes and r.probes[0] <= 15)
                    self.assertTrue(r.stops and r.stops[0] <= 30)
                    self.assertLessEqual(len(r.stops), 2)
        self.assertFalse(replay("dns_only").stops)

    def test_r01_bounded_failed_capture(self):
        for guard in (False, True):
            with self.subTest(guard=guard):
                r = replay("fail_apply", guard, 5)
                self.assertGreaterEqual(len(r.stops), 1)
                self.assertLessEqual(len(r.stops), 2)
                self.assertGreater(len(r.probes), 3)
                self.assertLess(len(r.applies), 15)

    def test_e03_warm_direct(self):
        for lag in (12, 15, 16):
            with self.subTest(lag=lag):
                switches = window(lag, 0.045)
                if lag <= 15:
                    self.assertTrue(switches and switches[0] <= 36)
                else:
                    self.assertFalse(switches)

    def test_r09_auto_survey_limits(self):
        entries = ["162.159.197.%s:443" % i for i in range(4, 16)]
        with fixture(et.Automatic):
            official, extra = ea.pool(dict(source="official_client_cached_config", entries=entries))
            calls = active = peak = 0
            lock = threading.Lock()

            def handshake(*args, **kwargs):
                nonlocal active, peak, calls
                with lock:
                    active += 1
                    peak = max(peak, active)
                    calls += 1
                time.sleep(0.025)
                with lock:
                    active -= 1
                return 25

            with (
                patch.object(eq, "command", return_value=NS(stdout="Features: HTTP2")),
                patch.object(eq, "tcp_handshake", side_effect=handshake),
                patch.object(eq, "quic_handshake", side_effect=AssertionError),
                patch.object(ea, "pool", return_value=(official, extra)),
            ):
                r = ea.survey(official + extra, recovery=True)
                self.assertTrue(r["rows"])
                self.assertLessEqual((peak, calls), (3, 30))
                self.assertLessEqual(calls, 30)

    def test_s03_bytes_and_whole_sample(self):
        for i in range(7):
            for low in (0, 512):
                with self.subTest(i=i, low=low):
                    seq = [1000000] * 8
                    seq[i : i + 2] = [low] * 2
                    samples = [(i + 0.1, size) for i, size in enumerate(seq) if size]
                    with (
                        patch.object(
                            speed, "request", return_value=NS(returncode=0, stdout="0.05")
                        ),
                        patch.object(speed, "cpu_times", return_value={}),
                        patch.object(speed, "trace_ip", return_value="1.1.1.1"),
                        patch.object(
                            speed,
                            "stream_download",
                            return_value=(
                                sum(seq),
                                8,
                                "duration",
                                speed.download_rates(samples, 8),
                            ),
                        ),
                    ):
                        out = speed.measure_path(
                            "masque", "proxy", "1.1.1.1", time.monotonic() + 20
                        )
                        self.assertEqual(out["stalled_seconds"], 0 if low else 2)
                        self.assertEqual(out.get("seconds_bytes"), seq)
                        if not low:
                            self.assertFalse(out["ranking_eligible"])

    def test_r09_shared_ledger_and_priority(self):
        from probe_budget import admission, Deferred

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with admission(root, "survey"), admission(root, "survey"), admission(root, "final"):
                with self.assertRaises(Deferred), admission(root, "normal"):
                    self.fail("fourth concurrent slot")
            for _ in range(15):
                with admission(root, "survey"):
                    pass
            with self.assertRaises(Deferred), admission(root, "survey"):
                self.fail("must reserve space for mandatory checks")
            i = incident.Incident(root)
            self.addCleanup(i.workers.shutdown)
            for n in range(9):
                self.assertTrue(i.observe(n, lambda: True))
            self.assertIsNone(i.observe("more", lambda: True))
            for n in range(3):
                self.assertTrue(i.observe(n, lambda: True, final=True))
            self.assertIsNone(i.observe("last", lambda: True, final=True))

    def test_r03_completion_wakes_without_relaxing_final_freshness(self):
        with tempfile.TemporaryDirectory() as folder:
            i = incident.Incident(Path(folder))
            self.addCleanup(i.workers.shutdown)
            gate = Event()
            self.assertIsNone(i.observe("queued", lambda: gate.wait(1)))
            gate.set()
            self.assertTrue(i.wakeup.wait(1))
            self.assertTrue(i.observe("queued", lambda: False))
            clock = [1000]
            with patch.object(time, "monotonic", side_effect=lambda: clock[0]):
                gate.clear()
                i.wakeup.clear()
                self.assertIsNone(i.observe("final", lambda: gate.wait(1), final=True))
                gate.set()
                self.assertTrue(i.wakeup.wait(1))
                clock[0] += 3.1
                self.assertIsNone(i.observe("final", lambda: True, final=True))

    def test_r06_dns_only_not_evidence_of_broken_transport(self):
        rows = [
            dict(id=k, state="ok" if v[2] == "direct" else "failed", dns_failed=v[2] == "proxy")
            for k, v in dg.TARGETS.items()
        ]
        self.assertFalse(dg.failed_batch(dict(results=rows)))
        state = dict(
            time=1,
            state="running",
            backend="masque",
            runtime_id="r",
            exit_ip="1.1.1.1",
            generation="g",
            exit="x",
            line_wait=True,
        )
        self.assertFalse(dg.ready(state, 1))
        self.assertTrue(dg.ready(dict(state, dns_only_wait=True), 1))
        self.assertFalse(dg.ready(dict(state, dns_only_wait=True, egress_guard="blocking"), 1))

    def test_deferred_not_failure_and_short_backoff(self):
        from probe_budget import Deferred

        with tempfile.TemporaryDirectory() as folder:
            budget = incident.Incident(Path(folder))
            self.addCleanup(budget.workers.shutdown)
            sample = Mock(side_effect=Deferred("inconclusive"))
            with patch.object(time, "monotonic", return_value=1000) as clock:
                for _ in range(4):
                    self.assertIsNone(budget.observe("a", sample))
                self.assertEqual(sample.call_count, 1)
                clock.return_value = 1007
                self.assertIsNone(budget.observe("a", sample))
                self.assertEqual(sample.call_count, 2)

    def test_action_cannot_be_reused_by_unrelated_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            budget = incident.Incident(Path(folder))
            self.addCleanup(budget.workers.shutdown)
            svc = Mock()
            svc.stop.return_value = {"direct": True}
            for _ in range(2):
                budget.begin_tick()
                self.assertTrue(budget.action())
            budget.begin_tick()
            budget.recover(svc, "health", RuntimeError("health"))
            svc.stop.assert_not_called()
            svc.suspend_capture.assert_called_once()
            self.assertGreater(budget.retry_after, time.monotonic())

    def test_deferred_survey_does_not_look_like_unmeasured_fallback(self):
        from probe_budget import Deferred

        with patch.object(eq, "admission", side_effect=Deferred("full")):
            r = eq.measure(["162.159.197.2:500"], Mock(), quota=Path("."))
            self.assertFalse(r["rows"])
            self.assertEqual(r.get("deferred"), ["162.159.197.2:500"])

    def test_warm_proof_reused_and_failed_recheck_cancels_it(self):
        s = ea.Selector("revision")
        b = Mock(wan_finished=100)
        b.direct.side_effect = [True, None, False]
        with patch.object(time, "monotonic", return_value=100) as clock:
            self.assertTrue(s.wan_ready(b, "key"))
            clock.return_value = 102
            self.assertTrue(s.wan_ready(b, "key"))
            self.assertEqual(b.direct.call_count, 1)
            clock.return_value = 104
            self.assertIsNone(s.wan_ready(b, "key"))
            self.assertFalse(s.wan_ready(b, "key"))
            self.assertIsNone(s.wan_proof)
