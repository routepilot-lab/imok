"""Anonymous Cloudflare route snapshots and real bounded subprocess I/O."""

import copy
import ipaddress
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "root/usr/lib/routepilot"))
import ipv6_route_proof as proof
from public_errors import ControlError

VNET = "22222222-2222-4222-8222-222222222222"
TUNNEL = "33333333-3333-4333-8333-333333333333"
OTHER = "44444444-4444-4444-8444-444444444444"
CLIENT = "55555555-5555-4555-8555-555555555555"
ORIGIN = "8.8.4.4"
TOKEN = "private_fixture_token_" + "t" * 30
CFG = {"token": TOKEN, "account_id": "a" * 32}
TARGETS = ["1.1.1.1", "2606:4700:4700::1111"]


def route(network, number, tunnel=TUNNEL, **extra):
    return dict(id=str(uuid.UUID(int=number)), network=network, tunnel_id=tunnel,
                tun_type="cfd_tunnel", virtual_network_id=VNET, deleted_at=None, **extra)


class BindingTests(unittest.TestCase):
    def setUp(self):
        self.routes = [route("0.0.0.0/0", 1), route("::/0", 2)]
        self.tunnel = {"id": TUNNEL, "status": "healthy", "tun_type": "cfd_tunnel",
                       "deleted_at": None, "name": "untrusted cosmetic name"}
        self.clients = [{"id": CLIENT, "conns": [
            {"client_id": CLIENT, "origin_ip": ORIGIN, "id": str(uuid.uuid4()),
             "opened_at": "2026-11-28T00:00:00Z", "is_pending_reconnect": False}
        ]}]
        self.gets = []
        self.settings = patch.object(proof, "load_settings", return_value=copy.deepcopy(CFG))
        self.settings.start()
        self.addCleanup(self.settings.stop)
        self.api = patch.object(proof, "_get", side_effect=self.get)
        self.api.start()
        self.addCleanup(self.api.stop)

    def get(self, cfg, suffix, query=None, *, deadline):
        self.gets.append((suffix, query, deadline))
        if suffix == "teamnet/routes":
            page = query["page"]
            batch = self.routes[(page - 1) * 50:page * 50]
            return {"result": copy.deepcopy(batch), "result_info": {
                "page": page, "per_page": 50, "count": len(batch), "total_count": len(self.routes)}}
        if suffix == "cfd_tunnel/" + TUNNEL:
            return {"result": copy.deepcopy(self.tunnel)}
        if suffix == "cfd_tunnel/" + TUNNEL + "/connections":
            return {"result": copy.deepcopy(self.clients)}
        raise AssertionError(suffix)

    def read(self):
        return proof.read_binding(VNET, deadline=time.monotonic() + 20)

    def test_routes_connector_and_credentials_are_stable_without_secrets(self):
        before = self.read()
        proof.validate_binding(before, ORIGIN, TARGETS)
        self.assertEqual(before["origin4"], ORIGIN)
        self.assertEqual(before["client_id"], CLIENT)
        self.assertNotIn(TOKEN, json.dumps(before))
        self.assertNotIn(CFG["account_id"], json.dumps(before))
        self.assertEqual(len(before["credential"]), 64)
        self.routes.reverse()
        self.tunnel["name"] = "changed name"
        self.clients[0]["conns"][0].update(id=str(uuid.uuid4()), opened_at="changed")
        self.clients[0]["conns"].append(dict(self.clients[0]["conns"][0], id=str(uuid.uuid4())))
        self.assertEqual(self.read(), before)
        self.assertTrue(any(suffix.endswith("/connections") for suffix, _, _ in self.gets))
        self.assertTrue(all(q["virtual_network_id"] == VNET and q["is_deleted"] == "false"
                            for suffix, q, _ in self.gets if suffix == "teamnet/routes"))

    def test_native_cloudflare_fallback_is_never_approved_without_ipv6_default(self):
        self.routes = self.routes[:1]
        with self.assertRaisesRegex(ControlError, "原生"):
            self.read()

    def test_defaults_must_use_same_tunnel(self):
        self.routes[1]["tunnel_id"] = OTHER
        with self.assertRaisesRegex(ControlError, "同一个"):
            self.read()

    def test_deleted_duplicate_cross_vnet_and_invalid_routes_are_rejected(self):
        baseline = copy.deepcopy(self.routes)
        changes = [
            [baseline[0], dict(baseline[1], deleted_at="2026-11-28T00:00:00Z")],
            baseline + [route("::/0", 3)],
            baseline + [dict(baseline[0])],
            [baseline[0], dict(baseline[1], virtual_network_id=OTHER)],
            [baseline[0], dict(baseline[1], network="2606:4700::1/64")],
            [baseline[0], dict(baseline[1], tun_type="warp_connector")],
        ]
        for changed in changes:
            with self.subTest(changed=changed), self.assertRaises(ControlError):
                self.routes = changed
                self.read()

    def test_health_and_deleted_tunnel_are_required(self):
        for changed in ({"status": "degraded"}, {"status": "down"},
                        {"status": "inactive"}, {"deleted_at": "deleted"},
                        {"id": OTHER}, {"tun_type": "warp_connector"}):
            original = dict(self.tunnel)
            with self.subTest(changed=changed), self.assertRaises(ControlError):
                self.tunnel.update(changed)
                self.read()
            self.tunnel = original

    def test_multi_replica_mixed_clients_and_ambiguous_origins_are_refused(self):
        baseline = copy.deepcopy(self.clients)
        variants = [
            [], baseline + [dict(baseline[0], id=OTHER)],
            [{"id": CLIENT, "conns": []}],
            [{"id": CLIENT, "conns": [{"client_id": OTHER, "origin_ip": ORIGIN}]}],
            [{"id": CLIENT, "conns": [{"client_id": CLIENT, "origin_ip": "10.0.0.1"}]}],
            [{"id": CLIENT, "conns": baseline[0]["conns"] + [
                {"client_id": CLIENT, "origin_ip": "8.8.8.8"}]}],
        ]
        for changed in variants:
            with self.subTest(changed=changed), self.assertRaises(ControlError):
                self.clients = changed
                self.read()

    def test_ipv6_only_connector_requires_its_observed_egress_address(self):
        source = "2607:f130:0:171::45"
        self.clients[0]["conns"] = [{"client_id": CLIENT, "origin_ip": source} for _ in range(4)]
        binding = self.read()
        proof.validate_binding(binding, ORIGIN, TARGETS, ipv6=source)
        for other in (None, TARGETS[1], "2607:f130:0:171::99", "fd00::1"):
            with self.subTest(other=other), self.assertRaises(ControlError):
                proof.validate_binding(binding, ORIGIN, TARGETS, ipv6=other)
        self.routes.append(route("2606:4700:4700::/48", 3, OTHER))
        with self.assertRaisesRegex(ControlError, "更具体"):
            proof.validate_binding(self.read(), ORIGIN, TARGETS, ipv6=source)

    def test_matching_ipv6_does_not_override_a_conflicting_ipv4_origin(self):
        source = "2607:f130:0:171::45"
        self.clients[0]["conns"].append({"client_id": CLIENT, "origin_ip": source})
        with self.assertRaisesRegex(ControlError, "IPv4 出口"):
            proof.validate_binding(self.read(), "8.8.8.8", TARGETS, ipv6=source)

    def test_ipv4_identity_and_actual_dualstack_probe_targets_are_checked(self):
        binding = self.read()
        with self.assertRaisesRegex(ControlError, "IPv4 出口"):
            proof.validate_binding(binding, "8.8.8.8", TARGETS)
        for targets in ([TARGETS[0]], [TARGETS[0], "9.9.9.9"],
                        [TARGETS[0], "fd00::1"], [TARGETS[0], "not-an-ip"]):
            with self.subTest(targets=targets), self.assertRaises(ControlError):
                proof.validate_binding(binding, ORIGIN, targets)

    def test_longest_prefix_override_is_rejected_for_either_probe_family(self):
        for override in ("1.1.1.0/24", "2606:4700:4700::/48"):
            self.routes = [route("0.0.0.0/0", 1), route("::/0", 2), route(override, 3, OTHER)]
            with self.subTest(override=override), self.assertRaisesRegex(ControlError, "更具体"):
                proof.validate_binding(self.read(), ORIGIN, TARGETS)
        self.routes[-1]["tunnel_id"] = TUNNEL
        proof.validate_binding(self.read(), ORIGIN, TARGETS)

    def test_all_pages_are_read_and_route_changes_affect_snapshot(self):
        self.routes += [route(str(ipaddress.IPv4Network((0x0B000000 + i * 256, 24))), i + 10)
                        for i in range(51)]
        before = self.read()
        self.assertEqual(len(before["routes"]), 53)
        self.assertEqual([q["page"] for suffix, q, _ in self.gets if suffix == "teamnet/routes"], [1, 2])
        self.routes[-1]["tunnel_id"] = OTHER
        self.assertNotEqual(self.read(), before)

    def test_bad_pagination_or_truncation_is_never_accepted(self):
        for info in (
            {"page": 2, "per_page": 50, "count": 2, "total_count": 2},
            {"page": 1, "per_page": 20, "count": 2, "total_count": 2},
            {"page": 1, "per_page": 50, "count": True, "total_count": 2},
            {"page": 1, "per_page": 50, "count": 2, "total_count": 401},
            {"page": 1, "per_page": 50, "count": 2, "total_count": 3},
        ):
            with patch.object(proof, "_get", return_value={"result": self.routes, "result_info": info}):
                with self.subTest(info=info), self.assertRaises(ControlError):
                    self.read()

    def test_token_account_origin_and_client_changes_invalidate_stable_binding(self):
        before = self.read()
        for settings in ({**CFG, "token": "x" * 40}, {**CFG, "account_id": "b" * 32}):
            with patch.object(proof, "load_settings", return_value=settings):
                self.assertNotEqual(self.read(), before)
        self.clients[0]["conns"][0]["origin_ip"] = "8.8.8.8"
        self.assertNotEqual(self.read(), before)

    def test_missing_or_invalid_private_credentials_do_not_reach_network(self):
        for cfg in ({}, {**CFG, "token": "x\nInjected: secret"}, {**CFG, "account_id": "bad"}):
            with patch.object(proof, "load_settings", return_value=cfg):
                with self.subTest(cfg=cfg), self.assertRaises(ControlError) as error:
                    self.read()
                self.assertNotIn("secret", str(error.exception))
        self.assertEqual(self.gets, [])


