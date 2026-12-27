"""Offline supervisor scenarios. No client process, socket or real namespace."""

import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_endpoints as et
import endpoint_auto as auto
import endpoint_control as e
import service
from warp_cli import TunnelStatus

PRIMARY = "162.159.197.2:443"
ALT = "162.159.197.1:443"
PORT = "162.159.197.2:8443"


def row(addr, ms=15, failed=0):
    return dict(address=addr, median_ms=ms, failed=failed, attempts=3)


class Automatic(unittest.TestCase):
    def setUp(self):
        t = self.t = et.Endpoints()
        t.setUp()
        self.addCleanup(t.doCleanups)
        self.s = t.svc
        self.main = t.main
        self.main["enabled"] = "1"
        self.s.plane.protocol = "MASQUE"
        self.s.plane.connect.return_value = TunnelStatus.CONNECTED
        self.s.recovery_started = self.s.verified_exit = None
        self.s.reconnect = SimpleNamespace(control_path=None)
        self.manager = e.Manager()
        (e.ROOT / "settings.json").write_text("{}")
        self.cache()
        e.INPUT.write_text(json.dumps(dict(mode="auto", recovery=True)))
        t.save_input()
        self.now = 1000
        self.jobs = []
        self.status = "Connecting"

        def fake_cli(*args, **kwargs):
            ret = t.cli(*args, **kwargs)
            ret.stdout = {
                "status": "Status update: " + self.status,
                "settings": "WARP tunnel protocol: MASQUE",
                "vnet": "Currently selected: " + self.main["vnet_usa"],
            }.get(args[0], "")
            return ret

        for p in (
            patch.object(auto.mplane, "cli", side_effect=fake_cli),
            patch.object(auto.line_coordinator, "command", return_value=SimpleNamespace(returncode=0, stdout="[{}]")),
            patch.object(e, "read_config", side_effect=lambda **kw: {"main": self.main}),
            patch.object(auto.time, "monotonic", side_effect=lambda: self.now),
            patch.object(auto, "threading", SimpleNamespace(Thread=self.thread)),
            patch.object(auto.mplane, "net", side_effect=AssertionError("no network")),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.assertFalse(self.tick())  # acknowledge without disconnect
        self.assertFalse(t.calls)

    def cache(self, *entries):
        e.CACHE.write_text(
            json.dumps(dict(entries=entries or [PRIMARY], source="official_client_cached_config"))
        )

    def thread(self, *, target, args, daemon):
        self.assertIs(target, auto.measure_async)
        self.assertTrue(daemon)
        return SimpleNamespace(start=lambda: self.jobs.append(args))

    def tick(self):
        return self.manager.tick(self.s, self.main)

    def complete(self, rows=None):
        self.jobs[-1][0].set_result(dict(transport="tls", rows=rows or [row(PRIMARY, 4), row(ALT)]))

    def outage(self, seconds=31):
        self.s.recovery_started = self.now - seconds
        self.s.compiled = None
        self.assertFalse(self.tick())
        self.complete()

    def test_auto_ranking_retains_the_original_measurement_context(self):
        self.s.runtime_id = "line"
        self.tick()
        self.complete()
        self.tick()
        result = e.info()["automatic"]
        self.assertEqual(result["state"], "ready")
        self.assertEqual(result["runtime_id"], "line")
        self.assertEqual(result["endpoint_generation"], e.generation())
        self.assertEqual(result["candidate_entries"], [PRIMARY])

    def test_monitor_in_default_mode_without_switching(self):
        e.CONFIG.write_text("{}")
        self.s.connected_since = 0
        with patch.object(self.manager.monitor, "tick") as tick:
            self.tick()
            tick.assert_called_once()
            e.CONFIG.write_text('{"hours":0}')
            self.tick()
            tick.assert_called_once()
            self.assertFalse(self.jobs)
            self.assertFalse(self.t.calls)

    def test_summary_follows_observation_not_pending_request(self):
        self.assertEqual(e.summary(), dict(smart=True, address=""))
        self.t.config("manual", PORT, "pending")
        self.assertEqual(e.summary(), dict(smart=False, address=""))
        with patch.object(e, "override", return_value=PORT):
            self.assertEqual(e.summary(), dict(smart=False, address=PORT))
        with patch.object(e, "override", side_effect=ValueError):
            self.assertIsNone(e.summary())

    def test_udp_only_official_endpoint_last_resort(self):
        udp = "162.159.197.2:500"
        self.cache(udp, "162.159.197.2:9999")
        self.tick()
        self.jobs[-1][0].set_result(dict(transport="tls", rows=[]))
        self.assertFalse(self.tick())
        self.assertEqual(e.info()["automatic"]["fallback"], [udp])
        self.assertFalse(self.t.calls)
        self.now += 40
        self.s.recovery_started = self.now - 31
        self.s.compiled = None
        self.assertFalse(self.tick())
        self.jobs[-1][0].set_result(dict(transport="tls", rows=[]))
        self.assertTrue(self.tick())
        self.assertEqual(e.override(), udp)
        self.s.plane.probe.assert_called_once_with(strict=True, timeout=5)

    def test_failed_unmeasured_port_rolls_back_and_cools(self):
        udp = "162.159.197.2:4500"
        self.cache(udp)
        self.s.compiled = None
        self.s.recovery_started = self.now - 31
        self.assertFalse(self.tick())
        self.jobs[-1][0].set_result(dict(transport="tls", rows=[]))
        self.s.plane.probe.return_value = "1.1.1.1"
        self.assertTrue(self.tick())
        self.assertEqual(e.override(), "")
        self.assertIn(udp, self.manager.selector.cooling)
        self.assertEqual(e.read(e.APPLIED)["phase"], "restored")

    def test_verified_probe_candidates_precede_udp_reserve(self):
        self.cache(PRIMARY, "162.159.197.2:8095")
        self.outage()
        self.assertTrue(self.tick())
        self.assertEqual(e.override(), ALT)

    def test_default_and_staged(self):
        self.assertFalse(e.validate({})["recovery"])
        for mode in ("manual", "preserve"):
            with self.assertRaises(ValueError):
                e.validate(dict(mode=mode, address=PRIMARY, recovery=True))
        e.APPLIED.unlink()
        e.stage_restored_locked()
        self.assertTrue(e.settings()["staged"])
        self.assertFalse(e.settings()["recovery"])

    def test_sync_and_error_retry_preserve_last_good(self):
        (e.ROOT / "conf.json").write_text(
            json.dumps(dict(tunnel_key_data={"tunnel_type": "masque"}, endpoints=[{"v4": PORT}]))
        )
        self.manager.poll()
        self.assertEqual(auto.pool(), ([PORT], ["162.159.197.1:8443"]))
        (e.ROOT / "conf.json").write_text("{}")
        with patch.object(e.time, "time", return_value=e.read(e.STATE)["checked_at"] + 86401):
            self.now += 31
            self.manager.poll()
            self.assertEqual(e.read(e.STATE)["state"], "error")
            self.assertEqual(auto.pool()[0], [PORT])
        with (
            patch.object(e.time, "time", return_value=e.read(e.STATE)["checked_at"] + 301),
            patch.object(e, "refresh") as refresh,
        ):
            self.now += 31
            self.manager.poll()
            refresh.assert_called_once()
        self.assertFalse(self.t.calls)

    def test_supplements_only_for_matching_source(self):
        self.cache("162.159.198.2:443", "[2606:4700:102::2]:443")
        self.assertEqual(auto.pool(), (["162.159.198.2:443"], []))
        self.cache(ALT, PRIMARY, PRIMARY)
        self.assertEqual(auto.pool(), ([ALT, PRIMARY], []))
        e.CACHE.write_text(json.dumps({"entries": [PRIMARY]}))
        self.assertEqual(auto.pool(), ([], []))

    def test_tls_prefilter_does_not_claim_quic(self):
        self.cache(PRIMARY, "162.159.197.2:500")
        with (
            patch.object(
                auto.quality, "command", return_value=SimpleNamespace(stdout="Features: HTTP2")
            ),
            patch.object(auto.quality, "tcp_handshake", return_value=15) as tcp,
        ):
            result = auto.survey([PRIMARY, "162.159.197.2:500", ALT])
            self.assertEqual(result["transport"], "tls")
            self.assertEqual(tcp.call_count, 6)
            self.assertEqual(len(result["rows"]), 2)
            with self.assertRaises(ValueError):
                auto.survey([PORT])

    def test_http3_first_then_fallback(self):
        with (
            patch.object(
                auto.quality, "command", return_value=SimpleNamespace(stdout="Features: HTTP3")
            ),
            patch.object(auto.quality, "quic_handshake", return_value=12) as quic,
            patch.object(auto.quality, "tcp_handshake", return_value=9) as tcp,
        ):
            self.assertEqual(auto.survey([PRIMARY, ALT])["transport"], "quic")
            tcp.assert_not_called()
            quic.return_value = None
            self.assertEqual(auto.survey([PRIMARY, ALT])["transport"], "tls")

    def test_rank_success_before_latency_and_validate_targets(self):
        data = dict(transport="tls", rows=[row(PRIMARY, 1, 1), row(ALT, 22), row(PORT, None, 3)])
        self.assertEqual(
            [r["address"] for r in auto.rank(data, [PRIMARY, ALT, PORT], "", {})], [ALT, PRIMARY]
        )
        with self.assertRaises(ValueError):
            auto.rank(data, [PRIMARY, PORT], "", {})

    def test_stable_never_switch_and_refresh_every_half_hour(self):
        self.tick()
        self.complete()
        self.tick()
        self.now += 1799
        self.tick()
        self.assertEqual(len(self.jobs), 1)
        self.now += 1
        self.tick()
        self.assertEqual(len(self.jobs), 2)
        self.assertFalse(self.t.calls)
        self.s.suspend_capture.assert_not_called()

    def test_fresh_failure_sample_debounce_and_success(self):
        self.tick()
        self.complete()
        self.tick()
        self.now += 10
        self.outage(1)
        self.assertEqual(len(self.jobs), 2)
        self.assertFalse(self.tick())
        self.now += 29
        self.assertTrue(self.tick())
        self.assertEqual(e.override(), ALT)
        self.s.plane.probe.assert_called_once_with(strict=True, timeout=5)
        self.assertTrue(self.s.plane.connect.call_args.kwargs["keep_selection"])
        self.assertFalse(e.TRANSACTION.exists())
        self.assertTrue(e.read(e.APPLIED)["exit_verified"])
        self.assertNotEqual(e.generation(), e.settings()["revision"])
        self.assertFalse(self.tick())

    def test_verified_session_without_explicit_ip(self):
        self.main["expected_usa"] = ""
        self.outage()
        self.assertFalse(self.tick())
        self.s.verified_exit = (self.s.plane, self.main["vnet_usa"], "8.8.8.8")
        self.assertTrue(self.tick())
        self.assertEqual(e.read(e.APPLIED)["baseline_source"], "verified_session")

    def test_unconfirmed_or_recovered_client_never_disconnected(self):
        self.outage()
        for self.status in ("Unknown", "Connected", "Disconnecting"):
            self.assertFalse(self.tick())
        self.assertNotIn(("disconnect",), self.t.calls)
        self.s.suspend_capture.assert_not_called()

    def test_measurement_cannot_outlive_context(self):
        self.outage()
        self.main["apply_nonce"] = "another"
        self.assertFalse(self.tick())
        self.assertEqual(len(self.jobs), 2)
        self.complete()
        self.cache(PORT)
        self.assertFalse(self.tick())
        self.assertEqual(len(self.jobs), 3)
        self.assertFalse(self.t.calls)

    def test_disabled_worker_wireguard_or_busy_do_nothing(self):
        for obj, attr, value in [
            (self.s, "backend", "worker"),
            (self.s.plane, "protocol", "WireGuard"),
            (self.s, "update_job", True),
            (self.manager, "comparing", True),
        ]:
            with patch.object(obj, attr, value):
                self.assertFalse(self.tick())
        self.main["enabled"] = "0"
        self.assertFalse(self.tick())
        self.assertFalse(self.jobs)
        self.assertFalse(self.t.calls)

    def test_unconfirmed_withdrawal_never_mutates(self):
        self.outage()
        self.s.suspend_capture.return_value = False
        self.assertFalse(self.tick())
        self.assertNotIn(("disconnect",), self.t.calls)
        self.assertFalse(e.TRANSACTION.exists())

    def test_failed_target_restores_settings_and_cools_down(self):
        self.outage()
        self.s.plane.probe.return_value = "1.1.1.1"
        self.assertTrue(self.tick())
        self.assertEqual(e.override(), "")
        record = e.read(e.APPLIED)
        self.assertEqual(record["phase"], "restored")
        self.assertFalse(record["exit_verified"])
        self.assertFalse(record["connected"])
        self.assertFalse(e.TRANSACTION.exists())
        self.assertIn(ALT, self.manager.selector.cooling)
        self.tick()
        self.complete()
        self.assertFalse(self.tick())
        self.assertEqual(self.s.plane.connect.call_count, 1)

    def test_restore_unknown_latches_block(self):
        self.outage()
        self.s.plane.connect.side_effect = TimeoutError()
        with patch.object(e, "set_override", side_effect=[None, RuntimeError()]):
            with self.assertRaises(e.RecoveryBlocked):
                self.tick()
        self.assertTrue(e.classify_recovery(self.main)["startup_pause"])
        with self.assertRaises(e.RecoveryBlocked):
            self.tick()

    def test_external_change_and_broken_control_path(self):
        self.outage()
        (e.ROOT / "settings.json").write_text(json.dumps(dict(override_warp_endpoint=PORT)))
        self.assertFalse(self.tick())
        self.assertFalse(self.t.calls)
        (e.ROOT / "settings.json").write_text("{}")
        self.s.reconnect.control_path = "failed"
        self.assertFalse(self.tick())
        self.assertFalse(self.t.calls)

    def test_bad_worker_result_does_not_interrupt_service(self):
        self.tick()
        self.complete([row(PORT)])
        self.assertFalse(self.tick())
        self.assertEqual(e.info()["automatic"]["state"], "error")
        self.assertFalse(self.t.calls)

    def test_probe_spanning_outage_is_discarded(self):
        self.tick()
        self.now += 40
        self.s.compiled = None
        self.s.recovery_started = self.now - 31
        self.complete()
        self.assertFalse(self.tick())
        self.assertEqual(len(self.jobs), 2)
        self.assertFalse(self.t.calls)
        self.complete()
        self.assertTrue(self.tick())

    def test_automatic_trial_does_not_authorize_changed_exit_during_capture(self):
        self.main["expected_usa"] = ""
        vnet = self.main["vnet_usa"]
        self.s.verified_exit = (self.s.plane, vnet, "8.8.8.8")
        self.outage()
        self.assertTrue(self.tick())
        svc = service.Service()
        svc.plane = self.s.plane
        svc.plane.probe.return_value = "1.1.1.1"
        svc.endpoint_proof = self.s.endpoint_proof
        svc.egress_guard = Mock(selectors=())
        svc.ipv6_guard = Mock()
        svc._remove_ipv6_routes = Mock(return_value=True)
        with patch.object(
            service, "command", return_value=SimpleNamespace(returncode=0)
        ) as command:
            with self.assertRaisesRegex(ValueError, "实际公网出口"):
                svc.apply({"main": self.main}, dict(nft="", exit="usa", vnet=vnet))
            self.assertEqual(command.call_count, 2)
            svc.plane.probe.assert_called_with(strict=True)

    def test_missing_intent_storage_blocks_before_disconnect(self):
        self.outage()
        with patch.object(e, "durable", side_effect=OSError("full")):
            with self.assertRaises(e.RecoveryBlocked):
                self.tick()
        self.assertNotIn(("disconnect",), self.t.calls)
        self.assertTrue(self.manager.process_block)

    def test_outdated_settings_before_mutation_do_not_disconnect(self):
        self.outage()
        with patch.object(e, "read_config", return_value={"main": dict(self.main, enabled="0")}):
            self.assertFalse(self.tick())
        self.assertNotIn(("disconnect",), self.t.calls)

    def test_bad_address_retires_then_reenters(self):
        for _ in range(3):
            self.tick()
            self.complete([row(ALT, None, 3), row(PRIMARY)])
            self.assertFalse(self.tick())
            self.now += auto.INTERVAL
        self.assertIn(ALT, self.manager.selector.cooling)
        self.tick()
        self.complete()
        self.tick()
        self.assertIn(ALT, self.manager.selector.cooling)
        self.now += 6 * 3600
        self.tick()
        self.complete()
        self.tick()
        self.assertNotIn(ALT, self.manager.selector.cooling)
        self.assertFalse(self.t.calls)

    def test_fixed_manual_choice_disables_automation(self):
        self.outage()
        self.t.config("manual", PORT, "manual-choice")
        self.assertFalse(self.tick())
        self.assertFalse(e.settings()["recovery"])
        self.assertFalse(self.t.calls)
        self.assertFalse(e.TRANSACTION.exists())

    def test_isolated_worker_and_lock(self):
        future = auto.Future()
        data = dict(transport="tls", rows=[row(PRIMARY)])
        with patch.object(
            auto.mplane, "net", return_value=SimpleNamespace(stdout=json.dumps(data))
        ) as net:
            auto.measure_async(future, [PRIMARY])
            self.assertEqual(data, future.result())
            self.assertEqual(net.call_args.args[0][-1], "--survey")
            with (e.RUN / "endpoint-quality.lock").open("a") as lock:
                auto.fcntl.flock(lock, auto.fcntl.LOCK_EX)
                another = auto.Future()
                auto.measure_async(another, [PRIMARY])
                self.assertIsInstance(another.exception(), BlockingIOError)
            net.assert_called_once()

    def test_smart_can_be_saved_offline_but_never_mutates_without_support(self):
        self.tick()
        self.assertEqual(e.info()["automatic"]["state"], "measuring")
        import test_request_binding as requests

        with patch.object(e, "capability", return_value={"supported": False}):
            token = requests.put_entry(e.INPUT, "b" * 32, {"mode": "auto", "recovery": True})
            self.assertTrue(e.save(token)["saved"])
            self.assertEqual(e.info()["automatic"], {})
            self.assertFalse(self.tick())
            self.outage()
            self.assertFalse(self.tick())
            self.assertFalse(self.t.calls)
