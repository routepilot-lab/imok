import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "root/usr/lib/routepilot"))

import recovery_watch as rw


def local(hour, yday=100):
    return time.struct_time((2026, 4, 10, hour, 5, 0, 4, yday, 0))


class RecoveryWatchTests(unittest.TestCase):
    def setUp(self):
        self.clock = [0.0]
        patcher = patch.object(rw, "monotonic", side_effect=lambda: self.clock[0])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_deadline_starts_at_first_degraded_sample_and_is_not_reset_by_repeats(self):
        watch = rw.RecoveryWatch()
        watch.degraded()
        self.clock[0] = 59
        watch.degraded()
        self.assertFalse(watch.due())
        self.clock[0] = 60
        self.assertTrue(watch.due())

    def test_escalations_back_off_until_a_healthy_run(self):
        watch = rw.RecoveryWatch()
        limits = []
        for _ in range(6):
            watch.degraded()
            limits.append(watch.limit)
            watch.escalated()
        self.assertEqual(limits, [60, 120, 240, 480, 900, 900])
        watch.healthy()
        self.assertEqual(watch.limit, rw.STALL_SECONDS)
        self.assertFalse(watch.due())

    def test_restart_keeps_backoff_but_opens_a_new_window(self):
        watch = rw.RecoveryWatch()
        watch.degraded()
        watch.escalated()
        watch.degraded()
        watch.restarted()
        self.assertIsNone(watch.since)
        self.assertEqual(watch.limit, 120)


class DailyRebuildTests(unittest.TestCase):
    def setUp(self):
        self.clock = [0.0]
        self.now = local(4)
        p1 = patch.object(rw, "monotonic", side_effect=lambda: self.clock[0])
        p2 = patch.object(rw.time, "localtime", side_effect=lambda *a: self.now)
        p3 = patch("traffic_observer.refresh_timezone", return_value=True)
        for p in (p1, p2, p3):
            p.start()
            self.addCleanup(p.stop)

    def test_rebuilds_once_in_the_quiet_hour_after_minimum_child_age(self):
        daily = rw.DailyRebuild()
        child = object()
        self.assertFalse(daily.due(True, child))  # first sighting starts the age clock
        self.clock[0] = rw.REBUILD_MIN_CHILD_AGE - 1
        self.assertFalse(daily.due(True, child))
        self.clock[0] = rw.REBUILD_MIN_CHILD_AGE
        self.assertTrue(daily.due(True, child))
        self.assertFalse(daily.due(True, child), "only once per local day")

    def test_outside_quiet_hour_disabled_or_young_child_does_not_rebuild(self):
        daily = rw.DailyRebuild()
        child = object()
        daily.due(True, child)
        self.clock[0] = rw.REBUILD_MIN_CHILD_AGE + 1
        self.now = local(3)
        self.assertFalse(daily.due(True, child))
        self.now = local(4)
        self.assertFalse(daily.due(False, child))
        fresh = object()
        self.assertFalse(daily.due(True, fresh))
        self.assertFalse(daily.due(True, fresh), "a rebuilt child must age again")

    def test_timezone_failure_defers_and_retries_before_rebuilding(self):
        daily, child = rw.DailyRebuild(), object()
        daily.due(True, child)
        self.clock[0] = rw.REBUILD_MIN_CHILD_AGE
        with patch("traffic_observer.refresh_timezone", side_effect=[False, OSError(), True]) as tz:
            self.assertFalse(daily.due(True, child))
            self.assertFalse(daily.due(True, child))
            self.assertEqual(tz.call_count, 1)
            self.clock[0] += 60
            self.assertFalse(daily.due(True, child))
            self.clock[0] += 60
            self.assertTrue(daily.due(True, child))
            self.assertFalse(daily.due(True, child))

    def test_next_day_rebuilds_again(self):
        daily = rw.DailyRebuild()
        child = object()
        daily.due(True, child)
        self.clock[0] = rw.REBUILD_MIN_CHILD_AGE
        self.assertTrue(daily.due(True, child))
        self.now = local(4, yday=101)
        self.assertTrue(daily.due(True, child))


if __name__ == "__main__":
    unittest.main()