class BoundedAPITests(unittest.TestCase):
    def call(self, body=b'{"success":true,"result":{}}', status=200):
        with patch.object(proof, "_curl", return_value=(status, body)):
            return proof._get(CFG, "teamnet/routes", deadline=time.monotonic() + 1)

    def test_permissions_and_remote_error_text_are_sanitized(self):
        for status in (401, 403):
            with self.subTest(status=status), self.assertRaisesRegex(ControlError, "Read") as error:
                self.call(json.dumps({"message": TOKEN}).encode(), status)
            self.assertNotIn(TOKEN, str(error.exception))
        for body, status in ((b"not-json", 200), (b'{"success":false}', 200),
                             (TOKEN.encode(), 302), (TOKEN.encode(), 500)):
            with self.subTest(status=status), self.assertRaises(ControlError) as error:
                self.call(body, status)
            self.assertNotIn(TOKEN, str(error.exception))

    def fake_curl(self, output, *, sleep=0):
        original = subprocess.Popen
        captured = []
        payload = repr(output) if len(output) < 4096 else "b'x' * " + str(len(output))
        code = ("import sys,time; sys.stdin.buffer.read(); time.sleep(" + repr(sleep)
                + "); sys.stdout.buffer.write(" + payload + ")")
        def spawn(args, **kwargs):
            captured.append((args, kwargs))
            return original([sys.executable, "-c", code], **kwargs)
        return captured, patch.object(proof.subprocess, "Popen", side_effect=spawn)

    def test_real_pipe_round_trip_keeps_token_out_of_argv_and_uses_get_fixed_origin(self):
        captured, mocked = self.fake_curl(b'{"success":true,"result":{}}\n200')
        with mocked:
            result = proof._get(CFG, "teamnet/routes", {"page": 1}, deadline=time.monotonic() + 2)
        self.assertTrue(result["success"])
        args, options = captured[0]
        self.assertNotIn(TOKEN, " ".join(args))
        self.assertEqual(args[:2], ["curl", "-q"])
        self.assertEqual(args[args.index("--header") + 1], "@-")
        self.assertEqual(args[args.index("--request") + 1], "GET")
        self.assertNotIn("--location", args)
        self.assertEqual(args[args.index("--max-redirs") + 1], "0")
        self.assertEqual(args[args.index("--proxy") + 1], "")
        url = urlsplit(args[args.index("--url") + 1])
        self.assertEqual(url.scheme, "https")
        self.assertEqual(url.netloc, "api.cloudflare.com")
        self.assertEqual(parse_qs(url.query), {"page": ["1"]})
        self.assertLessEqual(float(args[args.index("--max-time") + 1]), 2)
        self.assertEqual(options["stderr"], subprocess.DEVNULL)

    def test_stream_limit_is_enforced_without_trusting_content_length(self):
        _, mocked = self.fake_curl(b"x" * (proof.MAX_BODY + 65536))
        with mocked, self.assertRaisesRegex(ControlError, "过大"):
            proof._curl(proof.API + "/accounts/" + CFG["account_id"] + "/teamnet/routes", TOKEN,
                        deadline=time.monotonic() + 2)

    def test_total_deadline_kills_slow_subprocess_and_never_leaks_exceptions(self):
        _, mocked = self.fake_curl(b"\n200", sleep=2)
        started = time.monotonic()
        with mocked, self.assertRaises(ControlError) as error:
            proof._curl(proof.API, TOKEN, deadline=time.monotonic() + 0.1)
        self.assertLess(time.monotonic() - started, 1)
        self.assertNotIn(TOKEN, str(error.exception))
        with patch.object(proof.subprocess, "Popen", side_effect=OSError(TOKEN)):
            with self.assertRaises(ControlError) as error:
                proof._curl(proof.API, TOKEN, deadline=time.monotonic() + 1)
        self.assertNotIn(TOKEN, str(error.exception))

    def test_expired_or_invalid_budget_and_unsafe_endpoint_do_not_spawn(self):
        with patch.object(proof.subprocess, "Popen") as popen:
            for deadline in (0, True, float("nan"), float("inf"), "later"):
                with self.subTest(deadline=deadline), self.assertRaises(ControlError):
                    proof._curl(proof.API, TOKEN, deadline=deadline)
            with self.assertRaises(ControlError):
                proof._get(CFG, "https://attacker.example", deadline=time.monotonic() + 1)
            popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
