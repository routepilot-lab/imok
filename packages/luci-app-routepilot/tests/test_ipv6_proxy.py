"""Scoped dual-stack compilation and actual loopback DNS socket coverage."""

from contextlib import contextmanager
import ipaddress
import json
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "root/usr/lib/routepilot"))
import dns_diagnostics
import dns_runtime
import masque_config
import native

VNET = "22222222-2222-4222-8222-222222222222"
OTHER_VNET = "11111111-1111-4111-8111-111111111111"
EXPECTED = ["2606:4700:4700::1111", "2001:4860:4860::8888"]


class IPv6ProxyCompilationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.rules = Path(self.temp.name)
        (self.rules / "china.txt").write_text("1.0.1.0/24\n")
        (self.rules / "gfw.txt").write_text("example.net\n")
        (self.rules / "whitelist.txt").write_text("example.cn\n")
        self.cfg = {
            "main": {
                "exit": VNET,
                "ipv6_mode": "proxy",
                "ipv6_proxy_exits": json.dumps({VNET: EXPECTED}),
            },
            "policies": [
                {
                    "id": "phone",
                    "enabled": "1",
                    "ip": "10.77.50.100",
                    "mac": "02:00:00:00:00:01",
                    "mode": "global",
                }
            ],
        }

    def tearDown(self):
        self.temp.cleanup()

    def compile(self, **kwargs):
        return masque_config.compile_config(self.cfg, self.rules, **kwargs)

    def test_verified_exit_captures_rotating_ipv6_by_mac_and_preserves_ipv4(self):
        result = self.compile()
        self.assertTrue(result["ipv6_proxy"])
        self.assertEqual(result["ipv6_proxy_expected"], EXPECTED)
        self.assertEqual(result["ipv6_proxy_warning"], "")
        self.assertEqual(result["devices"][0]["ipv6_mode"], "proxy")
        self.assertFalse(result["dns"]["policies"][0]["block_aaaa"])
        self.assertTrue(result["dns"]["policies"][0]["ipv6_proxy"])
        self.assertTrue(result["dns"]["block_aaaa"])
        ipv6 = result["nft"].split("chain device_route6")[1].split("chain ipv6_guard")[0]
        self.assertIn('iifname "br-lan" ether saddr 02:00:00:00:00:01 meta nfproto ipv6', ipv6)
        self.assertNotIn("ip saddr", ipv6)
        self.assertNotIn("ip6 saddr", ipv6)
        self.assertIn("fib daddr type local return", ipv6)
        self.assertIn("::/128, ::1/128, fc00::/7, fe80::/10, ff00::/8", ipv6)
        # No 2000::/3-only match: NAT64 and other nonlocal unicast cannot leak to WAN.
        self.assertNotIn("2000::/3", ipv6)
        self.assertIn("meta mark set (meta mark & 0x00ffffff) | 0x5a000000 return", ipv6)
        self.assertIn("type ipv4_addr", result["nft"])
        self.assertIn("ip saddr 10.77.50.100", result["nft"])
        self.assertIn(
            'ether saddr 02:00:00:00:00:01 meta nfproto ipv6 meta l4proto { tcp, udp } th dport 53 counter redirect to :12100',
            result["nft"],
        )
        self.assertNotIn("meta nfproto ipv6 reject", result["nft"])

    def test_unapproved_exit_and_worker_fall_back_to_block_not_local_direct(self):
        for main in ({"exit": OTHER_VNET}, {"backend": "worker"}):
            with self.subTest(main=main):
                cfg = json.loads(json.dumps(self.cfg))
                cfg["main"].update(main)
                result = masque_config.compile_config(cfg, self.rules)
                self.assertFalse(result["ipv6_proxy"])
                self.assertEqual(result["ipv6_proxy_expected"], [])
                self.assertTrue(result["ipv6_proxy_warning"])
                self.assertEqual(result["devices"][0]["ipv6_mode"], "block")
                self.assertTrue(result["dns"]["policies"][0]["block_aaaa"])
                self.assertFalse(result["dns"]["policies"][0]["ipv6_proxy"])
                self.assertNotIn("chain device_route6", result["nft"])
                self.assertIn("meta nfproto ipv6 reject", result["nft"])

    def test_device_proxy_override_requires_selected_exit_approval(self):
        self.cfg["main"]["ipv6_mode"] = "block"
        self.cfg["policies"][0]["ipv6_mode"] = "proxy"
        result = self.compile()
        self.assertTrue(result["ipv6_proxy"])
        self.assertEqual(result["devices"][0]["ipv6_mode"], "proxy")
        self.cfg["main"]["exit"] = OTHER_VNET
        result = self.compile()
        self.assertFalse(result["ipv6_proxy"])
        self.assertEqual(result["devices"][0]["ipv6_mode"], "block")
        self.assertTrue(result["ipv6_proxy_warning"])

    def test_mixed_mac_choices_and_protection_do_not_cross_device_boundaries(self):
        self.cfg["policies"][0]["egress_guard"] = "1"
        for number, mode in ((2, "block"), (3, "direct")):
            self.cfg["policies"].append(
                dict(
                    self.cfg["policies"][0],
                    id="phone" + str(number),
                    mac=f"02:00:00:00:00:0{number}",
                    ip=f"10.77.50.10{number}",
                    ipv6_mode=mode,
                    egress_guard="0",
                )
            )
        result = self.compile()
        self.assertEqual([d["ipv6_mode"] for d in result["devices"]], ["proxy", "block", "direct"])
        self.assertEqual([p["block_aaaa"] for p in result["dns"]["policies"]], [False, True, False])
        self.assertEqual([p["ipv6_proxy"] for p in result["dns"]["policies"]], [True, False, False])
        capture = result["nft"].split("chain device_route6")[1].split("chain ipv6_guard")[0]
        self.assertIn("02:00:00:00:00:01", capture)
        self.assertNotIn("02:00:00:00:00:02", capture)
        self.assertNotIn("02:00:00:00:00:03", capture)

    def test_ipv4_split_choices_do_not_change_public_ipv6_proxy_contract(self):
        for mode in ("global", "bypass_cn", "gfw", "whitelist"):
            self.cfg["policies"][0]["mode"] = mode
            result = self.compile()
            self.assertTrue(result["ipv6_proxy"])
            self.assertEqual(result["dns"]["policies"][0]["mode"], mode)
        self.cfg["policies"][0]["mode"] = "direct"
        result = self.compile()
        self.assertFalse(result["ipv6_proxy"])
        self.assertEqual(result["devices"][0]["ipv6_mode"], "unmanaged")
        self.assertEqual(result["dns"]["policies"], [])

    def test_waiting_device_has_no_ipv6_capture_or_dns_listener(self):
        result = self.compile(waiting=("phone",))
        self.assertFalse(result["ipv6_proxy"])
        self.assertEqual(result["devices"], [])
        self.assertEqual(result["dns"]["policies"], [])

    def test_lan_mode_uses_selected_lans_without_static_ipv6_source(self):
        self.cfg["main"].update(
            scope="lan",
            lan_interfaces=["br-lan", "br-guest"],
            lan_networks=[
                {"interface": "br-lan", "network": "10.77.50.0/24"},
                {"interface": "br-guest", "network": "192.168.9.0/24"},
            ],
            lan_mode="global",
        )
        result = self.compile()
        self.assertEqual([d["ipv6_mode"] for d in result["devices"]], ["proxy", "proxy"])
        capture = result["nft"].split("chain device_route6")[1].split("chain ipv6_guard")[0]
        for interface in ("br-lan", "br-guest"):
            self.assertIn(f'iifname "{interface}" meta nfproto ipv6', capture)
        self.assertNotIn("ether saddr", capture)
        self.assertNotIn("ip6 saddr", capture)

    def test_ipv6_mss_accounts_for_extra_header_only_when_proxy_is_active(self):
        result = self.compile()
        nft = masque_config.mss_clamp(result["nft"], "masque", 1220)
        self.assertEqual(nft.count("tcp option maxseg size > 1220"), 2)
        self.assertEqual(nft.count("tcp option maxseg size > 1200"), 2)
        self.assertEqual(masque_config.mss_clamp(nft, "masque", 1220), nft)
        self.cfg["main"]["ipv6_mode"] = "block"
        legacy = masque_config.mss_clamp(self.compile()["nft"], "masque", 1220)
        self.assertEqual(legacy.count("tcp flags & syn == syn"), 2)

    def test_approval_input_is_validated_and_never_mutated(self):
        mapping = {VNET: ["2606:4700:4700:0:0:0:0:1111"]}
        normalized = masque_config.normalize_ipv6_proxy_exits(mapping)
        self.assertEqual(normalized, {VNET: [EXPECTED[0]]})
        self.assertEqual(mapping[VNET][0], "2606:4700:4700:0:0:0:0:1111")
        self.assertEqual(masque_config.ipv6_proxy_expected(self.cfg["main"]), EXPECTED)
        invalid = [
            None,
            [],
            "not-json",
            {"bad-id": EXPECTED},
            {VNET.replace("-", ""): EXPECTED},
            {VNET: []},
            {VNET: EXPECTED[0]},
            {VNET: ["1.1.1.1"]},
            {VNET: ["fe80::1"]},
            {VNET: ["fc00::1"]},
            {VNET: ["ff02::1"]},
            {VNET: ["2001:db8::1"]},
            {VNET: ["2606:4700:4700::1111%eth0"]},
            {VNET: ["2606:4700:4700::1111/128"]},
            {VNET: [EXPECTED[0], EXPECTED[0]]},
            '{"' + VNET + '": ["2606:4700:4700::1111"], "' + VNET + '": []}',
            {str(uuid.UUID(int=i + 1)): [EXPECTED[0]] for i in range(9)},
            {VNET: ["2606:4700:4700::" + format(i + 1, "x") for i in range(33)]},
        ]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                masque_config.normalize_ipv6_proxy_exits(value)
        before = json.loads(json.dumps(self.cfg))
        self.compile()
        self.assertEqual(self.cfg, before)


