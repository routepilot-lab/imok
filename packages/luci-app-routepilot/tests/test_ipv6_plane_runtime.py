"""Dual-stack routing invariants, lifecycle, and independent IPv6 leak protection."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "root/usr/lib/routepilot"))
import egress_guard
import ipv6_plane as six
import mplane
import service

IP = "2607:f130:0:171::5c31:303"
MAC = "02:11:22:33:44:55"


def reply(stdout="", returncode=0):
    return SimpleNamespace(stdout=stdout, returncode=returncode)


def config():
    return {"main": {"enabled": "1", "scope": "devices", "ipv6_mode": "proxy", "lan_interface": "br-lan"},
            "policies": [{"id": "phone", "mac": MAC, "ip": "192.168.8.2", "enabled": "1", "mode": "global"}]}


def nft_state(*, redundant_ipv6=False):
    # Linux nft1.0.6 readback omits nfproto before reject with icmpv6.
    def match(source, key, operator, value):
        return {"match": {"op":operator, "left":{source:{"key":key}}, "right":value}}
    ipv6 = match("meta", "nfproto", "==", "ipv6")
    base = {"family":"inet", "table":"routepilot_forward"}
    return {"nftables": [
        {"chain":dict(base, name="ipv6_guard", type="filter", hook="forward", prio=-6, policy="accept")},
        {"chain":dict(base, name="ipv6_nat", type="nat", hook="postrouting", prio=99, policy="accept")},
        {"rule":dict(base, chain="ipv6_guard", expr=[match("meta","iifname","==",six.PEER),
            *([ipv6] if redundant_ipv6 else []), match("meta","oifname","!=",six.TUN),
            {"reject":{"type":"icmpv6", "expr":"admin-prohibited"}}])},
        {"rule":dict(base, chain="ipv6_guard", expr=[match("meta","iifname","==",six.TUN),ipv6,
            match("meta","oifname","==",six.PEER),match("ct","state","!=",{"set":["established","related"]}),{"drop":None}])},
        {"rule":dict(base, chain="ipv6_nat", expr=[match("meta","iifname","==",six.PEER),ipv6,
            match("meta","oifname","==",six.TUN),{"masquerade":None}])},
    ]}


class GuardTests(unittest.TestCase):
    def test_device_selector_does_not_depend_on_privacy_ipv6_or_dhcp_ipv4(self):
        cfg = config()
        first = six.proxy_selectors(cfg)
        cfg["policies"][0]["ip"] = "192.168.8.200"
        self.assertEqual(six.proxy_selectors(cfg), first)
        self.assertEqual(first, (f'iifname "br-lan" ether saddr {MAC}',))

    def test_explicit_direct_and_master_off_do_not_capture(self):
        cfg = config()
        cfg["policies"][0]["ipv6_mode"] = "direct"
        self.assertEqual(six.proxy_selectors(cfg), ())
        cfg["main"].update(scope="lan", lan_mode="direct")
        self.assertEqual(six.proxy_selectors(cfg), ())
        cfg["main"].update(enabled="0", lan_mode="global")
        self.assertEqual(six.proxy_selectors(cfg), ())

    def test_boot_parser_preserves_whole_lan_direct(self):
        exported = "config main 'main'\n option enabled '1'\n option scope 'lan'\n option lan_mode 'direct'\n option ipv6_mode 'proxy'\n"
        with patch.object(egress_guard, "command", return_value=reply(exported)):
            self.assertEqual(six.proxy_selectors(egress_guard.boot_config()), ())

    def test_legacy_config_adds_no_firewall_commands(self):
        cfg = config()
        cfg["main"].pop("ipv6_mode")
        with tempfile.TemporaryDirectory() as tmp, patch.object(six, "OWNER", Path(tmp)/"owner"), patch.object(six, "command") as cmd:
            six.IPv6Guard().configure(cfg)
            cmd.assert_not_called()

    def test_guard_starts_closed_and_block_expires_lease_not_the_table(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(six, "OWNER", Path(tmp)/"owner"), patch.object(six, "command", return_value=reply()) as cmd:
            guard = six.IPv6Guard()
            guard._present = Mock(return_value=False)
            guard.configure(config())
            self.assertEqual(guard.state, "blocking")
            self.assertNotIn("add element", cmd.call_args.kwargs["data"])
            guard.state = "ready"
            guard.block()
            self.assertEqual(cmd.call_args.kwargs["data"], f"flush set inet {six.GUARD_TABLE} ready\n")
            self.assertTrue(six.OWNER.exists())
            self.assertTrue(guard.active)

    def test_ipv6_dns_needs_dnat_and_readiness_even_without_ipv4_guard(self):
        text = six.guard_rules(six.proxy_selectors(config()))
        self.assertIn("priority -16", text)
        self.assertIn('oifname "rp-host" return', text)
        self.assertNotIn('oifname "eth1"', text)
        self.assertIn("ct status dnat meta mark set", text)
        self.assertIn("meta mark & 0xff000000 @ready return", text)
        self.assertLess(text.index("ip6 daddr"), text.index('oifname "rp-host"'))

    def test_readiness_rejects_offload_and_missing_early_boot_gate(self):
        guard = six.IPv6Guard()
        guard.selectors, guard.state = ("selected",), "ready"
        boot = Mock()
        boot.is_symlink.return_value = True
        boot.resolve.return_value = Path("/etc/init.d/routepilot-egress-guard")
        with patch.object(egress_guard, "BOOT_LINK", boot), patch.object(egress_guard, "offload_active", return_value=True), patch.object(six, "command") as cmd:
            with self.assertRaisesRegex(ValueError, "流量卸载"):
                guard.allow()
            self.assertEqual(guard.state, "blocking")
            self.assertNotIn("add element", cmd.call_args.kwargs["data"])
        boot.is_symlink.return_value = False
        with patch.object(egress_guard, "BOOT_LINK", boot):
            with self.assertRaisesRegex(ValueError, "早期"):
                guard.allow()


class NamespaceTests(unittest.TestCase):
    def host(self, args, **kwargs):
        if args[:6] == ["ip", "-j", "-6", "route", "show", "table"]:
            return reply("[]")
        if args[:5] == ["ip", "-j", "-6", "addr", "show"]:
            return reply("[]")
        if args[0] == "sysctl":
            return reply("1\n")
        return reply()

    def test_only_owned_ula_and_namespace_return_policy_are_added(self):
        host = Mock(side_effect=self.host)
        net = Mock(side_effect=lambda args, **kwargs: reply("") if args[0] == "ip" else reply())
        six.ensure_namespace(host, net)
        host_calls = [call.args[0] for call in host.call_args_list]
        self.assertIn(["ip", "-6", "address", "replace", six.HOST_ADDRESS+"/126", "dev", "rp-host", "nodad"], host_calls)
        self.assertFalse(any("route" in row and "default" in row for row in host_calls))
        self.assertFalse(any(row[0] == "sysctl" and "-w" in row for row in host_calls))
        ns_calls = [call.args[0] for call in net.call_args_list]
        self.assertIn(["ip", "-6", "rule", "add", "pref", str(six.RETURN_PRIORITY), "iif", "CloudflareWARP", "lookup", str(six.RETURN_TABLE)], ns_calls)
        self.assertIn(["ip", "-6", "route", "replace", "default", "via", six.HOST_ADDRESS, "dev", "rp-client", "table", str(six.RETURN_TABLE)], ns_calls)

    def test_overlapping_host_route_fails_before_any_writes(self):
        def host(args, **kwargs):
            return reply(json.dumps([{"dst": str(six.NETWORK), "dev": "other"}]))
        host = Mock(side_effect=host)
        net = Mock()
        with self.assertRaisesRegex(ValueError, "重叠"):
            six.ensure_namespace(host, net)
        self.assertEqual(host.call_count, 1)
        net.assert_not_called()

    def test_namespace_nat66_cannot_fall_back_through_control_peer(self):
        text = six.namespace_rules("table inet routepilot_forward {\n}\n")
        self.assertIn('iifname "rp-client" meta nfproto ipv6 oifname != "CloudflareWARP" reject', text)
        self.assertIn('iifname "rp-client" meta nfproto ipv6 oifname "CloudflareWARP" masquerade', text)
        self.assertIn('ct state != { established, related } drop', text)

    def test_forwarding_readback_requires_return_rule_route_and_nat66(self):
        def read(args, **kwargs):
            if "rule" in args:
                return reply(f"{six.RETURN_PRIORITY}: from all iif {six.TUN} lookup {six.RETURN_TABLE}\n")
            if "route" in args:
                return reply(f"default via {six.HOST_ADDRESS} dev {six.PEER} metric 1024\n")
            return reply(json.dumps(nft_state()))
        six.verify_namespace(read)
        def missing_nat(args, **kwargs):
            if args[0] == "nft":
                state = nft_state()
                state["nftables"].pop()
                return reply(json.dumps(state))
            return read(args, **kwargs)
        with self.assertRaisesRegex(RuntimeError, "地址转换"):
            six.verify_namespace(missing_nat)
        def missing_return(args, **kwargs):
            return reply("") if "rule" in args else read(args, **kwargs)
        with self.assertRaisesRegex(RuntimeError, "返回规则"):
            six.verify_namespace(missing_return)

    def test_nft_semantic_readback_accepts_implied_ipv6_and_reordered_state_set(self):
        self.assertTrue(six._forwarding_rules_verified(nft_state()))
        state = nft_state(redundant_ipv6=True)
        state["nftables"][3]["rule"]["expr"][-2]["match"]["right"]["set"].reverse()
        self.assertTrue(six._forwarding_rules_verified(state))

    def test_nft_semantic_readback_rejects_wrong_hooks_extra_accept_and_ipv4_reject(self):
        state = nft_state()
        state["nftables"][0]["chain"]["hook"] = "input"
        self.assertFalse(six._forwarding_rules_verified(state))
        state = nft_state()
        state["nftables"][2]["rule"]["expr"][-1]["reject"]["type"] = "icmp"
        self.assertFalse(six._forwarding_rules_verified(state))
        state = nft_state()
        state["nftables"].insert(2, {"rule":{"family":"inet", "table":"routepilot_forward", "chain":"ipv6_guard", "expr":[{"accept":None}]}})
        self.assertFalse(six._forwarding_rules_verified(state))

    def test_probe_is_bound_to_tun_and_rejects_native_cloudflare_ipv6(self):
        plane = mplane.Plane()
        plane.ipv6_enabled = True
        with patch.object(mplane, "warp_has_ipv6", return_value=True), patch.object(mplane, "net", return_value=reply("ip="+IP+"\n")) as net:
            self.assertEqual(plane.probe_ipv6([IP]), IP)
            args = net.call_args.args[0]
            self.assertIn("-6", args)
            self.assertIn("if!CloudflareWARP", args)
            net.return_value = reply("ip=2606:4700:1234::1\n")
            with self.assertRaisesRegex(ValueError, "不属于"):
                plane.probe_ipv6([IP])

    def test_lan_prerequisite_is_read_only_and_accepts_ula(self):
        cmd = Mock(return_value=reply(json.dumps([{"addr_info": [{"scope": "link", "local": "fe80::1"}]}])))
        with self.assertRaisesRegex(ValueError, "未修改"):
            six.require_lan_ipv6(config()["main"], cmd)
        self.assertTrue(all("replace" not in c.args[0] and "-w" not in c.args[0] for c in cmd.call_args_list))
        def usable(args, **kwargs):
            return reply("1") if args[0] == "sysctl" else reply(json.dumps([{"addr_info": [{"scope": "global", "local": "fd12:3456::1"}]}]))
        six.require_lan_ipv6(config()["main"], usable)

    def test_only_selected_neighbor_conntracks_are_invalidated(self):
        execute = Mock(return_value=reply(json.dumps([
            {"dev": "br-lan", "lladdr": MAC, "dst": "fd12::2"},
            {"dev": "br-lan", "lladdr": "02:ff:ff:ff:ff:ff", "dst": "fd12::3"},
        ])))
        net = Mock()
        six.clear_selected_conntrack([{"ipv6_mode":"proxy","mode":"global","scope":"device","lan_interface":"br-lan","mac":MAC}], execute, net)
        net.assert_called_once_with(["conntrack", "-D", "-f", "ipv6", "-s", "fd12::2"], check=False)


class LifecycleTests(unittest.TestCase):
    def test_ipv6_policy_priority_conflict_is_not_overwritten(self):
        with patch.object(service, "command", return_value=reply(f"{service.PRIORITY}: from all lookup 123\n")) as cmd:
            with self.assertRaisesRegex(ValueError, "占用"):
                service.ensure_policy_rule("-6")
            self.assertEqual(cmd.call_args.args[0], ["ip", "-6", "rule", "show"])

    def test_ipv6_probe_failure_keeps_independent_gate_closed_and_ipv4_service(self):
        svc = service.Service()
        svc.egress_guard = Mock(selectors=("protected phone",))
        svc.ipv6_guard = Mock(active=True)
        svc.compiled = {"ipv6_proxy":True,"ipv6_proxy_expected":[IP]}
        svc.runtime_id = "test"
        svc.plane = Mock()
        svc.plane.probe_ipv6.side_effect = RuntimeError("unreachable")
        svc.ipv6_verified_at = 0
        with tempfile.TemporaryDirectory() as tmp, patch.object(service, "RUN", Path(tmp)):
            (Path(tmp)/"dns-state.json").write_text(json.dumps({"state":"running","runtime_id":"test","time":service.time.time()}))
            self.assertFalse(svc.confirm_egress_ready())
        svc.ipv6_guard.block.assert_called_once()
        svc.ipv6_guard.allow.assert_not_called()
        svc.egress_guard.allow.assert_called_once_with()
        self.assertIsNotNone(svc.compiled)
        self.assertIn("IPv4 保留", svc.ipv6_proxy_warning)

    def test_owned_dns6_cleanup_handles_removed_and_rotated_clients(self):
        with patch.object(service, "command") as cmd:
            service.clear_ipv6_dns_redirects()
        self.assertEqual(cmd.call_count, 16)
        for row in cmd.call_args_list:
            self.assertIn("ipv6", row.args[0])
            self.assertIn("--dst-nat", row.args[0])
            self.assertIn("--reply-port-src", row.args[0])
            self.assertNotIn("-s", row.args[0])
            self.assertNotIn("-F", row.args[0])

    def test_unknown_status_ipv6_failure_preserves_ipv4_renewal_deadline(self):
        svc = service.Service()
        svc.egress_guard = Mock(selectors=("protected phone",))
        svc.egress_guard.renewal_deadline.return_value = 100
        svc.ipv6_guard = Mock(active=True)
        svc.ipv6_guard.renewal_deadline.return_value = 100
        svc.compiled = {"vnet":"selected", "ipv6_proxy":True,"ipv6_proxy_expected":[IP]}
        svc.runtime_id = "test"
        svc.unknown_since = 1
        svc.verify_unknown_exit = Mock()
        svc.plane = Mock()
        svc.plane.probe_ipv6.side_effect = RuntimeError("IPv6 unavailable")
        with tempfile.TemporaryDirectory() as tmp, patch.object(service,"RUN",Path(tmp)), patch.object(service.time,"monotonic",return_value=10):
            (Path(tmp)/"dns-state.json").write_text(json.dumps({"state":"running","runtime_id":"test","time":service.time.time()}))
            self.assertFalse(svc.confirm_egress_ready())
        svc.egress_guard.allow.assert_called_once_with(deadline=16)
        svc.verify_unknown_exit.assert_called_once_with("selected", "", timeout=4)
        svc.ipv6_guard.allow.assert_not_called()

    def test_missing_namespace_nat_blocks_ipv6_even_after_successful_tun_probe(self):
        svc = service.Service()
        svc.egress_guard = Mock(selectors=())
        svc.ipv6_guard = Mock(active=True)
        svc.compiled = {"ipv6_proxy":True,"ipv6_proxy_expected":[IP]}
        svc.runtime_id = "test"
        svc.plane = Mock()
        svc.plane.probe_ipv6.return_value = IP
        svc.plane.check_ipv6.side_effect = RuntimeError("NAT66 removed")
        with tempfile.TemporaryDirectory() as tmp, patch.object(service,"RUN",Path(tmp)):
            (Path(tmp)/"dns-state.json").write_text(json.dumps({"state":"running","runtime_id":"test","time":service.time.time()}))
            self.assertFalse(svc.confirm_egress_ready())
        svc.ipv6_guard.allow.assert_not_called()
        svc.ipv6_guard.block.assert_called_once()

    def test_dns_unready_does_not_open_ipv6_when_ipv4_protection_is_off(self):
        svc = service.Service()
        svc.egress_guard = Mock(selectors=())
        svc.ipv6_guard = Mock(active=True)
        svc.compiled = {"ipv6_proxy":True,"ipv6_proxy_expected":[IP]}
        with tempfile.TemporaryDirectory() as tmp, patch.object(service,"RUN",Path(tmp)):
            self.assertFalse(svc.confirm_egress_ready())
        svc.ipv6_guard.block.assert_called_once()
        svc.ipv6_guard.allow.assert_not_called()

    def test_withdraw_does_not_delete_independent_ipv6_gate(self):
        svc = service.Service()
        svc.egress_guard = Mock()
        svc.ipv6_guard = Mock(active=True)
        svc.dns = Mock()
        with tempfile.TemporaryDirectory() as tmp, patch.object(service,"RUN",Path(tmp)), patch.object(svc,"_remove_ipv6_routes",return_value=True), patch.object(service,"command") as cmd:
            self.assertTrue(svc.withdraw())
        svc.ipv6_guard.block.assert_called_once()
        self.assertFalse(any(six.GUARD_TABLE in str(c) for c in cmd.call_args_list))


if __name__ == "__main__":
    unittest.main()
