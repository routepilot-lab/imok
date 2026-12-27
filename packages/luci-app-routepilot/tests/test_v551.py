"""Offline regressions for cross-page scope edits and lost entry receipts."""

import json
import shlex
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_v55 import b, bt, device, fixture, gate, sw, change
from test_v52 import manual, e
from test_request_binding import put
import control
import lan_discovery

HOME = dict(name="br-lan", network="10.77.50.0/24", up=True)
GUEST = dict(name="br-guest", network="10.77.60.0/24", up=True)


class ScopeWrites(unittest.TestCase):
    def setUp(self):
        self.main = {
            ".type": "main",
            "scope": "devices",
            "enabled": "1",
            "lan_interfaces": ["br-lan", "br-guest"],
        }
        self.values = {"main": self.main, "home": device(1)}
        self.guest = device(2, ip="10.77.60.2")
        self.narrow = {"main": change(self.main, lan_interfaces=["br-lan"])}
        self.join = {"guest": [None, sw.fields(self.guest)]}
        self.live = [HOME, GUEST]

    def save(self, edits, reject=False, update=False):
        with fixture(bt.ConfigBackup) as env:
            owner = "a" * 32
            b.UCI.write_text(b.render([{".name": k, **v} for k, v in self.values.items()]))
            gate.reserve(owner + ":0")
            gate.prepare(owner + ":0")
            before = b.UCI.read_bytes()
            with (
                patch.object(
                    sw,
                    "command",
                    return_value=SimpleNamespace(stdout=json.dumps({"values": self.values})),
                ),
                patch.object(b, "command", side_effect=env.fake_uci),
                patch.object(lan_discovery, "lan_interfaces", return_value=self.live)
                if self.live is not None
                else patch.object(lan_discovery, "command", side_effect=TimeoutError),
            ):
                data = dict(owner=owner, epoch="0", update=update, edits=edits)
                if reject:
                    with self.assertRaisesRegex(b.ControlError, "LAN|网段"):
                        sw.write(data)
                    self.assertEqual(b.UCI.read_bytes(), before)
                    return
                self.assertTrue(sw.write(data)["saved"])
                values = {}
                for line in b.UCI.read_text().splitlines():
                    op, key, val = shlex.split(line)
                    if op == "config":
                        row = values[val] = {".type": key}
                    elif op == "list":
                        row.setdefault(key, []).append(val)
                    else:
                        row[key] = val
                self.values = values

    def test_narrow_then_add(self):
        self.save(self.narrow)
        self.save(self.join, reject=True)
        self.save({"more": [None, sw.fields(device(3))]})

    def test_add_then_narrow(self):
        self.save(self.join)
        self.save(self.narrow, reject=True)
        self.save({**self.narrow, "guest": change(self.guest, enabled="0")})

    def test_inactive_and_whole_lan(self):
        self.main["scope"] = "lan"
        self.save(self.join)
        self.save(self.narrow)
        self.save({"main": [{"scope": "lan"}, {"scope": "devices"}]}, reject=True)
        self.live = []
        self.save({"main": [{"enabled": "1"}, {"enabled": "0"}]})
        self.save({"main": [{"scope": "lan"}, {"scope": "devices"}]})

    def test_missing_down_overlapping_and_reserved(self):
        for live in (
            [HOME],
            [HOME, dict(GUEST, up=False)],
            [HOME, dict(GUEST, network="10.77.50.128/25")],
            [HOME, dict(GUEST, network="10.254.239.0/24")],
        ):
            with self.subTest(live=live):
                self.live = live
                self.save({}, reject=True)
        self.live = []
        self.main["scope"] = "lan"
        self.save({}, reject=True)
        self.save({}, update=True)

    def test_local_discovery_failure_does_not_commit(self):
        self.live = None
        self.save(self.join, reject=True)

    def test_enable_and_legacy_apply_share_checks(self):
        cfg = dict(main=self.main, policies=[dict(self.values["home"], id="home")])
        with (
            patch.object(control, "read_config", return_value=cfg),
            patch.object(control, "lan_interfaces", return_value=[HOME]),
            patch.object(control, "guard_scope", return_value=False),
            patch.object(control, "boot_config", return_value={}),
            patch.object(control, "command", side_effect=AssertionError),
        ):
            for call in (control._apply_settings, lambda: control._set_enabled("enable")):
                with self.assertRaisesRegex(b.ControlError, "LAN"):
                    call()


class Receipt(unittest.TestCase):
    def test_readback_identifies_saved_pending_and_rebases(self):
        with fixture(manual.Endpoints):
            e.store_preferences(dict(mode="auto", hours=24, revision="initial"))
            tag = e.preference_tag(e.settings())
            e.save(put(e.INPUT, "a" * 32, dict(mode="preserve", base=tag)))
            info = e.info()
            self.assertTrue(info["pending"])
            self.assertEqual(info["settings"]["revision"], "a" * 32)
            data = dict(mode="auto", recovery=True, base=tag)
            with self.assertRaisesRegex(e.ControlError, "过旧"):
                e.save(put(e.INPUT, "b" * 32, data))
            data.update(base=info["preference_tag"])
            self.assertTrue(e.save(put(e.INPUT, "c" * 32, data))["saved"])
