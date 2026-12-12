"""The administrator preflight observes prerequisites without enabling or changing them."""

import contextlib
import copy
import io
import json
import runpy
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

LIB = Path(__file__).resolve().parents[1] / "root/usr/lib/routepilot"
sys.path.insert(0, str(LIB))
import ipv6_preflight as preflight
import egress_guard


class IPv6PreflightTests(unittest.TestCase):
    def setUp(self):
        self.vnet = "11111111-1111-4111-8111-111111111111"
        self.cfg = {"main": {
            "backend": "masque", "exit": self.vnet, "ipv6_mode": "block",
            "lan_interfaces": ["br-lan"],
            "ipv6_proxy_exits": json.dumps({self.vnet: ["2606:4700:4700::1111"]}),
        }}
        self.forwarding = "1\n"
        self.addresses = [{"ifname": "br-lan", "addr_info": [
            {"local": "fd12:3456:789a::1", "scope": "global"},
        ]}]
        self.firewall = ("firewall.cfgdefaults=defaults\n"
                         "firewall.cfgdefaults.flow_offloading='0'\n"
                         "firewall.cfgdefaults.flow_offloading_hw='0'\n")
        self.live_offload = False
        self.calls = []
        self.nat_code = 0

    def command(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        # The only allowed nft operation is a syntax/capability check (-c).
        self.assertEqual(kwargs.get("timeout"), 3)
        if argv == ["ip", "-j", "-6", "address", "show"]:
            return SimpleNamespace(stdout=json.dumps(self.addresses), returncode=0)
        if argv == ["uci", "-q", "show", "firewall.@defaults[0]"]:
            return SimpleNamespace(stdout=self.firewall, returncode=0)
        if argv == ["nft", "-c", "-f", "-"]:
            self.assertFalse(kwargs["check"])
            self.assertIn("meta nfproto ipv6", kwargs["data"])
            self.assertNotIn("delete", kwargs["data"])
            return SimpleNamespace(stdout="", returncode=self.nat_code)
        self.fail("preflight attempted a command outside its read-only allowlist")

    @contextlib.contextmanager
    def environment(self, command=None):
        def readonly_file(filename):
            self.assertEqual(filename, "/proc/sys/net/ipv6/conf/all/forwarding")
            return SimpleNamespace(read_text=lambda: self.forwarding)

        with (
            patch.object(preflight, "read_config", return_value=self.cfg) as read,
            patch.object(preflight, "command", side_effect=command or self.command),
            patch.object(preflight, "Path", side_effect=readonly_file),
            patch.object(egress_guard, "offload_active", side_effect=lambda **_: self.live_offload),
        ):
            yield read

    def check(self, proof, identifier):
        return next(row for row in proof["checks"] if row["id"] == identifier)

    def test_ready_is_readonly_and_does_not_require_changing_saved_block_mode(self):
        original = copy.deepcopy(self.cfg)
        with self.environment() as read:
            proof = preflight.inspect_environment()
        self.assertTrue(proof["ok"])
        self.assertEqual(proof["state"], "ready")
        self.assertEqual(len(proof["checks"]), 5)
        self.assertTrue(all(row["ok"] for row in proof["checks"]))
        read.assert_called_once_with(timeout=3)
        self.assertEqual(self.cfg, original)
        self.assertEqual(self.cfg["main"]["ipv6_mode"], "block")
        self.assertEqual(len(self.calls), 3)

    def test_missing_or_unusable_lan_ipv6_is_not_ready(self):
        variants = [[], [{"ifname": "br-lan", "addr_info": []}],
                    [{"ifname": "br-lan", "addr_info": [
                        {"local": "fe80::1", "scope": "link"}]}],
                    [{"ifname": "br-lan", "addr_info": [
                        {"local": "fd12::1", "scope": "global", "tentative": True}]}],
                    [{"ifname": "br-lan", "addr_info": [
                        {"local": "fd12::1", "scope": "global", "dadfailed": True}]}]]
        for addresses in variants:
            with self.subTest(addresses=addresses), self.environment():
                self.addresses = addresses
                proof = preflight.inspect_environment()
            self.assertFalse(proof["ok"])
            self.assertEqual(proof["state"], "needs_setup")
            self.assertFalse(self.check(proof, "lan")["ok"])
        self.cfg["main"]["lan_interfaces"] = ["br-lan", "br-guest"]
        self.addresses = [{"ifname": "br-lan", "addr_info": [
            {"local": "fd12::1", "scope": "global"}]}]
        with self.environment():
            self.assertFalse(self.check(preflight.inspect_environment(), "lan")["ok"])

    def test_address_flags_match_runtime_admission(self):
        from ipv6_plane import usable_lan_address
        for flag in ("tentative", "dadfailed", "deprecated"):
            for field in ({flag: True}, {"flags": [flag]}):
                item = {"scope": "global", "local": "fd12::1", **field}
                self.addresses = [{"ifname": "br-lan", "addr_info": [item]}]
                with self.subTest(field=field), self.environment():
                    self.assertFalse(usable_lan_address(item))
                    self.assertFalse(self.check(preflight.inspect_environment(), "lan")["ok"])

    def test_configured_or_live_offload_is_not_ready(self):
        for option in ("flow_offloading", "flow_offloading_hw"):
            for enabled in ("1", "true", "on", "yes", "enabled"):
                with self.subTest(option=option, enabled=enabled), self.environment():
                    self.firewall = "firewall.cfg=defaults\nfirewall.cfg." + option + "='" + enabled + "'\n"
                    proof = preflight.inspect_environment()
                self.assertFalse(proof["ok"])
                self.assertFalse(self.check(proof, "offload")["ok"])
        self.firewall = "firewall.cfg=defaults\n"
        self.live_offload = True
        with self.environment():
            self.assertFalse(self.check(preflight.inspect_environment(), "offload")["ok"])
        self.live_offload = False
        self.firewall = ""
        with self.environment():
            self.assertFalse(self.check(preflight.inspect_environment(), "offload")["ok"])

    def test_exit_needs_a_matching_address_record_and_supported_backend(self):
        for main in (
            {"ipv6_proxy_exits": "{}"},
            {"ipv6_proxy_exits": "malformed"},
            {"exit": "22222222-2222-4222-8222-222222222222"},
            {"backend": "worker"},
        ):
            with self.subTest(main=main):
                original = self.cfg["main"].copy()
                self.cfg["main"].update(main)
                with self.environment():
                    proof = preflight.inspect_environment()
                self.assertFalse(proof["ok"])
                self.assertFalse(self.check(proof, "exit")["ok"])
                self.cfg["main"] = original

    def test_forwarding_and_nat_failure_are_reported_without_enabling_them(self):
        self.forwarding = "0\n"
        self.nat_code = 1
        with self.environment():
            proof = preflight.inspect_environment()
        self.assertFalse(proof["ok"])
        self.assertFalse(self.check(proof, "forwarding")["ok"])
        self.assertFalse(self.check(proof, "nat66")["ok"])

    def test_missing_commands_and_timeouts_do_not_expose_raw_errors(self):
        secret = "FIXTURE_PRIVATE_COMMAND_OUTPUT"
        for failure in (FileNotFoundError(secret), subprocess.TimeoutExpired("fixture", 3, output=secret)):
            with self.subTest(error=type(failure).__name__), self.environment(command=Mock(side_effect=failure)):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    preflight.main([])
            raw = output.getvalue()
            proof = json.loads(raw)
            self.assertFalse(proof["ok"])
            self.assertIn(proof["state"], ("needs_setup", "unavailable"))
            self.assertNotIn(secret, raw)
            self.assertNotIn("Traceback", raw)
            self.assertLess(len(raw), 4096)

    def test_failed_config_read_returns_unavailable_and_never_runs_commands(self):
        with patch.object(preflight, "read_config", side_effect=OSError("PRIVATE")), patch.object(
            preflight, "command"
        ) as command:
            proof = preflight.inspect_environment()
        self.assertEqual(proof["state"], "unavailable")
        self.assertFalse(proof["ok"])
        self.assertEqual(proof["checks"], [])
        self.assertNotIn("PRIVATE", json.dumps(proof))
        command.assert_not_called()

    def test_main_accepts_no_arguments_and_wrapper_preserves_contract(self):
        with patch.object(preflight, "inspect_environment") as inspect:
            with self.assertRaises(SystemExit):
                preflight.main(["unexpected"])
        inspect.assert_not_called()
        wrapper = LIB.parents[1] / "libexec/routepilot-ipv6-preflight"
        with patch.object(preflight, "main") as main, patch.object(sys, "argv", [str(wrapper)]), patch.object(
            sys, "path", sys.path.copy()
        ):
            runpy.run_path(str(wrapper), run_name="__main__")
        main.assert_called_once_with([])


if __name__ == "__main__":
    unittest.main()
