from input_fixture import stage
import base64
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "root/usr/lib/routepilot"))
import mplane
import service
import supervisor
import control
import auth_control as auth
from public_errors import ControlError
from worker_backend import WorkerLineFailure


class StabilityTest(unittest.TestCase):
    def test_uninstall_cleanup_waits_for_supervisor_lock(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(control, "RUN", Path(folder)),
            patch.object(control.fcntl, "flock", side_effect=[BlockingIOError, None]) as lock,
            patch.object(control.time, "sleep") as wait,
            patch.object(control, "Service") as service_factory,
        ):
            service_factory.return_value.stop.return_value = {"direct": True}
            control.cleanup()
            self.assertEqual(lock.call_count, 2)
            wait.assert_called_once()
            service_factory.return_value.stop.assert_called_once_with()

    def test_uninstall_cleanup_does_not_run_if_supervisor_lock_never_releases(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(control, "RUN", Path(folder)),
            patch.object(control.fcntl, "flock", side_effect=BlockingIOError),
            patch.object(control.time, "monotonic", side_effect=[10, 18]),
            patch.object(control, "Service") as service_factory,
        ):
            with self.assertRaisesRegex(SystemExit, "主进程仍在运行"):
                control.cleanup()
            service_factory.assert_not_called()

    def test_uninstall_cleanup_reports_unconfirmed_network_recovery(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(control, "RUN", Path(folder)),
            patch.object(control, "Service") as service_factory,
        ):
            service_factory.return_value.stop.return_value = {"direct": False}
            with self.assertRaisesRegex(SystemExit, "无法确认已撤回"):
                control.cleanup()

    def test_worker_local_health_failures_allow_capture_only_recovery(self):
        s = service.Service()
        s.backend = "worker"
        s.plane = Mock()
        s.dns = Mock()
        s.compiled = {"devices": []}
        with tempfile.TemporaryDirectory() as folder, patch.object(service, "RUN", Path(folder)):
            s.dns.alive.return_value = False
            with self.assertRaises(service.CaptureUnavailable):
                s.health()
            s.dns.alive.return_value = True
            s.plane.optimize.side_effect = RuntimeError("备用接口或专用路由不可用")
            with self.assertRaises(service.CaptureUnavailable):
                s.health()
            s.plane.optimize.side_effect = WorkerLineFailure("备用核心已退出")
            with self.assertRaises(WorkerLineFailure):
                s.health()

    def test_optional_protocol_query_failure_preserves_main_client(self):
        p = mplane.Plane()
        p.client_pid = 123
        p.protocol = "MASQUE"
        p.protocol_preference = "MASQUE"
        p.protocol_checked = mplane.time.monotonic() - 31
        with (
            patch.object(mplane, "cli", side_effect=RuntimeError("private diagnostic")),
            patch.object(mplane.os, "readlink", side_effect=OSError()),
            patch.object(p, "stop") as stop,
        ):
            p.optimize()
            stop.assert_not_called()
            self.assertEqual(p.protocol, "MASQUE")
            self.assertIn("上次确认值", p.protocol_warning)
            self.assertNotIn("private", p.protocol_warning)

    def test_verified_protocol_mismatch_is_not_hidden(self):
        p = mplane.Plane()
        p.client_pid = 123
        p.protocol = "MASQUE"
        p.protocol_preference = "MASQUE"
        p.protocol_checked = mplane.time.monotonic() - 31
        with patch.object(
            mplane, "cli", return_value=SimpleNamespace(stdout="WARP tunnel protocol: WireGuard")
        ):
            with self.assertRaises(ValueError):
                p.optimize()

    def test_transient_tunnel_withdraws_capture_without_killing_client(self):
        s = service.Service()
        s.plane = Mock()
        s.dns = Mock()
        s.compiled = {"kept": "before"}
        with (
            patch.object(
                service,
                "cli",
                side_effect=[
                    SimpleNamespace(stdout="Status update: Connecting"),
                    SimpleNamespace(stdout="Status update: Connected"),
                ],
            ),
            patch.object(s, "withdraw", return_value=True),
        ):
            with self.assertRaises(service.TunnelPending):
                s.tunnel_ready()
            self.assertTrue(s.suspend_capture())
            s.plane.stop.assert_not_called()
            s.dns.stop.assert_called_once()
            self.assertIsNone(s.compiled)
            s.tunnel_ready()
            self.assertIsNone(s.recovery_started)

    def test_enable_rejects_ninth_enabled_policy_before_any_write(self):
        cfg = dict(main={"scope": "devices"}, policies=[dict(enabled="1") for _ in range(9)])
        with (
            tempfile.TemporaryDirectory() as run,
            patch("endpoint_control.RUN", Path(run)),
            patch.object(control, "boot_config", return_value=cfg),
            patch.object(control, "read_config", return_value=cfg),
            patch.object(control, "command") as command,
        ):
            with self.assertRaisesRegex(ControlError, "最多同时启用 8"):
                control.set_enabled("enable")
        command.assert_not_called()

    def test_pending_state_defers_to_supervisor_deadline_and_clears_on_connection(self):
        s = service.Service()
        with patch.object(service, "read_status") as status, patch.object(
            service.time, "monotonic"
        ) as clock:
            for second in (1, 61, 121, 181, 241):
                clock.return_value = second
                status.return_value = service.TunnelStatus.CONNECTING
                with self.assertRaises(service.TunnelPending):
                    s.tunnel_ready()
                self.assertEqual(s.recovery_started, 1)
            status.return_value = service.TunnelStatus.CONNECTED
            s.tunnel_ready()
            self.assertIsNone(s.recovery_started)

    def test_routing_digest_matches_old_format_and_invalidates_replaced_rules(self):
        import hashlib
        with tempfile.TemporaryDirectory() as tmp:
            rules = Path(tmp)
            cfg = {"main": {"scope": "devices", "apply_nonce": "1"}, "policies": []}
            p = rules / "china.txt"
            p.write_bytes(b"original")
            expected = hashlib.sha256(json.dumps({"main": {"scope": "devices"}, "policies": []}, sort_keys=True).encode() + b"original").hexdigest()
            self.assertEqual(service.routing_digest(cfg, rules), expected)
            cfg["main"]["apply_nonce"] = "2"
            with patch.object(Path, "open", side_effect=AssertionError("unchanged rules were reopened")):
                self.assertEqual(service.routing_digest(cfg, rules), expected)
            new = rules / "new"
            new.write_bytes(b"replaced")
            os.utime(new, ns=(p.stat().st_atime_ns, p.stat().st_mtime_ns))
            new.replace(p)
            changed = service.routing_digest(cfg, rules)
            self.assertNotEqual(changed, expected)
            p.unlink()
            self.assertNotEqual(service.routing_digest(cfg, rules), changed)

    def test_memory_sample_stays_with_child_and_missing_proc_cannot_trigger_pressure(self):
        from warp_memory import WarpMemory
        with tempfile.TemporaryDirectory() as tmp, patch("warp_memory.time.monotonic") as clock:
            proc = Path(tmp)
            (proc / "22").mkdir()
            status = proc / "22/status"
            status.write_text("VmRSS: 5000 kB\nRssAnon: 3000 kB\n")
            (proc / "meminfo").write_text("MemAvailable: 50 kB\n")
            memory = WarpMemory(proc, proc)
            plane = SimpleNamespace(client_process=Mock(pid=22, **{"poll.return_value": None}))
            clock.return_value = 1
            first = memory.sample(plane)
            self.assertEqual(first["anon_kib"], 3000)
            status.write_text("VmRSS: 80000 kB\nRssAnon: 71000 kB\n")
            clock.return_value = 15
            self.assertEqual(memory.sample(plane), first)
            clock.return_value = 16
            last = memory.sample(plane)
            self.assertEqual(last["anon_kib"], 71000)
            self.assertEqual(len(json.loads((proc / "connection-events.json").read_text())["memory"]), 2)
            plane.client_process.poll.return_value = -9
            self.assertEqual(memory.sample(plane), last)
            plane.client_process = Mock(pid=23, **{"poll.return_value": None})
            self.assertIsNone(memory.sample(plane))

    def test_memory_recovery_handles_hard_anon_limit_and_joint_pressure_with_cooldown(self):
        from warp_memory import WarpMemory
        with tempfile.TemporaryDirectory() as tmp, patch("warp_memory.time.monotonic") as clock:
            proc = Path(tmp)
            (proc / "22").mkdir()
            proc_status = proc / "22/status"
            proc_status.write_text("RssAnon: 240000 kB\nVmRSS: 260000 kB\n")
            host = proc / "meminfo"
            host.write_text("MemAvailable: 100000 kB\n")
            plane = SimpleNamespace(client_process=Mock(pid=22, **{"poll.return_value": None}))
            memory = WarpMemory(proc, proc)

            def tick(t, enabled=True):
                clock.return_value = t
                return memory.should_recover(enabled, memory.sample(plane))

            for t in (1, 16, 31):
                self.assertFalse(tick(t, False))
            for t in (46, 61):
                self.assertFalse(tick(t))
            host.write_text("MemAvailable: 200000 kB\n")
            self.assertFalse(tick(76))
            # Hard RssAnon ceiling (>= 320 MiB) triggers even on zero-swap routers before MemAvailable collapses.
            proc_status.write_text("RssAnon: 340000 kB\nVmRSS: 360000 kB\n")
            for t in (91, 106, 110):
                self.assertFalse(tick(t))
            self.assertTrue(tick(121))
            memory = WarpMemory(proc, proc)
            for t in (136, 151, 166, 990, 1005):
                self.assertFalse(tick(t))
            self.assertTrue(tick(1021))
            plane.client_process.poll.return_value = -9
            self.assertFalse(tick(3000))

    def test_emergency_memory_ceiling_bypasses_regular_cooldown_and_records_companion_pids(self):
        from warp_memory import WarpMemory

        with tempfile.TemporaryDirectory() as tmp, patch("warp_memory.time.monotonic") as clock:
            proc = Path(tmp)
            sup_pid = os.getpid()
            for pid in (22, 33, sup_pid):
                (proc / str(pid)).mkdir(exist_ok=True)
            warp_status = proc / "22/status"
            dns_status = proc / "33/status"
            sup_status = proc / f"{sup_pid}/status"
            warp_status.write_text("RssAnon: 340000 kB\nVmRSS: 360000 kB\n")
            dns_status.write_text("RssAnon: 12000 kB\nVmRSS: 18000 kB\n")
            sup_status.write_text("RssAnon: 20000 kB\nVmRSS: 28000 kB\n")
            (proc / "meminfo").write_text("MemAvailable: 240000 kB\n")
            plane = SimpleNamespace(client_process=Mock(pid=22, **{"poll.return_value": None}))
            dns = SimpleNamespace(child=Mock(pid=33, **{"poll.return_value": None}))
            memory = WarpMemory(proc, proc)

            def tick(t):
                clock.return_value = t
                return memory.should_recover(True, memory.sample(plane, dns))

            self.assertFalse(tick(10))
            self.assertEqual(memory.latest["dns_pid"], 33)
            self.assertEqual(memory.latest["dns_anon_kib"], 12000)
            self.assertEqual(memory.latest["supervisor_pid"], sup_pid)
            self.assertEqual(memory.latest["supervisor_anon_kib"], 20000)
            self.assertFalse(tick(25))
            self.assertTrue(tick(40))  # First recovery at t=40 sets 15-min cooldown until 940.

            memory = WarpMemory(proc, proc)
            # Ordinary 340 MiB remains gated by the 15-min cooldown at t=200.
            for t in (180, 195, 210):
                self.assertFalse(tick(t))
            # Emergency spike >= 416 MiB after >= 120s bypasses the 15-min cooldown within 15s.
            warp_status.write_text("RssAnon: 440000 kB\nVmRSS: 460000 kB\n")
            self.assertFalse(tick(225))
            self.assertTrue(tick(240))

    def test_crossing_emergency_threshold_preserves_eligible_regular_recovery(self):
        from warp_memory import WarpMemory, SAMPLE_INTERVAL

        with tempfile.TemporaryDirectory() as tmp:
            memory = WarpMemory(Path(tmp))
            memory.child = Mock(**{"poll.return_value": None})

            def observe(t, anon):
                memory.next_sample = t + SAMPLE_INTERVAL
                return memory.should_recover(True, dict(anon_kib=anon * 1024, available_kib=200 * 1024))

            self.assertFalse(observe(10, 330))
            self.assertFalse(observe(25, 330))
            self.assertTrue(observe(40, 420))
            # A new emergency cannot use the expired regular timer to skip its own cooldown.
            for t in range(55, 160, 15):
                self.assertFalse(observe(t, 420))
            self.assertTrue(observe(160, 420))

    def test_slow_growth_records_each_fresh_sample_and_rotates_with_bounded_size(self):
        import warp_memory

        with tempfile.TemporaryDirectory() as folder, patch.object(warp_memory.time, "monotonic") as clock:
            root = Path(folder)
            (root / "33").mkdir()
            (root / "meminfo").write_text("MemAvailable: 140000 kB\n")
            memory = warp_memory.WarpMemory(root, root)
            plane = SimpleNamespace(client_process=Mock(pid=33, **{"poll.return_value": None}))
            with patch.object(warp_memory, "SAMPLE_LOG_BYTES", 380):
                for i in range(12):
                    (root / "33/status").write_text(f"RssAnon: {1000+i} kB\nVmRSS: 2200 kB\n")
                    clock.return_value = 15 * i
                    memory.sample(plane)
                    memory.sample(plane)
            values = []
            for name in ("memory-samples.previous.jsonl", "memory-samples.jsonl"):
                path = root / name
                self.assertLessEqual(path.stat().st_size, 380)
                values.extend(json.loads(line)["anon_kib"] for line in path.read_text().splitlines())
            self.assertGreater(len(values), 1)
            self.assertLess(len(values), 12)
            self.assertEqual(values, list(range(1012 - len(values), 1012)))
            self.assertEqual(len(json.loads((root / "connection-events.json").read_text())["memory"]), 1)

    def test_established_tunnel_absorbs_short_blip_then_withdraws_after_grace(self):
        s = service.Service()
        s.plane = Mock()
        s.dns = Mock()
        s.compiled = {"vnet": "11111111-1111-4111-8111-111111111111"}
        with (
            patch.object(service, "read_status") as status,
            patch.object(service, "cli") as cli_mock,
            patch.object(service.time, "monotonic") as clock,
        ):
            status.return_value = service.TunnelStatus.CONNECTED
            clock.return_value = 10
            s.tunnel_ready()
            status.return_value = service.TunnelStatus.DISCONNECTED
            clock.return_value = 20
            s.tunnel_ready()
            s.plane.restore_bootstrap_resolv.assert_called_once()
            cli_mock.assert_called_once_with("connect", check=False, timeout=5)
            status.return_value = service.TunnelStatus.CONNECTING
            clock.return_value = 30
            s.tunnel_ready()
            status.return_value = service.TunnelStatus.CONNECTED
            clock.return_value = 32
            s.tunnel_ready()
            s.plane.sync_tunnel_resolv.assert_called_once()
            self.assertIsNone(s.transient_pending_since)
            # If the outage exceeds TRANSIENT_PENDING_GRACE (15s), capture withdraws cleanly.
            status.return_value = service.TunnelStatus.CONNECTING
            clock.return_value = 50
            s.tunnel_ready()
            clock.return_value = 65
            with self.assertRaises(service.TunnelPending):
                s.tunnel_ready()

    def test_connecting_during_initial_apply_never_resends_connect(self):
        import warp_control
        vnet = "11111111-1111-4111-8111-111111111111"
        for initial, count in (("Connecting", 0), ("Disconnected", 1)):
            def cli(*args, **kwargs):
                if args[0] == "vnet":
                    return SimpleNamespace(stdout="Currently selected: " + vnet)
                return SimpleNamespace(stdout="Status update: " + initial)
            with patch.object(mplane, "cli", side_effect=cli) as calls, patch.object(
                warp_control, "ensure_protocol", return_value={"protocol": "MASQUE", "managed": False}
            ), patch.object(mplane.time, "sleep"):
                with self.assertRaises(service.TunnelPending) as pending:
                    mplane.Plane().connect(vnet)
                self.assertEqual(sum(c.args == ("connect",) for c in calls.call_args_list), count)
                self.assertEqual(pending.exception.state.value, initial.lower())

    def test_supervised_startup_shares_retry_budget_with_recovery(self):
        import warp_control
        vnet = "11111111-1111-4111-8111-111111111111"
        svc = service.Service()
        calls = []
        now = [0]

        def cli(*args, **kwargs):
            if args[0] == "vnet":
                return SimpleNamespace(stdout="Currently selected: " + vnet)
            if args[0] == "connect":
                calls.append(now[0])
                return SimpleNamespace(returncode=1)
            return SimpleNamespace(stdout="Status update: Disconnected", returncode=0)

        with (
            patch.object(mplane, "cli", side_effect=cli),
            patch.object(service, "cli", side_effect=cli),
            patch.object(svc.plane, "restore_bootstrap_resolv"),
            patch.object(warp_control, "ensure_protocol",
                         return_value={"protocol": "MASQUE", "managed": False}),
            patch.object(time, "monotonic", side_effect=lambda: now[0]),
        ):
            with self.assertRaises(service.TunnelPending):
                svc.plane.connect(vnet, retry=svc.reconnect)
            self.assertEqual(svc.reconnect.failure, "connect_failed")
            for second in (1, 6, 11, 12):
                now[0] = second
                with self.assertRaises(service.TunnelPending):
                    svc.tunnel_ready()
        self.assertEqual(calls, [0, 12])

    def test_unknown_and_connecting_do_not_bypass_retry_interval(self):
        svc = service.Service()
        with (
            patch.object(svc.plane, "restore_bootstrap_resolv"),
            patch.object(service, "read_status") as read,
            patch.object(service, "cli", side_effect=OSError("private")) as cli,
            patch.object(time, "monotonic") as clock,
        ):
            for second, state in [(0, "DISCONNECTED"), (1, "UNKNOWN"), (2, "DISCONNECTED"),
                                  (15, "CONNECTING"), (18, "DISCONNECTED")]:
                clock.return_value = second
                read.return_value = service.TunnelStatus[state]
                if state == "UNKNOWN":
                    svc.tunnel_ready()
                else:
                    with self.assertRaises(service.TunnelPending):
                        svc.tunnel_ready()
                self.assertEqual(cli.call_count, 1 if second < 18 else 2)
            clock.return_value = 19
            read.return_value = service.TunnelStatus.CONNECTED
            with patch.object(svc.plane, "sync_tunnel_resolv"):
                svc.tunnel_ready()
            self.assertEqual(svc.reconnect.attempts, 0)

    def test_history_counts_real_attempts_not_poll_ticks(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(supervisor, "RUN", Path(folder)),
            patch.object(supervisor, "_last_event", None),
        ):
            for attempts, seconds in ((1, 12), (1, 9), (2, 12)):
                retry = dict(reason="connect_timeout", attempts=attempts,
                             action="connect", seconds=seconds, debug="private")
                supervisor.output("error", "private", recovering=True, retry=retry)
            history = (Path(folder) / "connection-events.json").read_text()
            events = json.loads(history)["events"]
            self.assertEqual([row["retry"]["attempts"] for row in events], [1, 2])
            self.assertNotIn("seconds", history)
            self.assertNotIn("private", history)

    def test_event_history_is_bounded_and_does_not_copy_error_text(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(supervisor, "RUN", Path(folder)),
            patch.object(supervisor, "_last_event", None),
        ):
            for i in range(45):
                supervisor.output(
                    "error" if i % 2 else "running",
                    "never copy a private diagnostic",
                    runtime_id=str(i),
                    recovering=bool(i % 2),
                )
            d = json.loads((Path(folder) / "connection-events.json").read_text())
            self.assertEqual(len(d["events"]), 40)
            self.assertNotIn("private", json.dumps(d))


class AuthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.run = self.root / "run"
        self.run.mkdir()
        self.identity = self.root / "var/lib/cloudflare-warp"
        self.identity.mkdir(parents=True)
        self.cfg = {"main": {"enabled": "0", "organization": "Test-Team"}}
        (self.run / "status.json").write_text(json.dumps(dict(state="preparing", time=time.time())))
        for name, value in [
            ("RUN", self.run),
            ("ROOT", self.root),
            ("read_config", lambda: self.cfg),
        ]:
            p = patch.object(auth, name, value)
            p.start()
            self.addCleanup(p.stop)

    def input(self):
        p = self.run / "auth-input"
        p.write_text("com.cloudflare.warp://test-team.cloudflareaccess.com/auth?token=test-only")
        p.chmod(0o600)
        return p

    def test_existing_registration_never_replaced_by_login_or_token(self):
        (self.identity / "reg.json").write_text("existing private identity")
        p = self.input()
        with patch.object(auth, "cli") as cli:
            with self.assertRaises(ControlError):
                auth.login()
            with self.assertRaises(ControlError):
                auth.register(stage(auth.RUN / "auth-input"))
            cli.assert_not_called()
            self.assertFalse(p.exists())
            self.assertEqual((self.identity / "reg.json").read_text(), "existing private identity")

    def test_running_main_refuses_registration(self):
        self.cfg["main"]["enabled"] = "1"
        with patch.object(auth, "cli") as cli:
            with self.assertRaises(ControlError):
                auth.login()
            cli.assert_not_called()

    def test_first_setup_is_single_owned_flow_and_retry_reuses_it(self):
        with patch.object(auth, "cli") as cli:
            self.assertEqual(auth.login(), "https://test-team.cloudflareaccess.com/warp")
            self.assertEqual(auth.login(), "https://test-team.cloudflareaccess.com/warp")
            self.assertEqual(cli.call_count, 1)
            self.input()
            auth.register(stage(auth.RUN / "auth-input"))
            self.assertEqual(cli.call_count, 2)
            self.assertFalse((self.run / "auth-pending.json").exists())

    def test_timed_out_registration_can_reuse_identity_written_by_current_attempt(self):
        profile = self.identity / "reg.json"
        calls = []

        def cli(*args):
            calls.append(args)
            if args[:2] == ("registration", "new"):
                profile.write_text("synthetic identity created by this request")
                raise auth.subprocess.TimeoutExpired("warp-cli", 30)

        with patch.object(auth, "cli", side_effect=cli):
            self.assertEqual(auth.login(), "https://test-team.cloudflareaccess.com/warp")
            self.assertEqual(auth.login(), "https://test-team.cloudflareaccess.com/warp")
            self.input()
            auth.register(stage(auth.RUN / "auth-input"))
        self.assertEqual([args[1] for args in calls], ["new", "token"])
        self.assertEqual(profile.read_text(), "synthetic identity created by this request")

    def test_pasted_authorization_formats_are_normalized_for_official_client(self):
        host = "test-team.cloudflareaccess.com"
        prefix = f"com.cloudflare.warp://{host}/auth?token="
        claims = {"iss": "https://" + host, "exp": time.time() + 300}

        def jwt():
            payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
            return "e30." + payload + ".synthetic_signature"

        token = jwt()
        escaped = (prefix + token).replace("://", r"\://", 1)
        for value in (
            token,
            f"token={token}';\"",
            prefix + token,
            f"""onclick="location.href = '{escaped}';" """,
            f'<meta http-equiv="refresh" content="0;url={prefix}{token}">',
        ):
            with self.subTest(form=value[:32]):
                self.assertEqual(auth.registration_link(value, "test-team"), prefix + token)

        with patch.object(auth, "cli") as cli:
            auth.login()
            base = auth.RUN / "auth-input"
            for bad, message in (
                (prefix + token + "&another=value", "格式不正确"),
                (prefix + token + "#suffix", "格式不正确"),
                (prefix + token + " " + prefix + "different", "多条授权链接"),
                (prefix.replace(host, "other.cloudflareaccess.com") + token, "团队不一致"),
            ):
                with self.assertRaisesRegex(ControlError, message):
                    auth.register(stage(base, {"token": bad}))
            claims["iss"] = "https://other.cloudflareaccess.com"
            with self.assertRaisesRegex(ControlError, "团队不一致"):
                auth.register(stage(base, {"token": jwt()}))
            claims.update(iss="https://" + host, exp=time.time() - 1)
            with self.assertRaisesRegex(ControlError, "已过期"):
                auth.register(stage(base, {"token": jwt()}))
            self.assertEqual(cli.call_count, 1)
            result = auth.register(stage(base, {"token": f"""onclick="location.href='{escaped}';" """}))
            self.assertTrue(result["registered"])
            cli.assert_called_with("registration", "token", prefix + token)

    def test_changed_or_expired_pending_request_cannot_register(self):
        with patch.object(auth, "cli") as cli:
            auth.login()
            (self.identity / "reg.json").write_text("another identity")
            self.input()
            with self.assertRaises(ControlError):
                auth.register(stage(auth.RUN / "auth-input"))
            self.assertEqual(cli.call_count, 1)

    def test_organization_is_normalized_and_invalid_labels_refused(self):
        self.assertEqual(auth.organization(" Test-Team "), "test-team")
        for value in ["-team", "team-", "https://team", "a.b", None]:
            with self.assertRaises(ControlError):
                auth.organization(value)


if __name__ == "__main__":
    unittest.main()