def dns_query(qtype):
    packet = dns_diagnostics.make_query("dual-stack.example.com")
    return packet[:-4] + struct.pack("!HH", qtype, 1)


def serve_dns(port, folder, proxy):
    real_socket, real_runtime = socket.socket, dns_runtime.DNSRuntime

    class LoopbackSocket(real_socket):
        def bind(self, address):
            if address == ("0.0.0.0", 12100):
                address = ("127.0.0.1", port)
            elif address == ("::", 12100):
                address = ("::1", port)
            return super().bind(address)

    def runtime(spec):
        return real_runtime(spec, folder / "control.sock", folder / "state.json")

    def fetch(query, policy, tcp):
        _, name, qtype, end = native.question(query)
        address = "2001:db8::42" if qtype == 28 else "192.0.2.42"
        data = ipaddress.ip_address(address).packed
        response = (
            query[:2]
            + struct.pack("!5H", 0x8180, 1, 1, 0, 0)
            + query[12:end]
            + b"\xc0\x0c"
            + struct.pack("!HHIH", qtype, 1, 60, len(data))
            + data
        )
        return response, time.monotonic(), {name}, [address]

    spec = {
        "cache": False,
        "policies": [
            {"port": 12100, "mark": 0, "ipv6_proxy": proxy, "block_aaaa": not proxy}
        ],
    }
    with (
        patch.object(native.socket, "socket", LoopbackSocket),
        patch.object(dns_runtime, "DNSRuntime", runtime),
        patch.object(native, "fetch_response", fetch),
    ):
        native.run_dns(spec)


