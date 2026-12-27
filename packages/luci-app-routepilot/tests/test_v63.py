"""6.3 recovery contracts. Fake network, real admission, selector and clocks."""

import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace as NS

import diagnostics as dg
import incident
import service
from test_v62 import trial


class Recovery63(unittest.TestCase):
    def test_ipv6_does_not_hold_ipv4_or_publish_for_another_epoch(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(service, "dns_state_ready", return_value=True),
        ):
            svc = service.Service()
            owner = svc.incident = incident.Incident(Path(folder))
            svc.runtime_id = "session"
            svc.table_epoch = "a"
            svc.compiled = dict(ipv6_proxy=True, ipv6_proxy_expected=["2001:db8::1"])
            svc.egress_guard = Mock(selectors=("phone",))
            svc.ipv6_guard = Mock(active=True, state="blocking")
            svc.plane = Mock()
            release = threading.Event()
            started = threading.Event()

            def slow(*args, **kwargs):
                started.set()
                release.wait(1)
                return "2001:db8::1"

            svc.plane.probe_ipv6.side_effect = slow
            try:
                start = time.monotonic()
                self.assertFalse(svc.confirm_egress_ready())
                self.assertLess(time.monotonic() - start, 0.45)
                self.assertTrue(started.wait(0.25))
                self.assertFalse(svc.confirm_egress_ready())
                self.assertEqual(svc.plane.probe_ipv6.call_count, 1)
                self.assertEqual(svc.egress_guard.allow.call_count, 2)
                svc.table_epoch = "b"
                release.set()
                self.assertTrue(owner.wakeup.wait(0.5))
                svc.plane.probe_ipv6.side_effect = RuntimeError("down")
                self.assertFalse(svc.confirm_egress_ready())
                svc.ipv6_guard.allow.assert_not_called()
            finally:
                release.set()
                owner.workers.shutdown()

    def test_return_after_last_failed_check(self):
        for back in range(12, 30):
            with self.subTest(back=back), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                status = dict(
                    state="running",
                    runtime_id="s",
                    generation="r",
                    exit="usa",
                    exit_ip="1.1.1.1",
                    backend="masque",
                )
                calls = []

                def response(*args, **kwargs):
                    calls.append(now)
                    return NS(
                        returncode=0 if now >= back else 28,
                        stdout="200 0.04" if now >= back else "",
                    )

                with (
                    patch.object(dg, "RUN", root),
                    patch.object(dg, "net", side_effect=response),
                    patch.object(dg, "command", side_effect=response),
                    patch.object(time, "monotonic", side_effect=lambda: 1000 + now),
                    patch.object(time, "time", side_effect=lambda: 1000 + now),
                ):
                    for now in range(3, back + 4, 3):
                        (root / "status.json").write_text(json.dumps(dict(status, time=1000 + now)))
                        dg.run_check("all", True)
                        if calls and calls[-1] >= back:
                            break
                    self.assertTrue(calls and back <= calls[-1] <= back + 3, calls)
                    self.assertTrue(
                        all(r["state"] == "ok" for r in dg.snapshot("connectivity.json")["results"])
                    )

    def test_only_current_quic_succeeds(self):
        s, n, _ = trial(2, http3=True, current=True)
        self.assertTrue(s)
        self.assertLessEqual(n, 24)

    def test_deep_candidate_not_lost_to_repeated_failures(self):
        for n, h in [(13, False), (16, False), (12, True)]:
            with self.subTest(n=n, h=h):
                s, used, _ = trial(n, http3=h)
                self.assertTrue(s)
                self.assertLessEqual(used, 24)

    def test_partial_followup_does_not_starve_next_complete_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status = dict(
                state="running",
                runtime_id="s",
                generation="r",
                exit="usa",
                exit_ip="1.1.1.1",
                backend="masque",
            )
            calls = []

            def response(args, **kwargs):
                calls.append(now)
                online = now >= 54 and any(k in args[-1] for k in ("baidu", "taobao"))
                return NS(returncode=0 if online else 28, stdout="200 0.04" if online else "")

            with (
                patch.object(dg, "RUN", root),
                patch.object(dg, "net", side_effect=response),
                patch.object(dg, "command", side_effect=response),
                patch.object(time, "monotonic", side_effect=lambda: 1000 + now),
                patch.object(time, "time", side_effect=lambda: 1000 + now),
            ):
                for now in range(3, 85, 3):
                    (root / "status.json").write_text(json.dumps(dict(status, time=1000 + now)))
                    dg.run_check("all", True)
                    row = dg.snapshot("connectivity.json")
                    self.assertLessEqual(sum(t > now - 60 for t in calls), 30)
                    if dg.recent_result(row, status, 1000 + now) and dg.failed_batch(row):
                        break
                self.assertIn(54, calls)
                self.assertLessEqual(now, 66, calls)
                self.assertTrue(dg.recent_result(row, status, 1000 + now) and dg.failed_batch(row))

    def test_initial_capture_never_waits_for_remote_ipv6_and_requires_guard(self):
        from warp_cli import TunnelStatus

        class LocalReady(Exception):
            pass

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(service, "RUN", Path(tmp)),
            patch.object(service, "command", return_value=NS(returncode=1, stdout="")),
            patch.object(service, "clear_ipv6_dns_redirects"),
            patch.object(service, "_write_dns_spec", side_effect=LocalReady),
        ):
            svc = service.Service()
            svc.backend = "masque"
            svc.incident = incident.Incident(Path(tmp))
            self.addCleanup(svc.incident.workers.shutdown)
            svc.egress_guard = Mock(selectors=())
            svc.ipv6_guard = Mock(active=True, state="blocking")
            svc.plane = Mock()
            svc.plane.connect.return_value = TunnelStatus.CONNECTED
            svc.plane.probe.return_value = "1.1.1.1"
            svc.plane.probe_ipv6.side_effect = AssertionError("synchronous network wait")
            svc.dns = Mock()
            cfg = {"main": {}}
            compiled = dict(
                ipv6_proxy=True,
                ipv6_proxy_expected=["2001:db8::1"],
                exit="a",
                vnet="x",
                devices=[],
                dns={},
                nft="mock",
            )
            with self.assertRaises(LocalReady):
                svc._apply(cfg, compiled)
            svc.plane.prepare_ipv6.assert_called_once_with(gated=True)
            svc.ipv6_guard.state = "off"
            with self.assertRaisesRegex(RuntimeError, "IPv6"):
                svc._apply(cfg, compiled)
            svc.ipv6_guard.allow.assert_not_called()

    def test_mixed_ports_follow_the_rotated_order_and_reserve_tls(self):
        import endpoint_quality as quality

        first = "162.159.197.100:500"
        entries = [first] + [f"162.159.197.{n}:443" for n in range(4, 35)]
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(quality, "command", return_value=NS(stdout="Features: HTTP3")),
            patch.object(
                quality,
                "quic_handshake",
                side_effect=lambda host, port: 12 if port == "500" else None,
            ),
            patch.object(quality, "tcp_handshake", return_value=None),
        ):
            result = quality.probe_pool(entries, quota=Path(tmp), recovery=True)
            self.assertEqual(result["recommended"], first)
            self.assertLessEqual(len(json.loads((Path(tmp) / "probe-window.json").read_text())), 24)

    def test_confirmed_ipv6_is_only_published_by_the_controller(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(service, "dns_state_ready", return_value=True),
        ):
            svc = service.Service()
            owner = svc.incident = incident.Incident(Path(folder))
            self.addCleanup(owner.workers.shutdown)
            svc.runtime_id = "s"
            svc.table_epoch = "e"
            svc.compiled = dict(ipv6_proxy=True, ipv6_proxy_expected=["2001:db8::1"])
            svc.egress_guard = Mock(selectors=("phone",))
            svc.ipv6_guard = Mock(active=True, state="blocking")
            svc.plane = Mock()
            svc.plane.probe_ipv6.return_value = "2001:db8::1"
            self.assertFalse(svc.confirm_egress_ready())
            self.assertTrue(owner.wakeup.wait(0.5))
            svc.ipv6_guard.allow.assert_not_called()
            self.assertTrue(svc.confirm_egress_ready())
            svc.ipv6_guard.allow.assert_called_once()

    def test_failed_quic_confirmation_keeps_a_tls_opportunity(self):
        import endpoint_quality as quality
        from probe_budget import admission

        for spent in (0, 18, 20):
            with self.subTest(spent=spent), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                for _ in range(spent):
                    with admission(root, "normal"):
                        pass
                seen = set()

                def quic(host, port):
                    if host.endswith(".4") and host not in seen:
                        seen.add(host)
                        return 25
                    return None

                with (
                    patch.object(quality, "command", return_value=NS(stdout="Features: HTTP3")),
                    patch.object(quality, "quic_handshake", side_effect=quic),
                    patch.object(
                        quality,
                        "tcp_handshake",
                        side_effect=lambda host, port: 25 if host.endswith(".5") else None,
                    ),
                ):
                    result = quality.probe_pool(
                        [f"162.159.197.{n}:443" for n in range(4, 12)], quota=root, recovery=True
                    )
                    self.assertEqual(result["recommended"], "162.159.197.5:443")
                    self.assertLessEqual(
                        len(json.loads((root / "probe-window.json").read_text())), 24
                    )

    def test_worker_start_delay_does_not_skip_next_tick(self):
        from line_coordinator import __name__ as coordinator

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status = dict(
                state="running",
                runtime_id="s",
                generation="r",
                exit="usa",
                exit_ip="1.1.1.1",
                backend="masque",
            )
            result = dict(
                status,
                state="done",
                finished_at=990,
                recheck_at=1001,
                results=[dict(id=k, state="failed") for k in dg.TARGETS],
            )
            (root / "status.json").write_text(json.dumps(dict(status, time=1003)))
            (root / "connectivity.json").write_text(json.dumps(result))
            check = dg.AutomaticCheck(root)
            check.next_check = 1003.95
            with (
                patch.object(time, "time", return_value=1003.95),
                patch.object(time, "monotonic", return_value=1003.95),
                patch(coordinator + ".missing_uplink", return_value=False),
                patch.object(dg, "start", return_value=None) as start,
            ):
                check.tick()
                check.tick()
                start.assert_called_once()

    def test_later_candidate_cannot_overtake_slow_second_credit(self):
        import endpoint_quality as quality
        from contextlib import contextmanager
        from probe_budget import admission

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for _ in range(20):
                with admission(root, "normal"):
                    pass
            started = []
            lock = threading.Lock()

            @contextmanager
            def slow_second(root, kind):
                if kind == "fallback":
                    with lock:
                        started.append(kind)
                        second = len(started) == 2
                    if second:
                        threading.Event().wait(0.06)
                with admission(root, kind):
                    yield

            with (
                patch.object(quality, "admission", slow_second),
                patch.object(quality, "command", return_value=NS(stdout="Features: HTTP3")),
                patch.object(quality, "quic_handshake", return_value=None),
                patch.object(
                    quality,
                    "tcp_handshake",
                    side_effect=lambda h, p: 20 if h.endswith(".5") else None,
                ),
            ):
                result = quality.probe_pool(
                    [f"162.159.197.{i}:443" for i in range(4, 12)], quota=root, recovery=True
                )
                self.assertEqual(result["recommended"], "162.159.197.5:443")
                self.assertLessEqual(len(json.loads((root / "probe-window.json").read_text())), 24)
