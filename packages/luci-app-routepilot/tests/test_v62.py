"""Offline regression of combined faults against the installed controller."""

from test_v61 import fixture, et, lc, e, ea, eq, diagnostics, incident, speed, NS, replay
from unittest.mock import patch
import time
import unittest


def trial(size, preload=0, cooled=False, lag=3, cost=0, http3=False, healthy=False, current=False):
    with (
        fixture(et.Automatic) as a,
        patch.object(lc, "missing_uplink", return_value=False),
        patch.object(diagnostics, "direct_alive", return_value=True),
    ):
        candidates = ["162.159.197.%s:443" % i for i in range(4, 4 + size)]
        a.cache(*candidates)
        if current:
            e.durable(e.ROOT / "settings.json", dict(override_warp_endpoint=candidates[0]))
            record = e.read(e.APPLIED)
            record["target"] = candidates[0]
            e.durable(e.APPLIED, record)
        a.s.runtime_id = "a"
        budget = incident.Incident(e.RUN)
        c = a.manager.coordinator = lc.Coordinator(e.RUN)
        c.budget = budget
        e.durable(e.CONFIG.with_name("coordinator.json"), {"mode": "active"})
        c.active = True
        c.deadline = a.now + 60
        start = a.s.recovery_started = a.now
        a.s.compiled = None
        s = []
        probes = []
        samples = []
        prep = []

        def tcp(host, port):
            probes.append(host)
            return 15 if host == candidates[-1].split(":")[0] else None

        def quic(host, port):
            probes.append("quic")
            return 12 if current and host == candidates[0].split(":")[0] else None

        prepare = ea.prepare

        def action(*args):
            r = prepare(*args)
            prep.append(a.now - start)
            a.now += cost
            return r

        with (
            patch.object(
                eq,
                "command",
                return_value=NS(stdout="Features: HTTP2" + (" HTTP3" if http3 else "")),
            ),
            patch.object(eq, "tcp_handshake", side_effect=tcp),
            patch.object(eq, "quic_handshake", side_effect=quic),
            patch.object(ea, "prepare", side_effect=action),
        ):
            if healthy:
                a.s.recovery_started = None
                a.tick()
                first, entries = a.jobs[-1]
                first.set_result(ea.survey(entries, recovery=False))
                a.now += 3
                a.tick()
                a.now += 3
                start = a.s.recovery_started = a.now
                c.deadline = start + 60
                probes.clear()
            from probe_budget import admission

            for i in range(preload):
                with admission(e.RUN, "sites"):
                    pass
            a.tick()
            if cooled:
                a.manager.selector.cooling[candidates[-1]] = a.now + 3600
            launched = 0
            for elapsed in range(3, 61, 3):
                a.now = start + elapsed
                n = len(a.jobs)
                f, entries = a.jobs[-1]
                if not f.done() and elapsed - launched >= lag:
                    r = ea.survey(entries, recovery=True)
                    samples.append(
                        (elapsed, len(r["rows"]), len(r.get("deferred", [])), r["recommended"])
                    )
                    f.set_result(r)
                if a.tick():
                    s.append(elapsed)
                    break
                if len(a.jobs) > n:
                    launched = elapsed
            budget.workers.shutdown()
            return s, len(probes), samples


def measured(samples, duration):
    total = sum(v for k, v in samples)
    with (
        patch.object(speed, "request", return_value=NS(returncode=0, stdout="0.05")),
        patch.object(speed, "cpu_times", return_value={}),
        patch.object(speed, "trace_ip", return_value="1.1.1.1"),
        patch.object(
            speed,
            "stream_download",
            return_value=(
                total,
                duration,
                "duration" if duration >= 8 else "sample_limit",
                speed.download_rates(samples, duration),
            ),
        ),
    ):
        row = speed.measure_path("masque", "proxy", "1.1.1.1", time.monotonic() + 20)
        return row


