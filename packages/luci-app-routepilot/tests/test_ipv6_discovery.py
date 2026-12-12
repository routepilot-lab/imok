"""Auto-read receipts are read-only, race-bound, and never trust native fallback."""

from contextlib import ExitStack, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "root/usr/lib/routepilot"))
import ipv6_discovery as discovery
from public_errors import ControlError

VNET = "22222222-2222-4222-8222-222222222222"
OTHER = "33333333-3333-4333-8333-333333333333"
IP4 = "9.9.9.9"
IP6 = "2607:f130:0:171::10"
TARGET4 = "104.16.132.229"
TARGET6 = "2606:4700::6810:84e5"


def result(text):
    return SimpleNamespace(returncode=0, stdout=text)


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        folder = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.folder = Path(folder)
        self.stack.enter_context(patch.object(discovery, "RUN", self.folder))
        self.cfg = {"main":{"enabled":"1", "backend":"masque", "exit":VNET,
                           "apply_nonce":"nonce", "ipv6_mode":"block"}, "policies":[]}
        self.status = dict(state="running", time=discovery.time.time(), runtime_id="runtime",
                           generation="generation", applied_nonce="nonce", exit=VNET,
                           backend="masque", endpoint_generation="endpoint", exit_ip=IP4)
        self.save_status()
        self.config = self.stack.enter_context(patch.object(discovery, "read_config", side_effect=lambda **kw:self.cfg))
        self.cli = self.stack.enter_context(patch.object(discovery, "cli", side_effect=self.client))
        self.net = self.stack.enter_context(patch.object(discovery, "net", side_effect=self.probe))
        self.proof = SimpleNamespace(read_binding=Mock(return_value={"private":"binding"}), validate_binding=Mock())
        self.stack.enter_context(patch.dict(sys.modules, {"ipv6_route_proof":self.proof}))

    def save_status(self):
        (self.folder / "status.json").write_text(json.dumps(self.status))

    def client(self, *args, **kwargs):
        if args == ("status",):
            return result("Status update: Connected\n")
        if args == ("vnet", "--no-paginate"):
            return result("Currently selected: " + VNET + "\n")
        raise AssertionError("Unexpected CLI mutation: " + repr(args))

    def probe(self, args, **kwargs):
        six = "-6" in args
        return result("ip=" + (IP6 if six else IP4) + "\nwarp=off\n" +
                      discovery.REMOTE_FIELD + (TARGET6 if six else TARGET4) + "\n")

    def known(self):
        self.cfg["main"]["ipv6_proxy_exits"] = {VNET:[IP6]}

    def receipt(self):
        stream = io.StringIO()
        with redirect_stdout(stream):
            discovery.main([])
        return json.loads(stream.getvalue())

    def test_known_approved_address_avoids_api_and_does_not_require_lan_ipv6(self):
        self.known()
        self.proof.read_binding.side_effect = AssertionError("API must not run")
        value = discovery.discover()
        self.assertEqual((value["ok"], value["state"], value["verification"]), (True,"verified","known_address"))
        self.assertEqual((value["vnet"],value["ip"],value["ipv4"]), (VNET,IP6,IP4))
        self.assertEqual(value["runtime_id"],"runtime")
        self.assertEqual(self.cfg["main"]["ipv6_mode"], "block")
        self.assertNotIn("lan_interface", self.cfg["main"])

    def test_new_address_requires_binding_before_and_after_actual_targets(self):
        events = []
        self.proof.read_binding.side_effect = lambda *a,**kw: events.append("binding") or {"private":"binding"}
        self.net.side_effect = lambda *a,**kw: events.append("probe6" if "-6" in a[0] else "probe4") or self.probe(*a,**kw)
        value = discovery.discover()
        self.assertEqual(value["verification"],"cloudflare_route")
        self.assertEqual(events,["binding","probe4","probe6","binding"])
        self.assertEqual(self.proof.validate_binding.call_count,2)
        for validation in self.proof.validate_binding.call_args_list:
            self.assertEqual(validation.args, ({"private":"binding"}, IP4, [TARGET4, TARGET6]))
            self.assertEqual(validation.kwargs, {"ipv6": IP6})
        self.assertNotIn("private",json.dumps(value))

    def test_changed_address_repeats_both_probes_inside_binding_bracket(self):
        self.cfg["main"]["ipv6_proxy_exits"] = {VNET:["2607:f130:0:171::99"]}
        events = []
        self.net.side_effect = lambda *a,**kw: events.append("probe6" if "-6" in a[0] else "probe4") or self.probe(*a,**kw)
        self.proof.read_binding.side_effect = lambda *a,**kw: events.append("binding") or {"private":"binding"}
        self.assertEqual(discovery.discover()["verification"],"cloudflare_route")
        self.assertEqual(events,["probe4","probe6","binding","probe4","probe6","binding"])

    def test_only_strict_fixed_https_probes_and_readonly_cli_commands_are_used(self):
        self.known()
        discovery.discover()
        for call in self.net.call_args_list:
            args = call.args[0]
            self.assertEqual(args[0],"curl")
            self.assertIn("-q",args)
            self.assertEqual(args[args.index("--interface")+1],"if!CloudflareWARP")
            self.assertEqual(args[args.index("--noproxy")+1],"*")
            self.assertEqual(args[args.index("--max-filesize")+1],"4096")
            self.assertEqual(args[-1],discovery.PROBE_URL)
            self.assertNotIn("-k",args)
            self.assertNotIn("-L",args)
            self.assertLessEqual(call.kwargs["timeout"],5)
        self.assertEqual({call.args for call in self.cli.call_args_list},{("status",),("vnet","--no-paginate")})
        self.assertEqual(list(self.folder.iterdir()),[self.folder/"status.json"])

    def test_stale_status_or_worker_backend_rejected_before_probes(self):
        self.status["time"] -= 16
        self.save_status()
        self.assertFalse(self.receipt()["ok"])
        self.net.assert_not_called()
        self.status.update(time=discovery.time.time(), backend="worker")
        self.save_status()
        self.assertFalse(self.receipt()["ok"])
        self.net.assert_not_called()

    def test_selected_vnet_mismatch_never_switches_exit(self):
        self.cli.side_effect = lambda *args,**kwargs: result("Currently selected: " + OTHER) if args[0] == "vnet" else result("Status update: Connected\n")
        self.assertFalse(self.receipt()["ok"])
        self.net.assert_not_called()

    def test_unknown_client_state_is_not_treated_as_connected(self):
        self.cli.return_value = result("Status update: New-format-unknown\n")
        self.cli.side_effect = None
        self.assertFalse(self.receipt()["ok"])
        self.net.assert_not_called()

    def test_observed_ipv4_must_match_fresh_runtime_exit(self):
        self.net.side_effect = lambda args,**kwargs: result("ip=8.8.8.8\n" + discovery.REMOTE_FIELD + TARGET4)
        value = self.receipt()
        self.assertFalse(value["ok"])
        self.assertNotIn("ip",value)
        self.assertEqual(self.net.call_count,1)

    def test_probe_failure_identifies_family_without_exposing_command_output(self):
        self.known()
        for family in (4, 6):
            with self.subTest(family=family):
                def probe(args, **kwargs):
                    self.assertFalse(kwargs["check"])
                    if "-" + str(family) in args:
                        return SimpleNamespace(returncode=7, stdout="private error")
                    return self.probe(args, **kwargs)
                self.net.side_effect = probe
                receipt = self.receipt()
                self.assertFalse(receipt["ok"])
                self.assertIn("IPv" + str(family), receipt["message"])
                self.assertNotIn("private error", receipt["message"])
                self.assertNotIn("ip", receipt)

    def test_native_cloudflare_ipv6_never_becomes_new_server_address(self):
        for flag in ("on","plus",""):
            self.net.side_effect = lambda args,**kwargs: result(self.probe(args).stdout.replace("warp=off", "warp="+flag)) if "-6" in args else self.probe(args)
            value = self.receipt()
            self.assertFalse(value["ok"])
            self.assertNotIn("ip",value)

    def test_denied_api_or_wrong_route_never_returns_usable_autofill(self):
        self.proof.read_binding.side_effect = ControlError("请先保存 Cloudflare 只读令牌。")
        value = self.receipt()
        self.assertFalse(value["ok"])
        self.assertEqual(value["message"],"请先保存 Cloudflare 只读令牌。")
        self.net.assert_not_called()
        self.proof.read_binding.side_effect = None
        self.proof.validate_binding.side_effect = ControlError("当前出口缺少独立的 IPv6 默认路由。")
        value = self.receipt()
        self.assertFalse(value["ok"])
        self.assertNotIn("ip",value)
        self.assertEqual(value["message"],"当前出口缺少独立的 IPv6 默认路由。")
        self.proof.validate_binding.side_effect = ValueError("secret remote metadata")
        self.assertNotIn("secret",json.dumps(self.receipt()))

    def test_binding_race_invalidates_result(self):
        self.proof.read_binding.side_effect = [{"private":"before"},{"private":"after"}]
        self.assertFalse(self.receipt()["ok"])

    def test_runtime_and_saved_approval_races_invalidate_result(self):
        self.known()
        original = self.probe
        def race(args, **kwargs):
            if "-6" in args:
                self.status["generation"] = "new-generation"
                self.save_status()
            return original(args,**kwargs)
        self.net.side_effect = race
        self.assertFalse(self.receipt()["ok"])
        self.status["generation"] = "generation"
        self.save_status()
        def approval_race(args, **kwargs):
            if "-6" in args:
                self.cfg["main"]["ipv6_proxy_exits"][VNET].append("2607:f130:0:171::20")
            return original(args,**kwargs)
        self.net.side_effect = approval_race
        self.assertFalse(self.receipt()["ok"])

    def test_saved_nonce_race_and_after_probe_vnet_race_rejected(self):
        self.known()
        count = 0
        def client_race(*args,**kwargs):
            nonlocal count
            if args[0] == "vnet":
                count += 1
                if count == 2:
                    return result("Currently selected: " + OTHER)
            return self.client(*args,**kwargs)
        self.cli.side_effect = client_race
        self.assertFalse(self.receipt()["ok"])
        self.cli.side_effect = self.client
        self.config.side_effect = [{"main":dict(self.cfg["main"])}, {"main":dict(self.cfg["main"],apply_nonce="new-nonce")}]
        self.assertFalse(self.receipt()["ok"])

    def test_malformed_or_nonpublic_trace_and_remote_targets_rejected(self):
        self.known()
        for text in ("ip=::1\n"+discovery.REMOTE_FIELD+TARGET6,
                     "ip="+IP6+"\nip="+IP6+"\n"+discovery.REMOTE_FIELD+TARGET6,
                     "ip="+IP6+"\n"+discovery.REMOTE_FIELD+"fe80::1"):
            self.net.side_effect = lambda args,**kw: result(text) if "-6" in args else self.probe(args)
            self.assertFalse(self.receipt()["ok"])

    def test_whole_deadline_and_argument_errors_are_sanitized(self):
        with patch.object(discovery.time,"monotonic",side_effect=[1,22]):
            value = self.receipt()
        self.assertFalse(value["ok"])
        self.net.assert_not_called()
        out = io.StringIO()
        with redirect_stdout(out):
            discovery.main(["untrusted-value"])
        self.assertNotIn("untrusted-value",out.getvalue())
        self.net.side_effect = RuntimeError("sensitive remote body")
        self.known()
        self.assertNotIn("sensitive",json.dumps(self.receipt()))


if __name__ == "__main__":
    unittest.main()
