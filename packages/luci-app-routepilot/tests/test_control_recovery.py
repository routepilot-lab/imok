"""Offline control-path recovery against synthetic nft listings only."""
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "root/usr/lib/routepilot"))
import mplane as plane


def listing(wan):
    return "\n".join(
        rule.removeprefix("insert rule inet fw4 forward ") + f" # handle {index}"
        for index, rule in enumerate(plane.fw4_rule_text([], wan, "rp-host", True).splitlines(), 1)
    )


class ControlRecoveryTests(unittest.TestCase):
    def test_unchanged_table_and_rules_need_no_writes(self):
        self.assertEqual(plane.control_repairs("wan", listing("wan"), plane.control_nat("wan")), "")

    def test_missing_nat_recreated_without_touching_fw4(self):
        text = plane.control_repairs("wan", listing("wan"), None)
        self.assertIn("create table inet routepilot_control", text)
        self.assertIn('oifname "wan" masquerade', text)
        self.assertNotIn("fw4", text)
        self.assertNotIn("delete", text)

    def test_unrecognized_table_and_unidentified_handles_are_not_replaced(self):
        with self.assertRaises(ValueError):
            plane.control_repairs("wan", listing("wan"),
                                  "table inet routepilot_control { chain unrelated { } }")
        with self.assertRaises(ValueError):
            plane.control_repairs("new", listing("old").split(" # handle")[0],
                                  plane.control_nat("old"))

    def test_missing_return_rule_repaired_independently(self):
        rows = listing("wan").splitlines()[0]
        text = plane.control_repairs("wan", rows, plane.control_nat("wan"))
        self.assertEqual(text.count("insert rule"), 1)
        self.assertIn("routepilot-control-return", text)
        self.assertNotIn("delete", text)

    def test_changed_wan_only_replaces_owned_handles(self):
        rows = listing("old") + """
        accept comment "routepilot-device-out" # handle 42
        accept comment "routepilot-worker-control-out" # handle 43
        accept comment "ssr" # handle 44"""
        text = plane.control_repairs("new", rows, plane.control_nat("old"))
        self.assertIn('oifname "new" masquerade', text)
        self.assertIn('oifname "new" accept', text)
        self.assertEqual([line for line in text.splitlines() if "handle" in line],
                         ["delete rule inet fw4 forward handle 1"])
        self.assertNotIn("flush", text)

    def test_check_requires_owned_plane_and_is_rate_limited(self):
        p = plane.Plane()
        with patch.object(plane, "command") as run, patch.object(plane.time, "monotonic") as clock:
            p.ensure_control_firewall()
            run.assert_not_called()
            p.owned = True
            clock.return_value = 15
            run.return_value = SimpleNamespace(stdout='[{"dev":"rp-host"}]')
            self.assertEqual(p.ensure_control_firewall(), "failed")
            clock.return_value = 26
            self.assertIsNone(p.ensure_control_firewall())
            run.assert_called_once()
            run.side_effect = OSError("private diagnostic")
            clock.return_value = 27
            self.assertEqual(p.ensure_control_firewall(), "failed")
            self.assertEqual(run.call_count, 2)

    def test_repair_in_one_transaction_and_retry_after_failed_commit(self):
        p = plane.Plane()
        p.owned = True
        commit = Mock(side_effect=[RuntimeError("private"), None])

        def command(args, **options):
            if args[0] == "ip":
                return SimpleNamespace(stdout='[{"dev":"wan"}]')
            if args[1] == "-a":
                return SimpleNamespace(stdout="")
            if args[1] == "list":
                return SimpleNamespace(returncode=1)
            self.assertEqual(args, ["nft", "-f", "-"])
            commit(options["data"])

        with patch.object(plane, "command", side_effect=command), patch.object(
            plane.time, "monotonic", side_effect=[1, 13]
        ):
            self.assertEqual(p.ensure_control_firewall(), "failed")
            self.assertEqual(p.ensure_control_firewall(), "repaired")
        for call in commit.call_args_list:
            self.assertIn("namespace_nat", call.args[0])
            self.assertIn("routepilot-control-out", call.args[0])
            self.assertIn("routepilot-control-return", call.args[0])
            self.assertNotIn("routepilot-device", call.args[0])