@contextmanager
def dns_listener(proxy):
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        with socket.socket(socket.AF_INET6) as ipv6, socket.socket() as ipv4:
            ipv6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            ipv6.bind(("::1", 0))
            port = ipv6.getsockname()[1]
            ipv4.bind(("127.0.0.1", port))
        proc = subprocess.Popen(
            [sys.executable, "-B", __file__, "--serve", str(port), tmp, str(int(proxy))],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 4
            while not (folder / "state.json").exists():
                if proc.poll() is not None:
                    raise RuntimeError(proc.stderr.read().decode())
                if time.monotonic() > deadline:
                    raise TimeoutError("Dual-stack DNS fixture did not start")
                time.sleep(0.01)
            yield port
        finally:
            proc.terminate()
            try:
                proc.communicate(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()


class IPv6DNSListenerTests(unittest.TestCase):
    def setUp(self):
        try:
            with socket.socket(socket.AF_INET6) as probe:
                probe.bind(("::1", 0))
        except OSError:
            self.skipTest("IPv6 loopback is unavailable on this host")

    def exchange(self, port, family, tcp, qtype):
        packet = dns_query(qtype)
        host = "::1" if family == socket.AF_INET6 else "127.0.0.1"
        with socket.socket(family, socket.SOCK_STREAM if tcp else socket.SOCK_DGRAM) as client:
            client.settimeout(2)
            client.connect((host, port))
            if tcp:
                client.sendall(struct.pack("!H", len(packet)) + packet)
                size = struct.unpack("!H", native._recv_exact(client, 2))[0]
                response = native._recv_exact(client, size)
            else:
                client.send(packet)
                response = client.recv(2048)
        self.assertEqual(native.question(packet)[:3], native.question(response, True)[:3])
        return native.answer_addresses(response)[0]

    def test_tcp_udp_ipv6_and_ipv4_share_ports_and_return_aaaa(self):
        with dns_listener(True) as port:
            for family in (socket.AF_INET6, socket.AF_INET):
                for tcp in (False, True):
                    with self.subTest(family=family, tcp=tcp):
                        self.assertEqual(self.exchange(port, family, tcp, 28), ["2001:db8::42"])
                        self.assertEqual(self.exchange(port, family, tcp, 1), ["192.0.2.42"])

    def test_legacy_block_keeps_ipv4_dns_and_filters_aaaa(self):
        with dns_listener(False) as port:
            for tcp in (False, True):
                self.assertEqual(self.exchange(port, socket.AF_INET, tcp, 28), [])
                self.assertEqual(self.exchange(port, socket.AF_INET, tcp, 1), ["192.0.2.42"])
            with socket.socket(socket.AF_INET6) as client:
                client.settimeout(1)
                with self.assertRaises(OSError):
                    client.connect(("::1", port))

    def test_listener_flag_rejects_non_boolean_values(self):
        for value in ("1", "0", 1, 0, None, []):
            with self.subTest(value=value), self.assertRaises(ValueError):
                dns_runtime.DNSRuntime({"policies": [{"port": 12100, "ipv6_proxy": value}]})


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--serve":
        serve_dns(int(sys.argv[2]), Path(sys.argv[3]), bool(int(sys.argv[4])))
    else:
        unittest.main()
