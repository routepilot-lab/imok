"""Replay stale device forms and legacy recovery with no device or network access."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_v52 import fixture, bt, b, e, gate
import test_endpoint_auto as auto
import settings_write as sw
import masque_config as mc


def device(i, **extra):
    return {
        ".type": "policy",
        "enabled": "1",
        "mode": "global",
        "mac": f"02:00:00:00:00:{i:02x}",
        "ip": f"10.77.50.{i}",
        **extra,
    }


def change(row, **changes):
    return [sw.fields(row), dict(sw.fields(row), **changes)]


class Devices(unittest.TestCase):
    def setUp(self):
        self.values = {
            "main": {".type": "main", "scope": "devices", "enabled": "1"},
            "a": device(1),
            "b": device(2),
        }

    def merge(self, **edits):
        return sw.merge(self.values, edits, "a" * 32, False)

    def test_stale_device_or_old_browser_is_rejected_before_staging(self):
        with fixture(bt.ConfigBackup):
            owner = "a" * 32
            gate.reserve(owner + ":0")
            gate.prepare(owner + ":0")
            before = b.UCI.read_bytes()
            raw = json.dumps({"values": self.values})
            with (
                patch.object(sw, "command", return_value=SimpleNamespace(stdout=raw)),
                patch.object(b, "staged_content", side_effect=AssertionError),
            ):
                for old in [
                    device(3),
                    device(3, ip=device(1)["ip"]),
                    device(3, mac=device(1)["mac"]),
                    {"mode": "global"},
                ]:
                    with self.subTest(old=old), self.assertRaises(b.ControlError):
                        sw.write(
                            dict(
                                owner=owner,
                                epoch="0",
                                update=False,
                                edits={"a": change(old, mode="direct")},
                            )
                        )
                    self.assertEqual(before, b.UCI.read_bytes())

    def test_unchanged_device_keeps_independent_changes(self):
        self.values["a"]["name"] = "new"
        row = self.merge(a=change(device(1), mode="direct"))[1]
        self.assertEqual((row["name"], row["mode"]), ("new", "direct"))

    def test_swap_requires_latest_policy(self):
        self.values["a"]["mode"] = "direct"
        with self.assertRaises(b.ControlError):
            self.merge(a=[sw.fields(device(1)), sw.fields(device(3))])
        self.assertEqual(
            self.merge(a=[sw.fields(self.values["a"]), sw.fields(device(3))])[1]["ip"],
            device(3)["ip"],
        )

    def test_duplicate_active_devices(self):
        for duplicate in (
            device(2),
            device(3, ip=device(2)["ip"]),
            device(3, mac=device(2)["mac"], mode="direct"),
        ):
            with self.subTest(row=duplicate), self.assertRaisesRegex(b.ControlError, "同一设备"):
                self.merge(c=[None, sw.fields(duplicate)])
        self.assertTrue(self.merge(c=[None, sw.fields(device(3))]))
        self.assertTrue(self.merge(c=[None, sw.fields(device(2, enabled="0"))]))

    def test_two_legal_edits_cannot_withdraw_last_proxy(self):
        first = change(device(1), enabled="0")
        self.assertTrue(self.merge(a=first))
        self.values["b"]["enabled"] = "0"
        for last in (first, change(device(1), mode="direct"), [sw.fields(device(1)), None]):
            with self.subTest(last=last), self.assertRaisesRegex(b.ControlError, "至少一条"):
                self.merge(a=last)
        self.assertTrue(self.merge(a=first, b=change(self.values["b"], enabled="1")))
        for main in ({"scope": "lan"}, {"enabled": "0"}):
            self.assertTrue(
                self.merge(a=first, main=[{k: self.values["main"][k] for k in main}, main])
            )

    def test_switch_from_lan_validates_dormant_rows(self):
        self.values["main"]["scope"] = "lan"
        self.values["b"] = device(1)
        self.assertTrue(self.merge(main=[{}, {"dns_cache": "1"}]))
        with self.assertRaises(b.ControlError):
            self.merge(main=[{"scope": "lan"}, {"scope": "devices"}])

    def test_running_device_requires_complete_address_and_valid_id(self):
        for name, row in [("c", device(3, mac="")), ("c", device(3, ip="")), ("x" * 33, device(3))]:
            with self.subTest(name=name, row=row), self.assertRaises(b.ControlError):
                self.merge(**{name: [None, sw.fields(row)]})

    def test_limit_reduction_only_while_offline_or_within_limit(self):
        self.values.update({f"p{i}": device(i) for i in range(3, 11)})
        remove = change(device(1), enabled="0")
        with self.assertRaisesRegex(b.ControlError, "8"):
            self.merge(a=remove)
        self.assertTrue(self.merge(a=remove, b=change(device(2), enabled="0")))
        self.values["main"]["enabled"] = "0"
        self.assertTrue(self.merge(a=remove))

    def test_disallowed_merges_never_stage_or_replace(self):
        with fixture(bt.ConfigBackup):
            owner = "d" * 32
            gate.reserve(owner + ":0")
            gate.prepare(owner + ":0")
            before = b.UCI.read_bytes()
            raw = json.dumps({"values": self.values})
            with (
                patch.object(sw, "command", return_value=SimpleNamespace(stdout=raw)),
                patch.object(b, "staged_content", side_effect=AssertionError),
            ):
                for edits in [
                    {"c": [None, sw.fields(device(2))]},
                    {"a": change(device(1), mode="direct"), "b": change(device(2), enabled="0")},
                ]:
                    with self.assertRaises(b.ControlError):
                        sw.write(dict(owner=owner, epoch="0", update=False, edits=edits))
                    self.assertEqual(before, b.UCI.read_bytes())


class LegacyExit(unittest.TestCase):
    def test_failed_probe_restores_previous_setting(self):
        for explicit in (False, True):
            with self.subTest(explicit=explicit), fixture(auto.Automatic) as a:
                a.main.update(
                    vnet_seoul=a.main["vnet_usa"],
                    expected_seoul=a.main["expected_usa"],
                    expected_default="8.8.4.4",
                )
                if explicit:
                    a.main["exit"] = "seoul"
                else:
                    del a.main["exit"]
                a.outage()
                a.s.plane.probe.return_value = "1.1.1.1"
                self.assertTrue(a.tick())
                self.assertEqual(e.override(), "")
                self.assertFalse(e.TRANSACTION.exists())
                self.assertFalse(e.classify_recovery(a.main)["startup_pause"])
                self.assertEqual(e.read(e.APPLIED)["phase"], "restored")
                self.assertFalse(e.read(e.APPLIED)["connected"])

    def test_explicit_default_and_empty_are_distinct(self):
        main = dict(expected_default="8.8.4.4", expected_seoul="8.8.8.8")
        self.assertEqual(e.baseline(None, main), ("8.8.8.8", "configured"))
        self.assertEqual(e.baseline(None, dict(main, exit="default")), ("8.8.4.4", "configured"))
        with self.assertRaises(ValueError):
            mc.resolve_exit(dict(main, exit=""))
        self.assertEqual(mc.expected_exit(dict(main, exit="", expected_="8.8.8.8")), "")
