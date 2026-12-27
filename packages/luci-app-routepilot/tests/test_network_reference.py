"""Separate the official reference from actual client-provided dial targets."""

import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_endpoint_auto as fixtures
import endpoint_auto as auto
import endpoint_control as entry
import network_reference as guide

DOC = """## DoH IP
- IPv4 DoH addresses: `162.159.36.1` and `162.159.46.1`
<details>
- IPv4 DoH addresses: `172.64.100.3` and `172.64.101.3`
</details>
## Client ingress
### WireGuard
| IPv4 address | `162.159.193.0/24` |
### MASQUE
| IPv4 address | `162.159.197.0/24` |
<details>
| IPv4 address | `162.159.239.0/24` |
</details>
"""


class Networks(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.Automatic()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.manager = self.case.manager
        self.conf = entry.ROOT / "conf.json"

    def write(self, value):
        self.conf.write_text(
            json.dumps(dict(tunnel_key_data={"tunnel_type": "masque"}, endpoints=[{"v4": value}]))
        )

    def advance(self, seconds=31):
        self.case.now += seconds
        self.manager.poll()

    def test_update_on_client_change_before_daily_interval(self):
        self.write(fixtures.PRIMARY)
        self.manager.poll()
        self.write(fixtures.PORT)
        self.advance(20)
        self.assertEqual(auto.pool()[0], [fixtures.PRIMARY])
        self.advance(11)
        self.assertEqual(auto.pool()[0], [fixtures.PORT])
        self.conf.write_text("{")
        self.advance()
        self.assertEqual(auto.pool()[0], [fixtures.PORT])
        self.write(fixtures.ALT)
        self.advance()
        self.assertEqual(auto.pool()[0], [fixtures.ALT])
        self.assertFalse(self.case.t.calls)

    def test_no_change_no_flash_write(self):
        self.write(fixtures.PRIMARY)
        self.manager.poll()
        with patch.object(entry, "atomic", wraps=entry.atomic) as writer:
            self.conf.write_text(self.conf.read_text() + " ")
            self.advance()
            self.assertNotIn(entry.CACHE, [call.args[0] for call in writer.call_args_list])

    def test_sync_disabled_suppresses_both_refreshes(self):
        entry.CONFIG.write_text(json.dumps(dict(entry.settings(), hours=0)))
        self.write(fixtures.PORT)
        self.case.s.connected_since = 100
        with patch.object(guide.Monitor, "tick") as check:
            self.manager.poll()
            self.case.tick()
            check.assert_not_called()
        self.assertEqual(auto.pool()[0], [fixtures.PRIMARY])

    def test_roles_are_distinct(self):
        self.assertEqual(guide.parse(DOC), guide.DEFAULT)
        self.case.cache(
            "162.159.36.1:443", "162.159.46.1:443", "162.159.193.2:443", fixtures.PRIMARY
        )
        self.assertEqual(auto.pool(), ([fixtures.PRIMARY], [fixtures.ALT]))

    def test_malformed_and_ambiguous_sources_rejected(self):
        for broken in (
            DOC + DOC,
            DOC[:60],
            DOC.replace("162.159.36.1", "127.0.0.1"),
            DOC.replace("162.159.36.1", "162.159.197.2"),
            DOC.replace("162.159.193.0", "162.159.197.0"),
            DOC.replace("162.159.197.0", "0.0.0.0"),
            "x" * 140000,
        ):
            with self.assertRaises(ValueError):
                guide.parse(broken)

    def test_reference_change_cannot_inject_a_new_target(self):
        changed = DOC.replace("162.159.197.0", "162.159.198.0").replace(
            "162.159.46.1", "162.159.46.2"
        )
        with patch.object(guide.mplane, "net", return_value=SimpleNamespace(stdout=changed)) as net:
            guide.refresh()
            self.assertIn(guide.URL, net.call_args.args[0])
            self.assertNotIn("-k", net.call_args.args[0])
        self.assertEqual(auto.pool(), ([fixtures.PRIMARY], []))
        with patch.object(guide.mplane, "net", side_effect=TimeoutError()):
            guide.refresh()
        result = entry.info()["network_reference"]
        self.assertTrue(result["failed"])
        self.assertIn("162.159.46.2", result["doh"])
        self.assertEqual(result["masque"], "162.159.198.0/24")
        self.assertEqual(entry.info()["configured_override"], "")
        self.assertFalse(self.case.t.calls)

    def test_reference_intervals_and_retry(self):
        monitor = guide.Monitor()
        with (
            patch.object(guide.mplane, "net", return_value=SimpleNamespace(stdout=DOC)),
            patch.object(guide.time, "time", return_value=100000),
        ):
            guide.refresh()
        with patch.object(guide.threading, "Thread") as thread:
            with patch.object(guide.time, "time", return_value=100000 + guide.INTERVAL - 1):
                monitor.tick()
                thread.assert_not_called()
            self.case.now += 61
            with patch.object(guide.time, "time", return_value=100000 + guide.INTERVAL):
                monitor.tick()
                thread.return_value.start.assert_called_once()
        monitor = guide.Monitor()
        with (
            patch.object(guide.mplane, "net", side_effect=TimeoutError()),
            patch.object(guide.time, "time", return_value=150000),
        ):
            guide.refresh()
        with patch.object(guide.threading, "Thread") as thread:
            with patch.object(guide.time, "time", return_value=150000 + guide.RETRY - 1):
                monitor.tick()
                thread.assert_not_called()
            self.case.now += 61
            with patch.object(guide.time, "time", return_value=150000 + guide.RETRY):
                monitor.tick()
                thread.return_value.start.assert_called_once()