class Recovery62(unittest.TestCase):
    def test_r01_late_failure(self):
        for fault in ("dns", "forward", "rules"):
            for guard in (False, True):
                with self.subTest(fault=fault, guard=guard):
                    r = replay("fail_apply", guard, 5, fault=fault)
                    self.assertGreater(len(r.failures), 3)
                    self.assertEqual(len(set(r.stops)), len(r.stops), r.stops)
                    self.assertLessEqual(len(r.stops), 2, r.stops)

    def test_r06_automatic_poll(self):
        for case in ("wan", "dns", "green"):
            with self.subTest(case=case):
                r = replay("base", poll=case)
                self.assertEqual(r.checks[0], 3)
                start = 10 if case == "green" else 30
                self.assertTrue(r.probes and r.probes[0] >= start, r.probes)
                self.assertTrue(
                    any(start <= v <= start + (60 if case == "green" else 3) for v in r.checks),
                    r.checks,
                )
                self.assertTrue(
                    r.stops and r.stops[0] <= start + (90 if case == "green" else 33), r.stops
                )

    def test_r06_dual_stack(self):
        r = replay("base", True, ipv6_down=True)
        self.assertGreater(r.v6_blocks, 0)
        self.assertTrue(r.stops and r.stops[0] <= 30, r.probes)
        self.assertFalse(any("等待 DNS 就绪" in msg for msg in r.notes))
        only = replay("dns_only", True, ipv6_down=True, poll="normal")
        self.assertFalse(only.stops)
        self.assertTrue(only.checks)

    def test_r09_emergency_survey(self):
        for n, kw in [
            (6, dict(healthy=True)),
            (6, dict(preload=5)),
            (7, {}),
            (12, {}),
            (4, dict(http3=True)),
            (4, dict(cooled=True)),
        ]:
            with self.subTest(n=n, kw=kw):
                switches, count, rows = trial(n, **kw)
                self.assertLessEqual(count, 30)
                self.assertTrue(switches and 30 <= switches[0] <= 36, (switches, count, rows))

    def test_e03_preparation(self):
        for cost in (0.001, 0.2, 1.5):
            with self.subTest(cost=cost):
                switches, _, _ = trial(2, cooled=True, lag=15, cost=cost)
                self.assertTrue(switches and switches[0] + cost <= 36, switches)
        self.assertFalse(trial(2, cooled=True, lag=16, cost=0.2)[0])

    def test_s03_elapsed_stall(self):
        for start in (2, 2.15, 2.45, 2.75):
            for gap in (1.9, 2, 2.25):
                with self.subTest(start=start, gap=gap):
                    samples = [
                        (i / 20, 50000)
                        for i in range(160)
                        if not start < i / 20 < round(start + gap, 2)
                    ]
                    r = measured(samples, 8)
                    self.assertEqual(r["ranking_eligible"], gap < 2, r)
                    self.assertEqual(r["stalled_seconds"] >= 2, gap >= 2)
        self.assertFalse(measured([(i / 100, 125000) for i in range(600)], 6)["ranking_eligible"])

    def test_real_automatic_attempts_after_outage(self):
        import json
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            status = dict(
                state="running",
                runtime_id="session",
                backend="masque",
                generation="active",
                exit="usa",
                exit_ip="1.1.1.1",
                applied_nonce="A",
            )
            for mode in ("direct", "resolver"):
                with self.subTest(mode=mode):
                    for name in ("connectivity.json", "probe-window.json"):
                        (root / name).unlink(missing_ok=True)
                    count = []

                    def response(args, **kw):
                        count.append(now)
                        direct = any(k in args[-1] for k in ("taobao", "baidu"))
                        success = direct and (mode == "resolver" or now >= 30)
                        return NS(
                            returncode=0
                            if success
                            else 6
                            if mode == "resolver" and now < 30
                            else 28,
                            stdout="200 0.03" if success else "",
                        )

                    with (
                        patch.object(diagnostics, "RUN", root),
                        patch.object(diagnostics, "net", side_effect=response),
                        patch.object(diagnostics, "command", side_effect=response),
                    ):
                        for now in range(3, 34, 3):
                            (root / "status.json").write_text(
                                json.dumps(dict(status, time=1000 + now))
                            )
                            with (
                                patch.object(time, "time", return_value=1000 + now),
                                patch.object(time, "monotonic", return_value=1000 + now),
                            ):
                                diagnostics.run_check("all", True)
                                row = diagnostics.snapshot("connectivity.json")
                                if (
                                    now >= 30
                                    and not row.get("stale")
                                    and diagnostics.failed_batch(row)
                                ):
                                    break
                    self.assertLessEqual(len(count), 24)
                    self.assertTrue(not row["stale"] and diagnostics.failed_batch(row), count)

    def test_large_recovery_batch_keeps_confirmation_credit(self):
        from pathlib import Path
        import tempfile

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(eq, "command", return_value=NS(stdout="Features: HTTP2")),
            patch.object(eq, "tcp_handshake", return_value=10),
        ):
            entries = ["162.159.197.%s:443" % n for n in range(3, 35)]
            result = eq.probe_pool(entries, recovery=True, quota=Path(tmp))
            self.assertIn(result["recommended"], entries)
            self.assertTrue(all(len(r["samples_ms"]) == 3 for r in result["rows"]))

    def test_r06_return_of_local_route_overrides_cache(self):
        import json
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            status = dict(
                state="running",
                time=1000,
                runtime_id="session",
                backend="masque",
                generation="active",
                exit="usa",
                exit_ip="1.1.1.1",
                applied_nonce="A",
            )
            (root / "status.json").write_text(json.dumps(status))
            result = dict(
                status,
                state="done",
                finished_at=1000,
                results=[dict(id=k, state="failed") for k in diagnostics.TARGETS],
            )
            (root / "connectivity.json").write_text(json.dumps(result))
            schedule = diagnostics.AutomaticCheck(root)
            with (
                patch.object(lc, "missing_uplink", side_effect=[True, False]),
                patch.object(diagnostics, "start", return_value=None) as launch,
                patch.object(time, "time", side_effect=lambda: now),
                patch.object(time, "monotonic", side_effect=lambda: now),
            ):
                now = 1000
                schedule.tick()
                launch.assert_not_called()
                now = 1003
                schedule.tick()
                launch.assert_called_once()

    def test_r09_overlap_still_produces_a_verified_row(self):
        from pathlib import Path
        import tempfile
        from probe_budget import admission

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(eq, "command", return_value=NS(stdout="Features: HTTP2")),
            patch.object(eq, "tcp_handshake", return_value=20),
        ):
            root = Path(tmp)
            for _ in range(5):
                with admission(root, "sites"):
                    pass
            entries = ["162.159.197.%s:443" % n for n in range(3, 15)]
            self.assertTrue(eq.probe_pool(entries, quota=root)["recommended"])
            self.assertTrue(eq.probe_pool(entries, quota=root, recovery=True)["recommended"])

    def test_soft_cooling_must_not_replace_ready_peer(self):
        with fixture(et.Automatic) as a:
            a.s.recovery_started = a.now - 30
            a.s.compiled = None
            a.tick()
            a.manager.selector.cooling[et.ALT] = a.now + 600
            a.complete([et.row(et.PRIMARY), et.row(et.ALT)])
            self.assertTrue(a.tick())
            self.assertEqual(e.override(), et.PRIMARY)

    def test_withdrawal_exception_blocks_both_guards(self):
        from unittest.mock import Mock
        from pathlib import Path
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            owner = incident.Incident(Path(tmp))
            self.addCleanup(owner.workers.shutdown)
            service = Mock()
            service.suspend_capture.side_effect = RuntimeError("withdrawal failed")
            self.assertFalse(owner.suspend(service))
            service.egress_guard.block.assert_called_once()
            service.ipv6_guard.block.assert_called_once()

    def test_r09_sustained_site_failures_leave_room_for_rescue(self):
        from pathlib import Path
        from probe_budget import admission, Deferred
        import tempfile

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(eq, "command", return_value=NS(stdout="Features: HTTP2")),
            patch.object(eq, "tcp_handshake", return_value=20),
        ):
            root = Path(tmp)
            for _ in range(30):
                try:
                    with admission(root, "sites"):
                        pass
                except Deferred:
                    break
            entries = ["162.159.197.1:443", "162.159.197.2:443"]
            self.assertIn(eq.probe_pool(entries, quota=root, recovery=True)["recommended"], entries)
            with admission(root, "final"):
                pass
            status = dict(
                runtime_id="s", exit="usa", exit_ip="1.1.1.1", backend="masque", generation="a"
            )
            value = dict(
                status,
                state="done",
                finished_at=100,
                results=[
                    dict(id=k, state="pending" if v[2] == "proxy" else "ok")
                    for k, v in diagnostics.TARGETS.items()
                ],
            )
            self.assertTrue(diagnostics.needs_check(value, status, 101))

    def test_r09_busy_http3_failure_still_confirms_tls(self):
        from pathlib import Path
        from probe_budget import admission
        import tempfile

        for reachable in (1, 2):
            with (
                self.subTest(reachable=reachable),
                tempfile.TemporaryDirectory() as tmp,
                patch.object(eq, "command", return_value=NS(stdout="Features: HTTP3")),
                patch.object(eq, "quic_handshake", return_value=None),
                patch.object(
                    eq,
                    "tcp_handshake",
                    side_effect=lambda h, p: 20 if h.endswith(f".{reachable}") else None,
                ),
            ):
                root = Path(tmp)
                for _ in range(18):
                    with admission(root, "sites"):
                        pass
                entries = ["162.159.197.1:443", "162.159.197.2:443"]
                result = eq.probe_pool(entries, quota=root, recovery=True)
                self.assertEqual(result["recommended"], entries[reachable - 1])
                self.assertEqual(result["rows"][0]["samples_ms"], [20, 20, 20])
                for _ in range(6):
                    with admission(root, "final"):
                        pass
