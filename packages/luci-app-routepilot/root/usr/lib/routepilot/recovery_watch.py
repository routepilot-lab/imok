"""Escalation limits for a WARP line that is not recovering on its own.

The supervisor withdraws capture and waits whenever the official client reports
a pending or unreadable tunnel state. These helpers bound that wait, so a stuck
client is rebuilt instead of leaving devices on the fallback path indefinitely.
"""

import math
import subprocess
import time

STALL_SECONDS = 60
CONNECT_INTERVAL = 12
STALL_MAX_SECONDS = 900
REBUILD_HOUR = 4
REBUILD_MIN_CHILD_AGE = 6 * 3600


def monotonic():
    return time.monotonic()


class ScheduledRebuild(RuntimeError):
    def __init__(self):
        super().__init__("WARP 每日定时重建，按保存的线路重新建立")


class ConnectRetry:
    """Limit connect requests independently of the supervisor's rebuild deadline."""

    def __init__(self):
        self.attempts = 0
        self.next_at = 0
        self.failure = None
        self.state = None
        self.control_path = None
        self.incident = None

    def sent(self, failure=None):
        self.attempts += 1
        self.next_at = monotonic() + CONNECT_INTERVAL
        if self.incident:
            self.next_at = max(self.next_at, self.incident.due)
        self.failure = failure

    def disconnected(self, cli):
        if monotonic() < self.next_at:
            return False
        if self.incident:
            from line_coordinator import missing_uplink
            if missing_uplink() or not self.incident.attempt():
                self.next_at = max(self.next_at, self.incident.due)
                return False
        try:
            result = cli("connect", check=False, timeout=5)
        except subprocess.TimeoutExpired:
            self.sent("connect_timeout")
        except (OSError, RuntimeError):
            self.sent("connect_failed")
        else:
            self.sent("connect_failed" if result.returncode else None)
        return self.failure is None

    def report(self, seconds, reason, action="rebuild"):
        if reason == "disconnected" and self.attempts:
            remaining = max(0, math.ceil(self.next_at - monotonic()))
            if remaining < seconds:
                action, seconds = "connect", remaining
            reason = self.failure or reason
        return dict(reason=reason, attempts=self.attempts, action=action, seconds=seconds)


class RecoveryWatch:
    """Track how long the saved line has been withdrawn without a healthy run.

    Pending and unknown states both count toward one deadline, so alternating
    between them cannot restart the wait. Each escalation without an intervening
    healthy run doubles the next limit, up to STALL_MAX_SECONDS, to avoid a
    rebuild loop while the upstream network itself is down.
    """

    def __init__(self):
        self.since = None
        self.limit = STALL_SECONDS

    def degraded(self):
        if self.since is None:
            self.since = monotonic()

    def due(self):
        return self.since is not None and monotonic() - self.since >= self.limit

    def remaining(self):
        if self.since is None:
            return self.limit
        return max(0, math.ceil(self.since + self.limit - monotonic()))

    def escalated(self):
        self.since = None
        self.limit = min(STALL_MAX_SECONDS, self.limit * 2)

    def restarted(self):
        # The client was stopped by another failure path; give the new one a
        # full window without forgetting the current backoff.
        self.since = None

    def healthy(self):
        self.since = None
        self.limit = STALL_SECONDS


class DailyRebuild:
    """Allow one preventive client rebuild per local day in the quiet hour.

    The official client's memory grows over days of uptime; rebuilding it at a
    fixed low-traffic hour keeps it far below the pressure thresholds.
    """

    def __init__(self):
        self.child = None
        self.child_since = None
        self.last_day = None
        self.timezone_ready = False
        self.next_timezone_check = 0

    def due(self, enabled, child):
        now = monotonic()
        if child is not self.child:
            self.child = child
            self.child_since = now
            return False
        if not enabled or child is None or now - self.child_since < REBUILD_MIN_CHILD_AGE:
            return False
        # A failed lookup must never authorize a rebuild using the process timezone.
        # Re-read at least once per minute while eligible, including after a failure.
        if now < self.next_timezone_check:
            if not self.timezone_ready:
                return False
            local = time.localtime()
            if local.tm_hour != REBUILD_HOUR or (local.tm_year, local.tm_yday) == self.last_day:
                return False
        self.next_timezone_check = now + 60
        try:
            from traffic_observer import refresh_timezone

            self.timezone_ready = refresh_timezone()
        except Exception:
            self.timezone_ready = False
        if not self.timezone_ready:
            return False
        local = time.localtime()
        day = (local.tm_year, local.tm_yday)
        if local.tm_hour != REBUILD_HOUR or day == self.last_day:
            return False
        self.last_day = day
        return True
