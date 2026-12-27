"""Offline 6.3.1 regressions. Exercise the real on-disk rolling counter."""

import io
import json
import time
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch, Mock
from contextlib import ExitStack
import diagnostics as dg
import incident
import endpoint_quality as eq
import service
from probe_budget import admission


class Recovery631(unittest.TestCase):
    def setUp(self):
        stack = self.stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.now = 0
        self.status = dict(
            state="running",
            runtime_id="r",
            backend="masque",
            generation="g",
            exit="x",
            exit_ip="192.0.2.5",
        )
        stack.enter_context(patch.object(dg, "RUN", self.root))
        for name in ("monotonic", "time"):
            stack.enter_context(patch.object(time, name, side_effect=lambda: 1000 + self.now))

    def spend(self, count, when):
        self.now = when
        for _ in range(count):
            with admission(self.root, "normal"):
                pass

    def simulate(self, back, *, route=False, begin=0, restricted=(), end=65):
        calls = []

        def response(args, **kw):
            key = next(k for k, v in dg.TARGETS.items() if v[1] in args)
            ok = self.now < begin or (dg.TARGETS[key][2] == "direct" and self.now >= back)
            code = 403 if key in restricted else 200 if ok else 0
            calls.append((self.now, key, code))
            return NS(returncode=0 if code else 28, stdout=f"{code} 0.03")

        def launch(**kw):
            dg.run_check("all", True, restored=kw.get("restored", False))

        check = dg.AutomaticCheck(self.root)

        def proc(path):
            self.assertEqual(path, "/proc/net/route")
            row = "wan 00000000 0100000A 0003 0 0 1 00000000"
            return io.StringIO("" if route and begin <= self.now < back else row)

        with (
            patch.object(dg, "open", side_effect=proc, create=True),
            patch.object(dg, "net", side_effect=response),
            patch.object(dg, "command", side_effect=response),
            patch(
                "line_coordinator.missing_uplink",
                side_effect=lambda: route and begin <= self.now < back,
            ),
            patch.object(dg, "start", side_effect=launch),
        ):
            for self.now in range(3, end + 1, 3):
                (self.root / "status.json").write_text(
                    json.dumps(dict(self.status, time=1000 + self.now))
                )
                check.tick()
                self.assertLessEqual(sum(self.now - t < 60 for t, _, _ in calls), 30)
        return calls

    def test_healthy_then_route_disappears(self):
        calls = self.simulate(18, route=True, begin=5)
        self.assertFalse(any(5 <= t < 18 for t, _, _ in calls))
        self.assertEqual(min(t for t, _, _ in calls if t >= 18), 18)

    def test_restricted_and_timeout(self):
        for site in ("taobao", "baidu"):
            with self.subTest(site=site):
                for p in self.root.glob("*.json"):
                    p.unlink()
                calls = self.simulate(12, restricted=(site,), end=18)
                self.assertTrue(any(t <= 15 and c == 200 for t, k, c in calls), calls)
                self.assertTrue(dg.failed_batch(dg.snapshot("connectivity.json")))

    def test_no_blind_rebuild_for_two_restricted_sites(self):
        calls = self.simulate(12, restricted=("taobao", "baidu"), end=18)
        self.assertTrue(any(t > 3 for t, _, _ in calls))
        self.assertFalse(dg.failed_batch(dg.snapshot("connectivity.json")))

    def test_wan_return_with_competing_probes(self):
        for used in (0, 11, 15, 18):
            for back in (18, 31, 39, 45, 48, 52):
                with self.subTest(used=used, back=back):
                    for p in self.root.glob("*.json"):
                        p.unlink()
                    self.spend(used, -6)
                    calls = self.simulate(back, end=84)
                    self.assertLessEqual(min(t for t, k, c in calls if t >= back) - back, 3)
                    self.assertLessEqual(used + sum(t < 54 for t, _, _ in calls), 27)
                    self.assertTrue(dg.failed_batch(dg.snapshot("connectivity.json")))

    def test_quic_only_when_already_busy(self):
        for used in (16, 17, 18):
            for winner in ("4", "5"):
                with self.subTest(used=used, winner=winner):
                    (self.root / "probe-window.json").unlink(missing_ok=True)
                    self.spend(used, 0)
                    entries = ["162.159.197.4:443", "162.159.197.5:443"]
                    with (
                        patch.object(eq, "command", return_value=NS(stdout="Features: HTTP3")),
                        patch.object(
                            eq,
                            "quic_handshake",
                            side_effect=lambda h, p: 12 if h.endswith(winner) else None,
                        ),
                        patch.object(eq, "tcp_handshake", return_value=None),
                    ):
                        row = eq.probe_pool(entries, quota=self.root, recovery=True)
                    self.assertEqual(row["recommended"], entries[int(winner) - 4])
                    self.assertLessEqual(
                        len(json.loads((self.root / "probe-window.json").read_text())), 24
                    )

    def test_deferred_ipv6_is_not_a_network_failure(self):
        self.spend(24, -15)
        svc = service.Service()
        owner = svc.incident = incident.Incident(self.root)
        self.addCleanup(owner.workers.shutdown)
        svc.runtime_id = "s"
        svc.table_epoch = "a"
        svc.compiled = dict(ipv6_proxy=True, ipv6_proxy_expected=["2001:db8::1"])
        svc.egress_guard = Mock(selectors=("device",))
        svc.ipv6_guard = Mock(active=True, state="blocking")
        svc.plane = Mock()
        svc.plane.probe_ipv6.return_value = "2001:db8::1"
        with patch.object(service, "dns_state_ready", return_value=True):
            for self.now in range(0, 49, 3):
                owner.wakeup.clear()
                success = svc.confirm_egress_ready()
                if owner.v6_job:
                    self.assertTrue(owner.wakeup.wait(1))
                    success = svc.confirm_egress_ready()
                self.assertEqual(owner.v6_failures, 0)
                if self.now < 45:
                    svc.ipv6_guard.allow.assert_not_called()
                if success:
                    break
            self.assertTrue(success)
            self.assertEqual(svc.plane.probe_ipv6.call_count, 1)
            self.assertGreaterEqual(svc.egress_guard.allow.call_count, 16)

    def test_only_default_events_and_latch_busy_child(self):
        import struct

        def msg(table=254, prefix=0, kind=24):
            return struct.pack("=IHHIIBBBBB7x", 28, kind, 0, 0, 0, 2, prefix, 0, 0, table)

        self.assertFalse(dg.default_change(msg(123) + msg(prefix=24)))
        self.assertTrue(dg.default_change(msg(prefix=24) + msg(kind=25)))
        self.assertFalse(dg.default_change(msg()[:-1]))
        check = dg.AutomaticCheck(self.root)
        (self.root / "status.json").write_text(json.dumps(dict(self.status, time=1000)))
        check.next_check = 1060
        check.child = Mock()
        check.child.poll.side_effect = [None, 0]
        with (
            patch("line_coordinator.missing_uplink", return_value=False),
            patch.object(dg, "start", return_value=None) as start,
        ):
            check.changed.set()
            check.tick()
            start.assert_not_called()
            check.tick()
            start.assert_called_once_with(automatic=True, run=self.root, restored=True)

    def test_passive_direct_activity_wakes_waiting_probe_only_on_same_path(self):
        state = dict(
            self.status,
            state="done",
            stale=True,
            direct_pending=True,
            check_after=1006,
            direct_hint=["r", "epoch", 0],
        )

        def write(rid, epoch):
            data = dict(
                state="running",
                time=1000,
                runtime_id=rid,
                table_epoch=epoch,
                policies=[dict(outcomes=dict(domestic=dict(total=2, failed=1)))],
            )
            (self.root / "dns-state.json").write_text(json.dumps(data))

        write("other", "epoch")
        self.assertFalse(dg.needs_check(state, self.status, 1000))
        write("r", "obsolete")
        self.assertFalse(dg.needs_check(state, self.status, 1000))
        write("r", "epoch")
        self.assertTrue(dg.needs_check(state, self.status, 1000))

    def test_old_pressure_does_not_block_new_session(self):
        result = dict(
            self.status, runtime_id="old", direct_pending=True, check_after=1006, stale=True
        )
        self.assertTrue(dg.needs_check(result, self.status, 1000))

    def test_return_route_with_only_one_spare_credit(self):
        self.spend(24, -6)
        calls = self.simulate(18, route=True, begin=0, end=24)
        self.assertEqual(min((t for t, k, c in calls if c == 200), default=None), 18)

    def test_cached_success_becomes_a_busy_outage(self):
        self.spend(18, -6)
        (self.root / "connectivity.json").write_text(
            json.dumps(
                dict(
                    self.status,
                    state="done",
                    finished_at=940,
                    results=[dict(id=k, state="ok") for k in dg.TARGETS],
                )
            )
        )
        calls = self.simulate(31, end=72)
        self.assertLessEqual(min(t for t, _, _ in calls if t >= 31) - 31, 3)

    def test_second_partial_quic_still_has_tls_chance(self):
        self.spend(18, 0)
        entries = ["162.159.197.4:443", "162.159.197.5:443"]
        ticks = iter([None, 12, None, None])
        with (
            patch.object(eq, "command", return_value=NS(stdout="Features: HTTP3")),
            patch.object(eq, "quic_handshake", side_effect=lambda *a: next(ticks, None)),
            patch.object(
                eq, "tcp_handshake", side_effect=lambda h, p: 10 if h.endswith(".5") else None
            ),
        ):
            row = eq.probe_pool(entries, quota=self.root, recovery=True)
        self.assertEqual(row["recommended"], entries[1])
        self.assertLessEqual(len(json.loads((self.root / "probe-window.json").read_text())), 24)

    def test_one_credit_after_restricted_rechecks_other_host(self):
        self.spend(26, -57)
        self.now = 0
        (self.root / "status.json").write_text(json.dumps(dict(self.status, time=1000)))
        calls = []

        def fake(args, **kw):
            calls.append(args[-1])
            return NS(returncode=0, stdout="403 0.1" if "baidu" in args[-1] else "200 0.1")

        with (
            patch.object(dg, "net", side_effect=fake),
            patch.object(dg, "command", side_effect=fake),
        ):
            dg.run_check("all", True)
            self.assertTrue(dg.snapshot("connectivity.json")["probe_deferred"])
            self.now = 3
            dg.run_check("all", True)
        self.assertIn("taobao", calls[1])

    def test_dispatch_skipped_does_not_discard_edge(self):
        (self.root / "status.json").write_text(json.dumps(dict(self.status, time=1000)))
        check = dg.AutomaticCheck(self.root)
        check.route_lost = True
        with (
            patch("line_coordinator.missing_uplink", return_value=False),
            patch.object(dg, "start", return_value=None),
        ):
            check.tick()
        self.assertTrue(check.route_lost)

    def test_remaining_tls_slot_cannot_be_overtaken(self):
        import threading
        from contextlib import contextmanager

        @contextmanager
        def delayed(root, kind):
            if (
                kind == "fallback"
                and len(json.loads((root / "probe-window.json").read_text())) == 21
                and threading.current_thread() is not threading.main_thread()
            ):
                if not delayed.hit:
                    delayed.hit = True
                    threading.Event().wait(0.07)
            with admission(root, kind):
                yield

        delayed.hit = False
        with patch.object(eq, "admission", side_effect=delayed):
            self.test_second_partial_quic_still_has_tls_chance()

    def test_return_child_without_result_retries(self):
        (self.root / "status.json").write_text(json.dumps(dict(self.status, time=1000)))
        (self.root / "connectivity.json").write_text(
            json.dumps(
                dict(
                    self.status,
                    state="done",
                    finished_at=1000,
                    results=[dict(id=k, state="ok") for k in dg.TARGETS],
                )
            )
        )
        check = dg.AutomaticCheck(self.root)
        check.route_lost = True
        process = Mock()
        process.poll.return_value = 0
        with (
            patch("line_coordinator.missing_uplink", return_value=False),
            patch.object(dg, "start", return_value=process) as start,
        ):
            check.tick()
            self.now = 3
            check.tick()
            self.assertEqual(start.call_count, 2)

    def test_restricted_followup_retries_missed_host(self):
        self.spend(26, -57)
        self.now = 0
        (self.root / "status.json").write_text(json.dumps(dict(self.status, time=1000)))
        (self.root / "connectivity.json").write_text(
            json.dumps(
                dict(
                    self.status,
                    state="done",
                    finished_at=990,
                    results=[
                        dict(id=k, state="restricted" if k == "taobao" else "failed")
                        for k in dg.TARGETS
                    ],
                )
            )
        )
        calls = []

        def fake(args, **kw):
            calls.append(args[-1])
            return NS(returncode=0, stdout="403 0.1" if "baidu" in args[-1] else "200 0.2")

        with (
            patch.object(dg, "net", side_effect=fake),
            patch.object(dg, "command", side_effect=fake),
        ):
            dg.run_check("all", True)
            self.now = 3
            dg.run_check("all", True)
        self.assertIn("taobao", calls[1])

    def test_last_screen_in_tls_only_build(self):
        from contextlib import contextmanager
        import threading
        from probe_budget import usage

        @contextmanager
        def delay(root, kind):
            if kind == "fallback" and len(usage(root)) == 21 and not delay.hit:
                delay.hit = True
                threading.Event().wait(0.06)
            with admission(root, kind):
                yield

        for spent in (19, 21):
            with self.subTest(spent=spent):
                (self.root / "probe-window.json").unlink(missing_ok=True)
                self.spend(spent, 0)
                delay.hit = False
                entries = ["162.159.197.%s:443" % n for n in range(4, 8)]
                live = entries[21 - spent]
                with (
                    patch.object(eq, "admission", side_effect=delay),
                    patch.object(eq, "command", return_value=NS(stdout="Features: HTTP2")),
                    patch.object(
                        eq,
                        "tcp_handshake",
                        side_effect=lambda h, p: 12 if h + ":" + p == live else None,
                    ),
                ):
                    row = eq.probe_pool(entries, quota=self.root, recovery=True)
                self.assertEqual(row["recommended"], live)
