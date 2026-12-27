"""Virtual-clock supervision with fake control, WAN, DNS and data plane."""

import unittest
from test_v52 import fixture, tr, lc
import supervisor as sv
import service
import diagnostics as diag
import time
import json
import speed_compare as cmp
from unittest.mock import patch, Mock
from types import SimpleNamespace as NS
from warp_cli import TunnelStatus as TS


def replay(case, protected=False):
    with fixture(tr.SupervisorRulesTests) as t:
        s = t.svc
        renewals = []
        s.egress_guard.selectors = ("test",) if protected else ()
        s.egress_guard.allow.side_effect = lambda: renewals.append(at())
        s.suspend_capture = Mock(return_value=True)
        s.ipv6_guard = NS(active=False, state="off", block=Mock())
        if case == "wan":
            s.exit_ip = ""
        s.expected_exit = s.exit_ip
        s.transient_pending_since = s.last_status_check = s.connected_since = s.unknown_since = None
        s.bootstrap_resolv_restored = False
        s.plane.tunnel_colo = Mock(return_value=None)
        s.plane.probe = Mock(side_effect=TimeoutError)
        s.plane.optimize = Mock()
        s.dns = Mock()
        s.dns.alive.return_value = True
        s.check_capture = Mock()
        s.tunnel_ready = lambda: service.Service.tunnel_ready(s)
        s.health = Mock(side_effect=lambda: service.Service.health(s))
        s.confirm_egress_ready = Mock(side_effect=lambda: service.Service.confirm_egress_ready(s))
        s.table_epoch = "x"
        clock = [1000]
        calls = []
        direct = []
        verified = []
        req = t.run / "request"
        cmpcalls = []

        def at():
            return clock[0] - 1000

        def cli(*a, **kw):
            assert a[0] == "connect"
            calls.append(at())
            return NS(returncode=0)

        def read(*a, **kw):
            return (
                TS.DISCONNECTED
                if case in ("flap", "wan", "combined") and at() % 6 == 3
                else TS.CONNECTED
            )

        def verify(*a, **kw):
            verified.append(at())
            if case == "recovers" and at() >= 18:
                return s.exit_ip
            if case == "trace_ok":
                return s.exit_ip
            raise TimeoutError()

        s.plane.probe.side_effect = verify

        def alive(k):
            direct.append((at(), k))
            return case != "wan"

        def step(i):
            if (
                case not in ("combined", "healthy", "dns")
                and i in (1, 81, 161)
                and t.events[-1].get("exit")
            ):
                current = t.events[-1]
                result = {key: current[key] for key in diag.IDENTITY}
                result.update(
                    state="done",
                    finished_at=clock[0],
                    results=[
                        dict(id=k, state="ok" if tup[2] == "direct" else "failed")
                        for k, tup in diag.TARGETS.items()
                    ],
                )
                (t.run / "connectivity.json").write_text(json.dumps(result))
            if case == "queued_during_probe" and i == 2:
                req.touch()
            if case == "combined":
                if i == 1:
                    req.touch()
                if i == 3:
                    s.update_job = NS(poll=lambda: None)
                if i == 5:
                    s.update_job = None
                if i == 8:
                    t.cfg["main"]["enabled"] = "0"
            if case == "update":
                s.update_job = NS(poll=lambda: None) if i < 22 else None
            clock[0] += 3

        def execute(*a):
            cmpcalls.append((at(), s.quality_pending))
            req.unlink()

        routes = ((1, "domestic"),) if case in ("combined", "dns") else ()
        probes = []
        with (
            patch.object(service, "dns_quality", return_value=routes),
            patch.object(
                service, "verify_dns_path", side_effect=lambda *a: probes.append(at()) or False
            ),
            patch.object(sv, "schedule_update", return_value=(None, "", None)),
            patch.object(diag, "direct_alive", side_effect=alive),
            patch.object(lc, "missing_uplink", return_value=False),
            patch.object(service, "dns_state_ready", return_value=True),
            patch.object(time, "time", side_effect=lambda: clock[0]),
            patch.object(time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(service, "read_status", side_effect=read),
            patch.object(service, "cli", side_effect=cli),
            patch.object(cmp, "REQUEST", req),
            patch.object(cmp, "expire_queued"),
            patch.object(cmp, "discard_interrupted"),
            patch.object(cmp, "execute", side_effect=execute),
        ):
            t.run_loop(201 if case in ("flap", "wan") else 20, step)
        events = t.events[:-1]
        errors = [
            (i * 3, e.get("cause"), e["message"][:26])
            for i, e in enumerate(events)
            if e["state"] != "running"
        ]

        return (
            calls,
            renewals,
            [(i, c) for i, c, _ in errors if c in ("recovery_expired", "forwarding_failure")],
            probes,
            cmpcalls,
            events,
        )


class Combined(unittest.TestCase):
    def test_r01_churn_both_guard_modes(self):
        for guarded in (False, True):
            calls, renewals, actions, _, _, events = replay("flap", guarded)
            self.assertTrue(0 < len(calls) <= 9)
            self.assertTrue(
                all(b - a >= min(120, 12 * 2**i) for i, (a, b) in enumerate(zip(calls, calls[1:])))
            )
            self.assertTrue(0 < len(actions) <= 2, actions)
            self.assertLessEqual(actions[0][0], 90)
            self.assertTrue(any(e.get("recovering") for e in events[1:21]))
            self.assertFalse([x for x in renewals if x > 0])

    def test_r06_wan_failure_veto(self):
        self.assertFalse(replay("wan", True)[2])

    def test_r08_renewals_and_d09_independent_dns(self):
        for case in ("healthy", "dns"):
            _, renewals, actions, probes, _, events = replay(case, True)
            self.assertFalse(actions)
            self.assertTrue(all(e["state"] == "running" for e in events))
            self.assertEqual(renewals, list(range(0, 60, 3)))
            if case == "dns":
                self.assertLessEqual(probes[0], 15)
                self.assertTrue(events[0]["line_wait"])

    def test_c01_degraded_dns_flaps_queued_comparison_refresh_and_stop(self):
        calls, renewals, actions, probes, comparisons, events = replay("combined", True)
        self.assertTrue(probes)
        self.assertFalse(comparisons or actions)
        self.assertTrue(calls and max(calls) < 24)
        self.assertFalse([t for t in renewals if t > 0])
        self.assertEqual(events[-1]["state"], "disabled")
