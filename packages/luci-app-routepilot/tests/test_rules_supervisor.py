"""Exercise the real supervisor loop with local fakes; no router or network calls."""

import contextlib
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "root/usr/lib/routepilot"))
import supervisor as m
import service as routing_service
import egress_guard as guard
import endpoint_control as e
import rules_schedule as rs
import rules_update as ru
import worker_backend as w
from public_errors import ControlError
from warp_cli import UnknownTunnelStatus


class SupervisorRulesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.run = self.root / "run"
        self.rules = self.root / "rules"
        self.run.mkdir()
        self.rules.mkdir()
        (self.rules / "china.txt").write_text("1.0.1.0/24\n")
        self.cfg = {
            "main": {
                "enabled": "1",
                "backend": "masque",
                "scope": "devices",
                "warp_protocol": "auto",
                "apply_nonce": "n",
                "update_hours": "168",
            },
            "policies": [],
        }
        self.compiled = {
            "dns": {},
            "devices": [],
            "exit": "usa",
            "scope": "devices",
            "vnet": "fixture",
        }
        self.svc = SimpleNamespace(
            backend="masque",
            update_job=None,
            recovery_started=None,
            worker_failed_nonce=None,
            plane=SimpleNamespace(
                owned=False, protocol_preference="auto", protocol="MASQUE", start=Mock()
            ),
            compiled=None,
            exit_ip="1.0.1.1",
            runtime_id="fixture",
            health=Mock(),
            egress_guard=Mock(state="off", selectors=()),
            confirm_egress_ready=Mock(),
        )
        self.svc.stop = Mock(return_value={"direct": True, "legacy": ""})
        self.svc.apply = Mock(side_effect=lambda cfg, c: setattr(self.svc, "compiled", c))
        self.events = []

    @contextlib.contextmanager
    def fresh_rules(self, fetch, waiting=None):
        (self.rules / "china.txt").unlink()
        self.cfg["main"].update(
            scope="lan",
            lan_mode="bypass_cn",
            lan_interface="br-lan",
            lan_networks=[dict(interface="br-lan", network="192.168.50.0/24")],
            exit="11111111-1111-4111-8111-111111111111",
            china_url="https://example.invalid/china",
            gfw_url="https://example.invalid/gfw",
            china_domains_url="https://example.invalid/china-domains",
        )
        self.svc.plane.connect = Mock()
        with (
            patch.object(m, "RULES", self.rules),
            patch.object(ru, "RULES", self.rules),
            patch.object(ru, "RUN", self.run),
            patch.object(ru, "read_config", return_value=self.cfg),
            patch.object(ru, "net", side_effect=fetch),
            patch.object(m, "preflight", return_value=waiting or {}),
        ):
            yield

    def test_fresh_lan_starts_with_required_list_and_recovers_optional_source_later(self):
        urls = []
        available = False

        def fetch(args):
            url = args[-1]
            urls.append(url)
            if url.endswith("/china"):
                return SimpleNamespace(stdout="1.0.1.0/24\n")
            if url.endswith("/gfw") and not available:
                raise RuntimeError("fixture optional source unavailable")
            return SimpleNamespace(stdout="fixture.example\n")

        with self.fresh_rules(fetch):
            m.apply_running_configuration(self.cfg, self.svc, None)
            self.assertEqual(urls, [self.cfg["main"]["china_url"]])
            self.svc.apply.assert_called_once()
            self.assertIn("1.0.1.0/24", self.svc.compiled["nft"])
            with ru.rule_snapshot() as snapshot:
                first = snapshot
                self.assertEqual((snapshot / "china.txt").read_text(), "1.0.1.0/24\n")
                self.assertFalse((snapshot / "gfw.txt").exists())
            update = json.loads((self.run / "update.json").read_text())
            self.assertEqual(update["state"], "partial")
            self.assertEqual(update["last_success_at"], 0)
            self.assertTrue(rs.Schedule(self.rules, self.run).due(self.cfg["main"]))

            with self.assertRaisesRegex(RuntimeError, "fixture optional source unavailable"):
                ru.update_rules()
            with ru.rule_snapshot() as snapshot:
                self.assertEqual(snapshot, first)
            failure = json.loads((self.run / "update.json").read_text())
            self.assertIn("保留已保存的规则", failure["phase"])
            self.assertEqual(failure["last_success_at"], 0)

            available = True
            ru.update_rules()
            with ru.rule_snapshot() as snapshot:
                self.assertNotEqual(snapshot, first)
                self.assertTrue((snapshot / "china_domains.txt").exists())
                self.assertTrue((snapshot / "gfw.txt").exists())
            self.assertEqual(json.loads((self.run / "update.json").read_text())["state"], "success")

    def test_fresh_required_source_failure_reports_no_saved_rules_and_never_applies(self):
        with self.fresh_rules(Mock(side_effect=OSError("fixture offline"))):
            self.run_loop(
                iterations=1,
                lans=[dict(name="br-lan", network="192.168.50.0/24", up=True)],
            )
        self.svc.apply.assert_not_called()
        errors = [event["message"] for event in self.events if event["state"] == "error"]
        self.assertEqual(len(errors), 1)
        self.assertRegex(errors[0], "当前分流所需规则未就绪.*中国 IP")
        self.assertFalse((self.rules / "current").exists())
        report = json.loads((self.run / "update.json").read_text())
        self.assertEqual(report["state"], "failed")
        self.assertEqual(report["last_success_at"], 0)
        self.assertIn("当前没有已保存的规则", report["phase"])

    def test_comment_only_china_list_bootstraps_once_and_skips_download_when_unchanged(self):
        fetch = Mock(return_value=SimpleNamespace(stdout="1.0.1.0/24\n"))
        with self.fresh_rules(fetch):
            (self.rules / "china.txt").write_text("# no entries\n")
            previous, _, _, _ = m.apply_running_configuration(self.cfg, self.svc, None)
            m.apply_running_configuration(self.cfg, self.svc, previous)
            fetch.assert_called_once()
            self.svc.apply.assert_called_once()
            self.assertIn("1.0.1.0/24", self.svc.compiled["nft"])

    def test_invalid_china_cidr_is_rejected_without_starting_download(self):
        fetch = Mock()
        with self.fresh_rules(fetch):
            (self.rules / "china.txt").write_text("not a cidr\n")
            with self.assertRaisesRegex(ValueError, "Invalid IPv4 CIDR"):
                m.apply_running_configuration(self.cfg, self.svc, None)
        fetch.assert_not_called()
        self.svc.apply.assert_not_called()

    def test_startup_fetch_stops_if_user_changes_settings_during_exit_connection(self):
        fetch = Mock()
        with self.fresh_rules(fetch):
            updated = {**self.cfg, "main": {**self.cfg["main"], "apply_nonce": "changed"}}
            with patch.object(ru, "read_config", return_value=updated):
                with self.assertRaisesRegex(ControlError, "分流设置已变化"):
                    m.apply_running_configuration(self.cfg, self.svc, None)
        fetch.assert_not_called()
        self.svc.apply.assert_not_called()
        self.assertFalse((self.rules / "current").exists())

    def test_startup_fetch_ignores_unconfirmed_device_rule_modes(self):
        def fetch(args):
            self.assertTrue(args[-1].endswith("/china"))
            return SimpleNamespace(stdout="1.0.1.0/24\n")

        waiting = {"offline": {"name": "Offline", "reason": "lease_missing"}}
        with self.fresh_rules(fetch, waiting):
            self.cfg["main"]["scope"] = "devices"
            self.cfg["policies"] = [
                dict(id="online", enabled="1", mac="02:00:00:00:00:01", ip="192.168.50.8"),
                dict(id="offline", enabled="1", mac="02:00:00:00:00:02", ip="192.168.50.9", mode="gfw"),
            ]
            _, outstanding, _, _ = m.apply_running_configuration(self.cfg, self.svc, None)
        self.assertEqual(outstanding, waiting)
        self.assertEqual([dev["id"] for dev in self.svc.compiled["devices"]], ["online"])

    def run_loop(
        self,
        iterations=3,
        on_tick=None,
        *,
        preflight=None,
        compiler=None,
        lans=(),
        reader=None,
        interfaces=None,
    ):
        manager = SimpleNamespace(
            poll=Mock(),
            recover_requested=Mock(return_value=False),
            pause_reason=Mock(return_value=""),
            tick=Mock(return_value=False),
        )
        count = [0]

        def sleep(_):
            count[0] += 1
            if on_tick is not None:
                on_tick(count[0])
            if count[0] >= iterations:
                m.STOP = True

        with contextlib.ExitStack() as stack:
            # WAN availability is checked even in shadow mode. Isolate the ip-route query
            # from the mock used for launching maintenance processes.
            import line_coordinator
            import diagnostics
            if not isinstance(diagnostics.direct_alive, Mock):
                stack.enter_context(patch.object(diagnostics, "direct_alive", return_value=True))
            if not isinstance(line_coordinator.command, Mock):
                stack.enter_context(patch.object(line_coordinator, "command",
                    return_value=SimpleNamespace(returncode=0, stdout="[{}]")))
            # Unless the test models a worker explicitly, keep downloads in the fake service.
            if not isinstance(m.subprocess.Popen, Mock):
                job = Mock()
                job.poll.return_value = None
                stack.enter_context(patch.object(m.subprocess, "Popen", return_value=job))
            for obj, key, value in [
                (m, "RUN", self.run),
                (routing_service, "RUN", self.run),
                (m, "RULES", self.rules),
                (m.sys, "argv", ["routepilot", "run"]),
                (m, "STOP", False),
                (m, "Service", Mock(return_value=self.svc)),
                (m, "read_config", reader or Mock(return_value=self.cfg)),
                (m, "boot_config", Mock(return_value=self.cfg)),
                (m, "lan_interfaces", interfaces or Mock(return_value=list(lans))),
                (m, "selected_lans", Mock(return_value=[lan["name"] for lan in lans])),
                (m, "preflight", preflight or Mock(return_value={})),
                (
                    m,
                    "compile_config",
                    compiler or Mock(side_effect=lambda *a: dict(self.compiled, dns={})),
                ),
                (m, "rule_snapshot", Mock(side_effect=lambda: contextlib.nullcontext(self.rules))),
                (
                    m,
                    "output",
                    Mock(
                        side_effect=lambda state, message, *a, **kw: self.events.append(
                            dict(state=state, message=message, **kw)
                        )
                    ),
                ),
                (m.signal, "signal", Mock()),
                (m.time, "sleep", Mock(side_effect=sleep)),
                (e, "Manager", Mock(return_value=manager)),
                (e, "stage_restored_preferences", Mock()),
            ]:
                stack.enter_context(patch.object(obj, key, value))
            m.run(wait=m.time.sleep)

    def use_worker(self):
        self.cfg["main"]["backend"] = self.svc.backend = "worker"
        self.svc.plane = SimpleNamespace(start=Mock(), running=True, node=None)
        self.svc.suspend_capture = Mock(return_value=True)
        schedule = rs.Schedule(self.rules, self.run)
        schedule.start(self.cfg["main"], "fixture")
        schedule.finish(self.cfg["main"], True)

    def test_running_service_checks_connectivity_without_luci_and_survives_spawn_failure(self):
        check = Mock()
        check.tick.side_effect = OSError("synthetic child launch failure")
        with patch.object(m, "AutomaticCheck", return_value=check):
            self.run_loop(2)
        self.assertEqual(check.tick.call_count, 2)
        self.assertEqual(
            [event["state"] for event in self.events], ["running", "running", "stopped"]
        )

    def test_automatic_connectivity_waits_while_protection_blocks(self):
        check = Mock()
        self.svc.confirm_egress_ready.return_value = False
        with patch.object(m, "AutomaticCheck", return_value=check):
            self.run_loop(2)
        check.tick.assert_not_called()

    def test_worker_retries_config_read_timeout_without_reusing_stale_nonce(self):
        self.use_worker()
        error = subprocess.TimeoutExpired(["ubus"], 30)
        reader = Mock(side_effect=[self.cfg, error, error, self.cfg])
        with patch.object(w, "mark_failed") as mark, patch.object(w, "check_retry"):
            self.run_loop(4, reader=reader)
        mark.assert_not_called()
        self.assertEqual(self.svc.suspend_capture.call_count, 2)
        self.assertEqual(
            self.svc.stop.call_count, 2, "only startup and shutdown should stop the core"
        )
        self.assertEqual(self.svc.apply.call_count, 2)
        self.assertEqual(
            [e["state"] for e in self.events], ["running", "error", "error", "running", "stopped"]
        )
        self.assertEqual([e["attempted_nonce"] for e in self.events[1:3]], ["", ""])
        self.assertTrue(all("无法读取 imOK 配置" in e["message"] for e in self.events[1:3]))

    def test_worker_retries_lan_and_offload_prechecks_without_latching(self):
        self.use_worker()
        lans = [dict(name="br-lan", up=True, network="10.77.50.0/24")]
        interfaces = Mock(side_effect=[lans, [], lans])
        self.svc.egress_guard.require_supported.side_effect = [
            None,
            ValueError("流量卸载冲突"),
            None,
            None,
        ]
        with patch.object(w, "mark_failed") as mark, patch.object(w, "check_retry"):
            self.run_loop(4, lans=lans, interfaces=interfaces)
        mark.assert_not_called()
        self.assertEqual(self.svc.suspend_capture.call_count, 2)
        self.assertEqual(self.svc.stop.call_count, 2)
        self.assertEqual(self.svc.apply.call_count, 2)
        self.assertEqual(
            [e["state"] for e in self.events], ["running", "error", "error", "running", "stopped"]
        )
        self.assertIn("流量卸载冲突", self.events[1]["message"])
        self.assertIn("所选 LAN 接口缺失", self.events[2]["message"])

    def test_worker_line_failure_latches_only_its_attempt(self):
        self.use_worker()
        self.svc.health.side_effect = [w.WorkerLineFailure("备用线路连续两次联网检查失败"), None]

        def stop(**_):
            self.svc.compiled = None
            return {"direct": True, "legacy": ""}

        self.svc.stop.side_effect = stop
        with patch.object(w, "mark_failed") as mark, patch.object(w, "check_retry") as retry:
            self.run_loop(
                3, lambda tick: self.cfg["main"].update(apply_nonce="new") if tick == 2 else None
            )
        mark.assert_called_once_with("n")
        self.svc.suspend_capture.assert_not_called()
        self.assertEqual(self.svc.plane.start.call_count, 2)
        self.assertEqual([call.args[0] for call in retry.call_args_list], ["n", "new"])
        self.assertEqual(
            [e["state"] for e in self.events], ["error", "error", "running", "stopped"]
        )
        self.assertIn("重新检测", self.events[1]["message"])

    def test_worker_rejects_preflight_without_latching(self):
        self.use_worker()
        with patch.object(w, "mark_failed") as mark, patch.object(w, "check_retry"):
            self.run_loop(1, preflight=Mock(side_effect=ValueError("策略校验失败")))
        mark.assert_not_called()
        self.svc.suspend_capture.assert_not_called()
        self.assertEqual(self.svc.stop.call_count, 3)
        self.assertEqual(self.events[0]["state"], "error")
        self.assertEqual(self.events[0]["fallback"], "direct")

    def test_worker_retries_start_failure_without_latching(self):
        self.use_worker()
        self.svc.plane.start.side_effect = [w.WorkerStartupFailure("备用核心启动失败"), None]
        with patch.object(w, "mark_failed") as mark, patch.object(w, "check_retry"):
            self.run_loop(2)
        mark.assert_not_called()
        self.svc.suspend_capture.assert_not_called()
        self.assertEqual(self.svc.stop.call_count, 3)
        self.assertEqual(self.svc.plane.start.call_count, 2)
        self.assertEqual([event["state"] for event in self.events], ["error", "running", "stopped"])
        self.assertEqual(self.events[0]["fallback"], "direct")

    def test_worker_start_failure_latches_after_one_retry(self):
        self.use_worker()
        self.svc.plane.start.side_effect = w.WorkerStartupFailure("备用核心启动失败")
        with patch.object(w, "mark_failed") as mark, patch.object(w, "check_retry"):
            self.run_loop(3)
        mark.assert_called_once_with("n")
        self.assertEqual(self.svc.plane.start.call_count, 2)
        self.assertEqual(
            [event["state"] for event in self.events], ["error", "error", "error", "stopped"]
        )

    def test_worker_nft_failure_keeps_core_after_verified_withdrawal(self):
        self.use_worker()
        self.svc.apply.side_effect = [
            routing_service.CaptureUnavailable("nft 写入失败", withdrawn=True),
            None,
        ]

        def resume(_):
            self.svc.apply.side_effect = lambda cfg, compiled: setattr(
                self.svc, "compiled", compiled
            )

        with patch.object(w, "mark_failed") as mark, patch.object(w, "check_retry"):
            self.run_loop(2, resume)
        mark.assert_not_called()
        self.svc.suspend_capture.assert_not_called()
        self.assertEqual(self.svc.stop.call_count, 2)
        self.assertEqual([event["state"] for event in self.events], ["error", "running", "stopped"])

    def test_worker_unconfirmed_capture_cleanup_stops_core(self):
        self.use_worker()
        self.svc.apply.side_effect = routing_service.CaptureCleanupUnconfirmed()
        with patch.object(w, "mark_failed") as mark, patch.object(w, "check_retry"):
            self.run_loop(1)
        mark.assert_not_called()
        self.assertEqual(self.svc.stop.call_count, 3)
        self.assertIn("清理未确认", self.events[0]["message"])

    def test_worker_exit_probe_failure_stops_and_latches(self):
        self.use_worker()
        self.svc.apply.side_effect = w.WorkerLineFailure("备用线路未能通过出口检测")
        with patch.object(w, "mark_failed") as mark, patch.object(w, "check_retry"):
            self.run_loop(1)
        mark.assert_called_once_with("n")
        self.svc.suspend_capture.assert_not_called()
        self.assertEqual(self.svc.stop.call_count, 3)
        self.assertEqual(self.events[0]["state"], "error")
        self.assertEqual(self.events[0]["fallback"], "direct")

    def test_worker_core_exit_stops_and_latches(self):
        self.use_worker()
        self.svc.health.side_effect = w.WorkerLineFailure("备用核心已退出")
        with patch.object(w, "mark_failed") as mark, patch.object(w, "check_retry"):
            self.run_loop(1)
        mark.assert_called_once_with("n")
        self.svc.suspend_capture.assert_not_called()
        self.assertEqual(self.svc.stop.call_count, 3)
        self.assertEqual(self.events[0]["state"], "error")
        self.assertEqual(self.events[0]["fallback"], "direct")

    def test_worker_exit_during_capture_is_latched_before_another_start(self):
        self.use_worker()

        def exit_after_apply(tick):
            if tick == 1:
                self.svc.plane.running = False

        with patch.object(w, "mark_failed") as mark, patch.object(w, "check_retry"):
            self.run_loop(2, exit_after_apply)

        mark.assert_called_once_with("n")
        self.svc.plane.start.assert_called_once()
        self.assertEqual([row["state"] for row in self.events], ["running", "error", "stopped"])

    def replay_disconnect(self, result, *, confirmed=True, status=None, iterations=9):
        """Exercise the real supervisor + Service state machine without OS commands."""
        clock = [0]
        svc = self.svc = routing_service.Service()
        svc.egress_guard = Mock(selectors=(), state="off")
        svc.ipv6_guard = Mock(active=False)
        svc.dns = Mock()
        svc.plane = Mock(owned=True, protocol="MASQUE", protocol_preference="auto",
                         client_process=None, bootstrap_resolv_active=False)
        svc.plane.ensure_control_firewall.return_value = "repaired"
        svc.stop = Mock(return_value={"direct": True, "legacy": ""})
        svc.withdraw = Mock(return_value=confirmed)
        svc.apply = Mock(side_effect=lambda cfg, c: setattr(svc, "compiled", c))
        svc.check_capture = Mock()
        svc.confirm_egress_ready = Mock(return_value=True)
        self.cfg["main"].update(scope="lan", lan_mode="bypass_cn")
        self.compiled["scope"] = "lan"
        calls = []

        def cli(cmd, **options):
            if cmd == "status":
                state = status(clock[0]) if status else (
                    "Connected" if not clock[0] or len(calls) == 2 else "Disconnected"
                )
                return SimpleNamespace(stdout="Status update: " + state, returncode=0)
            self.assertEqual(cmd, "connect")
            calls.append(clock[0])
            if len(calls) == 1:
                if isinstance(result, Exception):
                    raise result
                return SimpleNamespace(returncode=result)
            return SimpleNamespace(returncode=0)

        def advance(tick):
            clock[0] = tick * 3

        with (
            patch.object(time, "monotonic", side_effect=lambda: 1000 + clock[0]),
            patch.object(routing_service, "cli", side_effect=cli),
        ):
            self.run_loop(iterations, advance,
                          lans=[dict(name="br-lan", network="192.168.50.0/24", up=True)])
        return calls

    def test_rejected_connect_retries_without_rebuilding(self):
        self.assertEqual(self.replay_disconnect(1), [3, 15])
        first = self.events[1]
        self.assertNotIn("已连接", first["message"])
        self.assertEqual(first["retry"]["reason"], "connect_failed")
        self.assertEqual(first["retry"]["seconds"], 12)
        self.assertEqual(self.events[5]["retry"]["attempts"], 2)
        self.assertEqual(self.events[6]["state"], "running")
        self.assertNotIn("retry", self.events[6])
        self.svc.plane.ensure_control_firewall.assert_not_called()

    def test_timeout_does_not_repeat_connect_while_handshake_is_pending(self):
        def status(t):
            if not t or t >= 27:
                return "Connected"
            return "Disconnected" if t in (3, 24) else "Connecting"

        calls = self.replay_disconnect(subprocess.TimeoutExpired("fixture", 5),
                                       status=status, iterations=11)
        self.assertEqual(calls, [3, 24])
        self.assertEqual(self.events[1]["retry"]["reason"], "connect_timeout")
        self.assertEqual(self.events[6]["retry"]["action"], "rebuild")
        self.assertEqual(self.events[6]["retry"]["seconds"], 60)
        self.assertEqual(self.events[6]["control_path"], "repaired")
        self.assertEqual(self.events[9]["state"], "running")
        self.svc.plane.ensure_control_firewall.assert_called()

    def test_continuous_handshake_only_rebuilds_after_withdrawal_deadline(self):
        calls = self.replay_disconnect(1, status=lambda t: "Connecting" if t else "Connected",
                                       iterations=28)
        self.assertEqual(calls, [])
        self.assertEqual(self.events[25]["retry"]["seconds"], 3)
        self.assertEqual(self.events[26]["retry"]["seconds"], 0)
        self.assertEqual(self.events[27]["cause"], "recovery_expired")

    def test_unconfirmed_withdrawal_never_rewrites_control_rules(self):
        self.replay_disconnect(1, confirmed=False,
                               status=lambda t: "Connecting" if t else "Connected")
        self.svc.plane.ensure_control_firewall.assert_not_called()
        self.assertEqual(self.events[-2]["fallback"], "unknown")

    def test_repeated_failure_reports_actual_backoff(self):
        self.svc.plane.start.side_effect = RuntimeError("fixture")
        self.run_loop(5)
        retries = [e["retry"] for e in self.events[:-1]]
        self.assertEqual([r["attempts"] for r in retries], [1, 2, 3, 4, 5])
        self.assertEqual([r["seconds"] for r in retries], [3, 6, 12, 24, 24])
        self.assertEqual({r["reason"] for r in retries}, {"startup"})

    def test_main_tunnel_pending_withdraws_capture_without_stopping_client(self):
        self.svc.suspend_capture = Mock(return_value=True)
        self.svc.health.side_effect = m.TunnelPending("WARP 暂时中断")
        self.run_loop(1)
        self.svc.suspend_capture.assert_called_once_with()
        self.assertEqual(self.svc.stop.call_count, 2)
        self.assertEqual(self.events[0]["state"], "error")
        self.assertEqual(self.events[0]["fallback"], "direct")
        self.assertTrue(self.events[0]["recovering"])

    def test_startup_timeout_waits_for_existing_client_before_reapplying(self):
        self.svc.apply.side_effect = [
            m.TunnelPending(routing_service.TunnelStatus.CONNECTING),
            None,
        ]
        self.svc.suspend_capture = Mock(return_value=True)
        def recover():
            self.svc.recovery_started = None
            self.svc.compiled = dict(self.compiled)
        self.svc.tunnel_ready = Mock(side_effect=recover)
        self.run_loop(2)
        self.svc.tunnel_ready.assert_called_once()
        self.assertEqual(self.svc.stop.call_count, 2)  # startup and shutdown only
        self.assertEqual(self.events[0]["initial_status"], "connecting")
        self.assertEqual(self.events[1]["state"], "running")

    def test_memory_pressure_defers_background_work_and_resumes_after_recovery(self):
        sample = {"available_kib": 42 * 1024, "anon_kib": 500 * 1024}
        with patch.object(m, "WarpMemory") as memory, patch.object(m, "AutomaticCheck") as checks:
            memory.return_value.should_recover.return_value = False
            memory.return_value.sample.side_effect = [sample, dict(sample, available_kib=100 * 1024)]
            self.run_loop(2)
            checks.return_value.tick.assert_called_once()
            self.assertTrue(all(row["state"] == "running" for row in self.events[:2]))

    def test_opted_in_memory_recovery_rebuilds_through_existing_protected_cleanup(self):
        self.cfg["main"]["warp_memory_recovery"] = "1"
        sample = {"available_kib": 43 * 1024, "anon_kib": 504 * 1024}
        with patch.object(m, "WarpMemory") as monitor:
            monitor.return_value.sample.return_value = sample
            monitor.return_value.should_recover.side_effect = [True, False]
            self.run_loop(2)
            self.assertTrue(monitor.return_value.should_recover.call_args_list[0].args[0])
            self.assertEqual(self.events[0]["cause"], "memory_recovery")
            self.assertEqual(self.events[0]["warp_memory"], sample)
            self.assertEqual(self.events[1]["state"], "running")
            self.assertIn(unittest.mock.call(restore=False), self.svc.stop.call_args_list)

    def test_pressure_defers_auto_update_but_preserves_manual_request(self):
        schedule = Mock(data={})
        schedule.due.return_value = True
        with patch.object(m.subprocess, "Popen") as spawn:
            m.schedule_update(self.cfg, self.svc, schedule, "", "", None, low_memory=True)
            spawn.assert_not_called()
            self.cfg["main"]["update_nonce"] = "manual"
            m.schedule_update(self.cfg, self.svc, schedule, "", "", None, low_memory=True)
            spawn.assert_called_once()
            schedule.start.assert_called_once_with(self.cfg["main"], "manual")

    def test_killed_warp_child_reapplies_same_saved_line(self):
        plane = m.Plane()
        self.svc.plane = plane
        self.cfg["main"]["warp_protocol"] = "MASQUE"
        schedule = rs.Schedule(self.rules, self.run)
        schedule.start(self.cfg["main"], "fixture")
        schedule.finish(self.cfg["main"], True)
        def stop(**kwargs):
            plane.owned = False
            plane.client_process = None
            self.svc.compiled = None
            return {"direct": True, "legacy": ""}

        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as child:
            clients = iter((child, Mock(**{"poll.return_value": None})))

            def start():
                plane.owned = True
                plane.client_process = next(clients)

            def on_tick(tick):
                if tick == 1:
                    child.kill()
                    self.assertEqual(child.wait(), -9)

            try:
                with (
                    patch.object(plane, "_start", side_effect=start) as restart,
                    patch.object(plane, "exists", return_value=True),
                    patch.object(self.svc.stop, "side_effect", stop),
                ):
                    self.run_loop(3, on_tick)
                self.assertEqual(restart.call_count, 2, self.events)
            finally:
                child.kill()

        self.assertEqual([e["state"] for e in self.events], ["running", "error", "running", "stopped"])
        self.assertIn("WARP 进程已退出", self.events[1]["message"])
        self.assertEqual(self.svc.stop.call_count, 3)
        self.assertEqual(plane.protocol_preference, "MASQUE")
        applications = [call.args[1] for call in self.svc.apply.call_args_list]
        self.assertEqual([(c["exit"], c["vnet"]) for c in applications], [("usa", "fixture")] * 2)

    def stuck_health(self, failures, error=UnknownTunnelStatus):
        calls = [0]

        def health():
            calls[0] += 1
            if calls[0] <= failures:
                raise error() if error is UnknownTunnelStatus else error
            return None

        return health

    def test_persistent_unknown_status_rebuilds_client_after_stall_limit(self):
        import recovery_watch as rw

        clock = [1000.0]
        self.svc.suspend_capture = Mock(return_value=True)
        self.svc.health.side_effect = self.stuck_health(4)

        def advance(_tick):
            clock[0] += 20

        with patch.object(rw, "monotonic", side_effect=lambda: clock[0]):
            self.run_loop(6, advance)
        causes = [event.get("cause") for event in self.events]
        self.assertEqual(causes.count("recovery_expired"), 1, self.events)
        rebuild = causes.index("recovery_expired")
        self.assertTrue(all(c == "status_unknown" for c in causes[:rebuild]), causes)
        self.assertEqual(self.events[rebuild + 1]["state"], "running")
        # startup, the stall rebuild, and shutdown
        self.assertEqual(self.svc.stop.call_count, 3)

    def test_alternating_pending_and_unknown_share_one_stall_deadline(self):
        import recovery_watch as rw

        clock = [1000.0]
        self.svc.suspend_capture = Mock(return_value=True)
        self.svc.tunnel_ready = Mock(side_effect=UnknownTunnelStatus())
        sequence = iter(
            [
                m.TunnelPending(routing_service.TunnelStatus.CONNECTING),
                UnknownTunnelStatus(),
                m.TunnelPending(routing_service.TunnelStatus.CONNECTING),
                UnknownTunnelStatus(),
            ]
        )

        def health():
            failure = next(sequence, None)
            if failure is not None:
                self.svc.recovery_started = None  # the real service resets it on unknown
                raise failure

        self.svc.health.side_effect = health

        def advance(_tick):
            clock[0] += 20

        with patch.object(rw, "monotonic", side_effect=lambda: clock[0]):
            self.run_loop(6, advance)
        causes = [event.get("cause") for event in self.events]
        self.assertIn("recovery_expired", causes, self.events)

    def run_queued_pressure(self, action):
        from warp_memory import WarpMemory

        self.cfg["main"]["warp_memory_recovery"] = "1"
        self.svc.health.side_effect = [UnknownTunnelStatus() for _ in range(3)] + [None] * 5
        self.svc.suspend_capture = Mock(return_value=True)
        proc = self.root / "proc"
        (proc / "22").mkdir(parents=True)
        (proc / "22/status").write_text("RssAnon: 340000 kB\nVmRSS: 360000 kB\n")
        (proc / "meminfo").write_text("MemAvailable: 200000 kB\n")
        self.svc.plane.client_process = Mock(pid=22, **{"poll.return_value": None})
        monitor = WarpMemory(self.run, proc)
        clock = [0]

        def tick(i):
            clock[0] = 15 * i
            if i == 3:
                self.assertFalse(monitor.cooldown_file.exists())
                self.cfg["main"]["apply_nonce"] = action
                if action == "move":
                    self.cfg["main"]["exit"] = "other"
                elif action == "disable":
                    self.cfg["main"]["warp_memory_recovery"] = "0"
                elif action == "replace":
                    self.svc.plane.client_process = Mock(pid=23, **{"poll.return_value": None})

        with (
            patch.object(m, "WarpMemory", return_value=monitor),
            patch.object(m, "AutomaticCheck"),
            patch.object(m.subprocess, "Popen"),
            patch.object(m.time, "monotonic", side_effect=lambda: clock[0]),
        ):
            self.run_loop(6, tick)
        rebuilds = [i for i, e in enumerate(self.events) if e.get("cause") == "memory_recovery"]
        self.assertEqual(monitor.cooldown_file.exists(), bool(rebuilds))
        return rebuilds

    def test_queued_recovery_respects_late_opt_out(self):
        self.assertEqual(self.run_queued_pressure("disable"), [])

    def test_queued_recovery_ignores_replaced_child(self):
        self.assertEqual(self.run_queued_pressure("replace"), [])

    def test_target_change_does_not_consume_unused_memory_cooldown(self):
        self.assertEqual(self.run_queued_pressure("move"), [3])

    def test_queued_recovery_charges_only_when_executed(self):
        self.assertEqual(self.run_queued_pressure("keep"), [3])

    def test_memory_pressure_rebuilds_client_while_line_is_withdrawn(self):
        sample = {"available_kib": 200 * 1024, "anon_kib": 400 * 1024}
        self.svc.suspend_capture = Mock(return_value=True)
        self.svc.health.side_effect = self.stuck_health(2)
        with patch.object(m, "WarpMemory") as monitor:
            monitor.return_value.sample.return_value = sample
            monitor.return_value.should_recover.side_effect = [True] + [False] * 8
            self.run_loop(4)
        causes = [event.get("cause") for event in self.events]
        # The rebuild must happen while still withdrawn, not after a later healthy run.
        self.assertEqual(causes[:2], ["status_unknown", "memory_recovery"], self.events)
        self.assertIn("running", [event["state"] for event in self.events])

    def test_memory_recovery_opt_out_is_respected_while_withdrawn(self):
        self.cfg["main"]["warp_memory_recovery"] = "0"
        self.svc.suspend_capture = Mock(return_value=True)
        self.svc.health.side_effect = self.stuck_health(1)
        with patch.object(m, "WarpMemory") as monitor:
            monitor.return_value.sample.return_value = None
            monitor.return_value.should_recover.return_value = False
            self.run_loop(2)
            self.assertFalse(monitor.return_value.should_recover.call_args_list[0].args[0])
        self.assertNotIn("memory_recovery", [event.get("cause") for event in self.events])

    def test_daily_rebuild_restarts_long_running_client_through_protected_cleanup(self):
        with patch.object(m, "DailyRebuild") as daily:
            daily.return_value.due.side_effect = [True, False, False]
            self.run_loop(3)
            self.assertTrue(daily.return_value.due.call_args_list[0].args[0])
        self.assertEqual(self.events[0]["cause"], "scheduled_rebuild")
        self.assertEqual(self.events[1]["state"], "running")
        self.assertIn(unittest.mock.call(restore=False), self.svc.stop.call_args_list)

    def test_daily_rebuild_can_be_disabled(self):
        self.cfg["main"]["warp_daily_rebuild"] = "0"
        with patch.object(m, "DailyRebuild") as daily:
            daily.return_value.due.return_value = False
            self.run_loop(2)
            self.assertFalse(daily.return_value.due.call_args_list[0].args[0])

    def test_unknown_status_withdraws_then_restores_capture_without_rebuilding_plane(self):
        self.svc.unknown_since = time.monotonic() - 301
        self.svc.suspend_capture = Mock(return_value=True)
        self.svc.health.side_effect = [UnknownTunnelStatus(), None]
        self.run_loop(2)
        self.svc.suspend_capture.assert_called_once_with()
        self.assertEqual(self.svc.stop.call_count, 2, "only startup and shutdown stop the plane")
        self.assertEqual([event["state"] for event in self.events], ["error", "running", "stopped"])
        for event in self.events[:2]:
            self.assertEqual(event["tunnel_status"], "unknown")
            self.assertIn("客户端状态无法识别", event["message"])
            self.assertNotIn("已连接", event["message"])

    def test_missing_or_conflicting_lease_only_defers_its_own_device(self):
        import copy
        import mplane

        self.cfg["main"].update(exit="seoul", vnet_seoul="11111111-1111-4111-8111-111111111111")
        tablet = dict(
            id="tablet",
            name="Test tablet",
            enabled="1",
            mode="bypass_cn",
            egress_guard="1",
            ip="10.77.50.100",
            mac="02:00:00:00:00:01",
        )
        desktop = dict(
            id="desktop", enabled="1", mode="global", ip="10.77.50.101", mac="02:00:00:00:00:02"
        )
        self.cfg["policies"] = [tablet, desktop]
        original = copy.deepcopy(self.cfg["policies"])
        leasefile = self.root / "dhcp.leases"
        desktop_lease = "0 02:00:00:00:00:02 10.77.50.101 desktop *\n"
        tablet_lease = "0 02:00:00:00:00:01 10.77.50.100 tablet *\n"
        conflicting_lease = "0 02:00:00:00:00:03 10.77.50.100 other *\n"
        (self.run / "active-owner").touch()
        self.svc.withdraw = Mock(return_value=True)
        schedule = rs.Schedule(self.rules, self.run)
        schedule.start(self.cfg["main"], "fixture")
        schedule.finish(self.cfg["main"], True)

        def tick(n):
            if n == 1:
                leasefile.write_text(desktop_lease)
            elif n == 2:
                leasefile.write_text(desktop_lease + conflicting_lease)
            elif n == 3:
                leasefile.write_text(desktop_lease + tablet_lease)
            elif n == 4:
                leasefile.write_text(desktop_lease)

        with (
            patch.object(routing_service, "DHCP_LEASES", leasefile),
            patch.object(routing_service, "uci_value", return_value=""),
        ):
            self.run_loop(
                6,
                tick,
                preflight=m.preflight,
                compiler=m.compile_config,
                lans=[dict(name="br-lan", up=True, network="10.77.50.0/24")],
            )
        states = [e["state"] for e in self.events]
        self.assertEqual(states, ["waiting_devices"] + ["running"] * 5 + ["stopped"])
        self.assertEqual(self.events[0]["pending_devices"]["desktop"]["reason"], "lease_missing")
        self.assertEqual(self.events[1]["pending_devices"]["tablet"]["reason"], "lease_missing")
        self.assertEqual(self.events[2]["pending_devices"]["tablet"]["reason"], "lease_mismatch")
        self.assertEqual(self.events[3]["pending_devices"], {})
        self.assertEqual(self.events[4]["pending_devices"]["tablet"]["reason"], "lease_missing")
        self.assertEqual(self.svc.stop.call_count, 2, "lease changes must not stop the tunnel")
        self.svc.withdraw.assert_called_once()
        first, both, last = [call.args[1] for call in self.svc.apply.call_args_list]
        self.assertEqual([d["id"] for d in first["devices"]], ["desktop"])
        self.assertEqual([d["id"] for d in both["devices"]], ["tablet", "desktop"])
        self.assertEqual([d["id"] for d in last["devices"]], ["desktop"])
        self.assertNotIn(tablet["mac"], first["nft"])
        self.assertIn(tablet["mac"], both["nft"])
        for snapshot in (first, both, last):
            device = next(d for d in snapshot["devices"] if d["id"] == "desktop")
            self.assertEqual(device["dns_port"], 12101)

        def firewall_command(args, **kwargs):
            return SimpleNamespace(stdout='[{"dev":"eth1"}]' if args[0] == "ip" else "")

        with patch.object(mplane, "command", side_effect=firewall_command) as command:
            mplane.fw4_install(first["devices"])
        self.assertIn("th dport 12101 ct status dnat accept", command.call_args.kwargs["data"])
        self.assertEqual(self.cfg["policies"], original)
        self.assertEqual(guard.scope(self.cfg), ("ether saddr " + tablet["mac"],))

    def test_dns_confirmation_only_blocks_protected_device_without_withdrawing_other_rows(self):
        self.cfg["main"]["exit"] = "11111111-1111-4111-8111-111111111111"
        protected = dict(
            id="tablet",
            enabled="1",
            mode="global",
            egress_guard="1",
            ip="10.77.50.100",
            mac="02:00:00:00:00:01",
        )
        ordinary = dict(
            id="desktop", enabled="1", mode="global", ip="10.77.50.101", mac="02:00:00:00:00:02"
        )
        self.cfg["policies"] = [protected, ordinary]
        self.svc.egress_guard = guard.Guard()
        self.svc.confirm_egress_ready = m.Service.confirm_egress_ready.__get__(self.svc)
        self.svc.withdraw = Mock(return_value=True)
        state = self.run / "dns-state.json"
        schedule = rs.Schedule(self.rules, self.run)
        schedule.start(self.cfg["main"], "fixture")
        schedule.finish(self.cfg["main"], True)

        def tick(n):
            if n == 4:
                state.unlink()
            elif n <= 3:
                state.write_text(
                    json.dumps(
                        dict(
                            state="running",
                            runtime_id="wrong" if n == 1 else self.svc.runtime_id,
                            time=time.time() - 30 if n == 2 else time.time(),
                        )
                    )
                )

        link = SimpleNamespace(
            is_symlink=lambda: True, resolve=lambda: Path("/etc/init.d/routepilot-egress-guard")
        )
        with (
            patch.object(guard, "RUN", self.run),
            patch.object(guard, "BOOT_LINK", link),
            patch.object(guard, "present", side_effect=[False, True, True, True, True, True]),
            patch.object(guard, "offload_active", return_value=False),
            patch.object(guard, "transact") as nft,
        ):
            self.run_loop(
                5,
                tick,
                compiler=m.compile_config,
                lans=[dict(name="br-lan", up=True, network="10.77.50.0/24")],
            )

        running = [event for event in self.events if event["state"] == "running"]
        self.assertEqual(
            [event["egress_guard"] for event in running],
            ["blocking", "blocking", "blocking", "ready", "blocking"],
        )
        self.assertEqual(self.svc.stop.call_count, 2)
        self.svc.withdraw.assert_not_called()
        self.svc.apply.assert_called_once()
        self.assertEqual([row["id"] for row in self.svc.compiled["devices"]], ["tablet", "desktop"])
        install, allow, block = [call.args[0] for call in nft.call_args_list]
        self.assertIn("ether saddr " + protected["mac"], install)
        self.assertNotIn("ether saddr " + ordinary["mac"], install)
        self.assertNotIn("add element", install)
        self.assertIn("add element", allow)
        self.assertEqual(block, "flush set inet routepilot_egress_guard ready\n")

    def test_schedule_write_failure_never_tears_down_healthy_tunnel(self):
        with (
            patch.object(rs, "atomic", side_effect=PermissionError("read-only disk")),
            patch.object(m.subprocess, "Popen") as spawn,
        ):
            self.run_loop()
        spawn.assert_not_called()
        self.assertEqual(
            self.svc.stop.call_count, 2, "only startup/final shutdown may stop service"
        )
        running = [e for e in self.events if e["state"] == "running"]
        self.assertEqual(len(running), 3)
        self.assertTrue(all("更新计划无法持久保存" in e["message"] for e in running))

    def test_master_off_withdraws_capture_before_guard_and_keeps_preferences(self):
        order = []
        protected = dict(
            id="computer",
            enabled="1",
            mode="global",
            egress_guard="1",
            ip="10.77.50.100",
            mac="02:11:22:33:44:55",
        )
        self.cfg["policies"] = [protected]
        schedule = rs.Schedule(self.rules, self.run)
        schedule.start(self.cfg["main"], "fixture")
        schedule.finish(self.cfg["main"], True)

        def configure(cfg):
            enabled = cfg["main"]["enabled"] == "1"
            order.append(("guard", enabled))
            self.svc.egress_guard.state = "ready" if enabled else "off"

        def stop(**kwargs):
            order.append(("stop", self.cfg["main"]["enabled"] == "1"))
            self.svc.compiled = None
            return {"direct": True, "legacy": ""}

        self.svc.egress_guard.configure.side_effect = configure
        self.svc.stop.side_effect = stop
        self.run_loop(2, lambda n: self.cfg["main"].update(enabled="0", apply_nonce="off"))
        self.assertEqual(
            order,
            [
                ("guard", True),
                ("stop", True),
                ("guard", True),
                ("stop", False),
                ("guard", False),
                ("stop", False),
            ],
        )
        disabled = next(e for e in self.events if e["state"] == "disabled")
        self.assertEqual(disabled["egress_guard"], "off")
        self.assertEqual(disabled["applied_nonce"], "off")
        self.assertEqual(self.cfg["policies"][0]["egress_guard"], "1")

    def test_over_capacity_after_wait_never_restores_removed_device(self):
        self.check_waiting_fallback("devices")

    def test_over_capacity_after_wait_never_restores_whole_lan(self):
        self.check_waiting_fallback("lan")

    def check_waiting_fallback(self, scope):
        def device(n):
            return dict(id=f"p{n}", enabled="1", mode="global", mac=f"02:00:00:00:00:{n:02x}",
                        ip=f"10.1.0.{10 + n}")

        self.cfg["main"].update(exit="11111111-1111-4111-8111-111111111111", apply_nonce="A")
        self.cfg["main"].update(scope=scope, lan_interface="br-lan", lan_mode="global")
        self.cfg["policies"] = [device(1)] if scope == "devices" else []
        leases = self.root / "leases"
        old = "0 02:00:00:00:00:01 10.1.0.11 old *\n"
        leases.write_text(old)

        def withdraw():
            self.svc.compiled = None
            return True

        def change(tick):
            if tick == 1:
                self.cfg["main"].update(apply_nonce="B", scope="devices")
                self.cfg["policies"] = [device(2)]
            if tick == 2:
                self.cfg["main"]["apply_nonce"] = "C"
                self.cfg["policies"] = [device(n) for n in range(2, 11)]
            if tick == 3:
                leases.write_text(old + "0 02:00:00:00:00:02 10.1.0.12 new *\n")

        self.svc.withdraw = Mock(side_effect=withdraw)
        (self.run / "active-owner").touch()
        with (
            patch.object(routing_service, "DHCP_LEASES", leases),
            patch.object(routing_service, "uci_value", return_value=""),
            patch.object(routing_service, "command", side_effect=AssertionError("unexpected command")),
            patch.object(m, "AutomaticCheck"),
            patch.object(m.subprocess, "Popen"),
        ):
            self.run_loop(4, change, preflight=m.preflight, compiler=m.compile_config,
                          lans=[dict(name="br-lan", up=True, network="10.1.0.0/24")])
        self.assertEqual([e.get("applied_nonce") for e in self.events[:-1]], ["A", "B", "B", "B"])
        self.assertEqual(self.events[2]["state"], "waiting_devices")
        self.assertEqual(self.events[2]["rejected_nonce"], "C")
        self.assertEqual(self.events[3]["rejected_nonce"], "C")
        calls = self.svc.apply.call_args_list
        self.assertEqual([call.args[1]["scope"] for call in calls], [scope, "devices"])
        self.assertEqual([d["id"] for d in calls[-1].args[1]["devices"]], ["p2"])

    def test_over_capacity_keeps_last_healthy_config_until_corrected_or_disabled(self):
        import masque_config

        self.cfg["main"].update(exit="11111111-1111-4111-8111-111111111111")
        self.cfg["policies"] = [
            dict(id=f"p{i}", enabled="1", mode="global", ip=f"10.1.0.{10+i}",
                 mac=f"02:00:00:00:00:0{i}")
            for i in range(1, 9)
        ]

        def change(tick):
            if tick == 1:
                self.cfg["main"]["apply_nonce"] = "too-many"
                self.cfg["policies"].append(dict(
                    id="p9", enabled="1", mode="global", ip="10.1.0.19", mac="02:00:00:00:00:09"
                ))
            elif tick == 3:
                self.cfg["main"]["apply_nonce"] = "fixed"
                self.cfg["policies"][0]["enabled"] = "0"
            elif tick == 4:
                self.cfg["main"]["enabled"] = "0"
                self.cfg["policies"][0]["enabled"] = "1"

        schedule = rs.Schedule(self.rules, self.run)
        schedule.start(self.cfg["main"], "ok")
        schedule.finish(self.cfg["main"], True)
        self.run_loop(5, change, lans=[dict(name="br-lan", up=True, network="10.1.0.0/24")],
                      compiler=masque_config.compile_config)
        self.assertEqual([e["state"] for e in self.events], ["running"] * 4 + ["disabled", "stopped"])
        for event in self.events[1:3]:
            self.assertEqual(event["rejected_nonce"], "too-many")
            self.assertEqual(event["applied_nonce"], "n")
            self.assertEqual(event["generation"], self.events[0]["generation"])
        self.assertEqual(self.events[3]["applied_nonce"], "fixed")
        self.assertEqual(self.svc.apply.call_count, 2)
        self.assertEqual(self.svc.health.call_count, 4)
        self.assertEqual(self.svc.stop.call_count, 3)  # startup, explicit disable and shutdown

    def test_finished_update_is_collected_once_while_status_unknown(self):
        import recovery_watch as rw

        clock = [0]
        job = Mock(returncode=0)
        job.poll.return_value = 0
        self.svc.suspend_capture = Mock(return_value=True)
        self.svc.health.side_effect = [None] + [UnknownTunnelStatus()] * 8

        def advance(tick):
            clock[0] = 20 * tick

        with patch.object(rw, "monotonic", side_effect=lambda: clock[0]), patch.object(
            m.subprocess, "Popen", return_value=job
        ) as spawn, patch.object(m, "AutomaticCheck"):
            self.run_loop(7, advance)
        job.poll.assert_called_once()
        spawn.assert_called_once()
        self.assertEqual(self.events[5]["cause"], "recovery_expired")
        self.assertFalse(rs.Schedule(self.rules, self.run).data["running"])

    def test_blocked_or_failed_worker_settles_during_outage(self):
        for state in ("failed", "blocked"):
            with self.subTest(state=state):
                self.cfg["main"]["update_nonce"] = state
                self.svc.suspend_capture = Mock(return_value=True)
                self.svc.health.side_effect = [None, UnknownTunnelStatus()]
                job = Mock(returncode=1)
                job.poll.return_value = 1
                def finish(tick):
                    if tick == 1:
                        (self.run / "update.json").write_text(
                            json.dumps(dict(request_id=state, state=state))
                        )
                with patch.object(m.subprocess, "Popen", return_value=job), patch.object(
                    m, "AutomaticCheck"
                ):
                    self.run_loop(2, finish)
                plan = rs.Schedule(self.rules, self.run).plan(self.cfg["main"])
                self.assertEqual(plan["state"], "retry" if state == "failed" else "awaiting_confirmation")
                job.poll.assert_called_once()

    def test_pending_uses_shared_deadline_even_with_running_download(self):
        import recovery_watch as rw

        clock = [0]
        job = Mock()
        job.poll.return_value = None
        self.svc.suspend_capture = Mock(return_value=True)
        real = routing_service.Service()
        self.svc.health.side_effect = [None] + [m.TunnelPending(routing_service.TunnelStatus.CONNECTING)] * 8
        self.svc.tunnel_ready = real.tunnel_ready

        def advance(tick):
            clock[0] = 20 * tick
            if tick == 1:
                real.recovery_started = clock[0]
            if tick == 2:
                self.cfg["main"]["apply_nonce"] = "display-only"

        def withdraw():
            self.svc.compiled = None
            return True

        self.svc.suspend_capture.side_effect = withdraw
        with (
            patch.object(rw, "monotonic", side_effect=lambda: clock[0]),
            patch.object(routing_service.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(routing_service, "read_status", return_value=routing_service.TunnelStatus.CONNECTING),
            patch.object(m.subprocess, "Popen", return_value=job),
            patch.object(m, "AutomaticCheck"),
        ):
            self.run_loop(6, advance)
        self.assertEqual([e.get("cause") for e in self.events[1:5]], ["tunnel_pending"] * 4)
        self.assertEqual(self.events[5]["cause"], "recovery_expired")

    def test_changed_exit_cancels_queued_rebuild_and_starts_new_window(self):
        import recovery_watch as rw

        clock = [0]
        self.svc.suspend_capture = Mock(return_value=True)
        self.svc.health.side_effect = UnknownTunnelStatus()

        def advance(tick):
            clock[0] += 20
            if tick == 4:
                self.cfg["main"]["exit"] = "other"

        with patch.object(rw, "monotonic", side_effect=lambda: clock[0]):
            self.run_loop(9, advance)
        self.assertEqual([i for i,e in enumerate(self.events) if e.get("cause") == "recovery_expired"], [8])

    def test_spawn_failure_replaces_stale_receipt_and_consumes_manual_nonce(self):
        self.cfg["main"]["update_nonce"] = "new"
        receipt = self.run / "update.json"
        receipt.write_text(json.dumps(dict(request_id="old", state="success")))
        with patch.object(m, "AutomaticCheck"), patch.object(
            m.subprocess, "Popen", side_effect=OSError("fixture")
        ) as spawn:
            self.run_loop(2)
        spawn.assert_called_once()
        result = json.loads(receipt.read_text())
        self.assertEqual((result["request_id"], result["state"]), ("new", "failed"))
        self.assertIn("未启动", result["phase"])
        self.assertEqual(result["next_due_at"], result["started_at"] + 300)

    def test_spawn_failure_does_not_overwrite_newer_progress(self):
        receipt = self.run / "update.json"
        newer = dict(request_id="newer", state="running")

        def fail(*args, **kwargs):
            receipt.write_text(json.dumps(newer))
            raise OSError("fixture")

        with patch.object(m, "AutomaticCheck"), patch.object(m.subprocess, "Popen", side_effect=fail):
            self.run_loop(1)
        self.assertEqual(json.loads(receipt.read_text()), newer)

    def test_failed_background_worker_schedules_retry_without_stopping_tunnel(self):
        job = SimpleNamespace(poll=lambda: 1, returncode=1)
        with patch.object(m.subprocess, "Popen", return_value=job) as spawn:
            self.run_loop()
        spawn.assert_called_once()
        schedule = rs.Schedule(self.rules, self.run).plan(self.cfg["main"])
        self.assertEqual(schedule["state"], "retry")
        self.assertTrue(schedule["retry_pending"])
        self.assertEqual(self.svc.stop.call_count, 2)
        self.assertEqual(len([e for e in self.events if e["state"] == "running"]), 3)

    def test_persisted_success_prevents_startup_redownload(self):
        schedule = rs.Schedule(self.rules, self.run)
        schedule.start(self.cfg["main"], "ok")
        schedule.finish(self.cfg["main"], True)
        with patch.object(m.subprocess, "Popen") as spawn:
            self.run_loop()
        spawn.assert_not_called()
        self.assertEqual(len([e for e in self.events if e["state"] == "running"]), 3)

    def test_interrupted_blocked_worker_is_not_automatically_retried(self):
        schedule = rs.Schedule(self.rules, self.run)
        schedule.start(self.cfg["main"], "drop")
        (self.run / "update.json").write_text(json.dumps(dict(request_id="drop", state="blocked")))
        with patch.object(m.subprocess, "Popen") as spawn:
            self.run_loop()
        spawn.assert_not_called()
        plan = rs.Schedule(self.rules, self.run).plan(self.cfg["main"])
        self.assertEqual(plan["state"], "awaiting_confirmation")
        self.assertEqual(plan["next_due_at"], 0)

    def test_running_status_reports_compiled_rules_revision(self):
        from rules_catalog import directory_revision

        schedule = rs.Schedule(self.rules, self.run)
        schedule.start(self.cfg["main"], "ok")
        schedule.finish(self.cfg["main"], True)
        self.run_loop(1)
        running = next(e for e in self.events if e["state"] == "running")
        self.assertEqual(running["rules_revision"], directory_revision(self.rules))

    def test_resolved_candidate_is_not_overwritten_by_late_worker_completion(self):
        # The child released its operation lock; an administrator accepted the
        # candidate before the supervisor collected that child's exit status.
        def completed_after_accept():
            rs.Schedule(self.rules, self.run).resolve()
            (self.run / "update.json").write_text(
                json.dumps(dict(request_id="accepted-candidate", state="success"))
            )
            return 1

        job = SimpleNamespace(poll=completed_after_accept, returncode=1)
        with patch.object(m.subprocess, "Popen", return_value=job):
            self.run_loop(2)
        plan = rs.Schedule(self.rules, self.run).plan(self.cfg["main"])
        self.assertEqual(
            plan["state"],
            "scheduled",
            "late failed worker must not undo an explicit candidate resolution",
        )
        self.assertFalse(plan["retry_pending"])

    def assert_preparing_failure_feedback(self, fail_resolve):
        request_id = "manual-preparing-failed"
        self.cfg["main"].update(enabled="0", preparing="1", update_nonce=request_id)
        self.svc.plane.connect = Mock(
            side_effect=None if fail_resolve else RuntimeError("fixture connection unavailable")
        )
        resolver = (
            Mock(side_effect=ValueError("fixture exit unavailable"))
            if fail_resolve
            else Mock(return_value="fixture")
        )
        with patch.object(m, "resolve_exit", resolver), patch.object(m, "update_rules") as update:
            self.run_loop()
        update.assert_not_called()
        resolver.assert_called_once()
        if not fail_resolve:
            self.svc.plane.connect.assert_called_once_with("fixture")
        self.assertTrue(
            (self.run / "update.json").exists(),
            "manual failure must publish request-correlated feedback",
        )
        feedback = json.loads((self.run / "update.json").read_text())
        self.assertEqual(feedback["state"], "failed")
        self.assertEqual(feedback["request_id"], request_id)
        self.assertGreater(feedback["finished_at"], 0)
        persisted = rs.Schedule(self.rules, self.run)
        self.assertGreater(
            persisted.data["last_attempt_at"],
            0,
            "a failed pre-download attempt still counts as an attempt",
        )
        self.assertEqual(persisted.data["last_nonce"], request_id)
        self.assertFalse(persisted.data.get("running"))
        self.assertEqual(persisted.plan(self.cfg["main"])["state"], "paused")

    def test_preparing_manual_update_exit_resolution_failure_reports_request(self):
        self.assert_preparing_failure_feedback(True)

    def test_preparing_manual_update_connection_failure_reports_request(self):
        self.assert_preparing_failure_feedback(False)

    def test_close_then_reopen_reconciles_cancelled_worker_instead_of_staying_running(self):
        process = SimpleNamespace(poll=lambda: None, returncode=None)

        def stop(**kwargs):
            self.svc.update_job = None
            self.svc.compiled = None
            return {"direct": True, "legacy": ""}

        self.svc.stop = Mock(side_effect=stop)

        def steer(tick):
            if tick == 1:
                self.cfg["main"]["enabled"] = "0"
            if tick == 2:
                self.cfg["main"]["enabled"] = "1"

        with patch.object(m.subprocess, "Popen", return_value=process) as spawn:
            self.run_loop(3, on_tick=steer)
        spawn.assert_called_once()
        persisted = rs.Schedule(self.rules, self.run)
        self.assertFalse(
            persisted.data.get("running"),
            "cancelled child must be reconciled when service comes back",
        )
        self.assertEqual(persisted.plan(self.cfg["main"])["state"], "retry")
        states = [event["state"] for event in self.events]
        self.assertEqual(states[:3], ["running", "disabled", "running"])
