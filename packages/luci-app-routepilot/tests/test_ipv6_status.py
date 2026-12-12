"""IPv6 readiness observations remain bound to the same runtime as IPv4 status."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "root/usr/lib/routepilot"))
import supervisor
import endpoint_control


class IPv6StatusTests(unittest.TestCase):
    def test_readiness_and_address_are_published_with_runtime_identity(self):
        service = SimpleNamespace(
            compiled={"devices": [], "exit": "fixture", "ipv6_proxy": True},
            backend="masque", plane=SimpleNamespace(protocol="MASQUE"),
            egress_guard=SimpleNamespace(state="off"),
            ipv6_guard=SimpleNamespace(state="ready"),
            exit_ip="192.0.2.1", ipv6_exit_ip="2606:4700:4700::1111",
            runtime_id="current-runtime",
        )
        with patch.object(supervisor, "output") as output, patch.object(
            endpoint_control, "generation", return_value="endpoint-generation"
        ):
            supervisor.publish_running(
                {"main": {"apply_nonce": "current-nonce"}}, service,
                SimpleNamespace(data={}), [], "", "current-generation", "", "",
            )
        fields = output.call_args.kwargs
        self.assertTrue(fields["ipv6_proxy"])
        self.assertEqual(fields["ipv6_exit_ip"], service.ipv6_exit_ip)
        self.assertEqual(fields["ipv6_guard"], "ready")
        self.assertEqual(fields["runtime_id"], "current-runtime")
        self.assertEqual(fields["generation"], "current-generation")
        self.assertEqual(fields["applied_nonce"], "current-nonce")

    def test_unavailable_exit_warning_is_reported_without_readiness(self):
        service = SimpleNamespace(
            compiled={"devices": [], "exit": "fixture", "ipv6_proxy": False,
                      "ipv6_proxy_warning": "IPv6 出口未登记，保持阻断"},
            backend="masque", plane=SimpleNamespace(protocol="MASQUE"),
            egress_guard=SimpleNamespace(state="off"), exit_ip="192.0.2.1",
            runtime_id="current-runtime",
        )
        with patch.object(supervisor, "output") as output, patch.object(
            endpoint_control, "generation", return_value="endpoint-generation"
        ):
            supervisor.publish_running(
                {"main": {}}, service, SimpleNamespace(data={}), [], "", "generation", "", "",
            )
        fields = output.call_args.kwargs
        self.assertFalse(fields["ipv6_proxy"])
        self.assertEqual(fields["ipv6_exit_ip"], "")
        self.assertEqual(fields["ipv6_guard"], "off")
        self.assertIn("保持阻断", fields["ipv6_proxy_warning"])

    def test_live_probe_failure_takes_precedence_over_compiled_warning(self):
        service = SimpleNamespace(
            compiled={"devices": [], "exit": "fixture", "ipv6_proxy": True,
                      "ipv6_proxy_warning": ""},
            backend="masque", plane=SimpleNamespace(protocol="MASQUE"),
            egress_guard=SimpleNamespace(state="off"), exit_ip="192.0.2.1",
            ipv6_proxy_warning="IPv6 出口核验失败，保持阻断",
            runtime_id="current-runtime",
        )
        with patch.object(supervisor, "output") as output, patch.object(
            endpoint_control, "generation", return_value="endpoint-generation"
        ):
            supervisor.publish_running(
                {"main": {}}, service, SimpleNamespace(data={}), [], "", "generation", "", "",
            )
        self.assertEqual(
            output.call_args.kwargs["ipv6_proxy_warning"], service.ipv6_proxy_warning
        )


if __name__ == "__main__":
    unittest.main()
