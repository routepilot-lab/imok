"""Cross-process admission for automatic probes, including network namespaces.

Slot locks live for the duration of one attempt. All workers share /var/run
with the supervisor. A killed process releases its slot but not its time debit.
"""

from contextlib import contextmanager
import fcntl
import json
import math
import time

import os
import tempfile
import threading


def record(window, times):
    # Volatile, per-boot window. Atomic rename is sufficient for process crashes.
    fd, name = tempfile.mkstemp(prefix=".probe-", dir=window.parent)
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(times, out)
        os.replace(name, window)
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


class Deferred(RuntimeError):
    """Missing capacity or inconclusive evidence never counts as a failed site."""


FOLLOWUP_LIMIT = 26
WITNESS_LIMIT = 27
V6_LIMIT = 24


def usage(run):
    """Read-only scheduling hint. Locked admission remains authoritative."""
    try:
        stamps = json.loads((run / "probe-window.json").read_text())
        now = time.monotonic()
        if not isinstance(stamps, list):
            return []
        return sorted(t + 60 for t in stamps if 0 <= now - t < 60)
    except (TypeError, ValueError, OSError):
        return []


def next_attempt(run, limit):
    expiries = usage(run)
    if len(expiries) < limit:
        return time.monotonic() + 1
    return expiries[len(expiries) - limit]


def witness_interval(run):
    # Spread scarce retries until earlier callers leave the rolling window.
    # Normal cases stay at 3s. No final confirmation slots are borrowed.
    expiries = usage(run)
    if not expiries:
        return 3
    remaining = WITNESS_LIMIT - len(expiries)
    if remaining <= 0:
        return max(3, expiries[-remaining] - time.monotonic())
    until = expiries[0] - time.monotonic()
    return max(3, 3 * math.ceil(until / (3 * (remaining + 1)) - 0.01))


def followup_fits(run, count):
    """Advisory only. Each socket still requires locked admission."""
    try:
        times = json.loads((run / "probe-window.json").read_text())
        now = time.monotonic()
        return sum(0 <= now - stamp < 60 for stamp in times) + count <= FOLLOWUP_LIMIT
    except FileNotFoundError:
        return True
    except (OSError, ValueError, TypeError):
        return False


@contextmanager
def admission(run, kind):
    limit = {
        "idle": 11,
        "ipv6": V6_LIMIT,
        "screen": 20,
        "fallback": 22,
        "survey": 18,
        "rescue": 24,
        "retry": 7,
        "sites": 18,
        # Recovery observations use the same rolling count, never the
        # last three slots needed for exit and direct-path authorization.
        "witness": WITNESS_LIMIT,
        "resume": FOLLOWUP_LIMIT,
        "normal": 27,
        "final": 30,
    }[kind]
    slot = None
    try:
        try:
            run.mkdir(parents=True, exist_ok=True)
            for number in (
                (0, 1)
                if kind in ("idle", "survey", "screen", "fallback", "rescue", "ipv6")
                else (2, 1, 0)
            ):
                handle = (run / ("probe-%d.lock" % number)).open("a")
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    handle.close()
                    continue
                slot = handle
                break
            if slot is None:
                raise Deferred("自动核验并发已满")
            window = run / "probe-window.json"
            with (run / "probe-window.lock").open("a") as lock:
                # Never let a suspended child stall a protection renewal.
                for attempt in range(12):
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        threading.Event().wait(0.001)
                else:
                    raise Deferred("核验计数正忙")
                now = time.monotonic()
                try:
                    times = json.loads(window.read_text())
                except FileNotFoundError:
                    times = []
                if not isinstance(times, list) or not all(
                    isinstance(n, (int, float)) and math.isfinite(n) for n in times
                ):
                    raise Deferred("核验计数不可用")
                times = [n for n in times if 0 <= now - n < 60]
                if len(times) >= limit:
                    raise Deferred("自动核验等待下个窗口")
                record(window, times + [now])
        except (OSError, TypeError, ValueError) as error:
            raise Deferred("核验额度无法确认") from error
        yield
    finally:
        if slot is not None:
            slot.close()
