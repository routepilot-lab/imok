"""Supervisor-owned admission and bounded, read-only observations."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from pathlib import Path
import json
import math
import threading
from probe_budget import Deferred, admission
import time
import uuid
import subprocess

from runtime import RUN, atomic


def boot_id():
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return "local"


def unexpired(record, now, limit):
    if not isinstance(record, dict) or not isinstance(record.get("until"), dict):
        raise ValueError("Invalid cooldown")
    same = record.get("boot") == boot_id()
    fresh = {}
    for key, expiry in record["until"].items():
        if not isinstance(expiry, (float, int)) or not math.isfinite(expiry):
            raise ValueError("Invalid expiry")
        # Cross-boot clocks may not be synchronized. Re-anchor once, conservatively.
        end = min(now + limit, expiry) if same else now + limit
        if end > now:
            fresh[key] = end
    return fresh


def reserve(path, key, until, now, limit, maximum, *, remove=None, intent=None, applied=None):
    from endpoint_control import durable, read

    record = read(path, {"until": {}})
    valid = unexpired(record, now, limit)
    # A crash after APPLIED is committed but before the cooldown update
    # must not blacklist the new verified endpoint instead of the old one.
    pending = record.get("intent")
    if pending and applied and pending.get("generation") == applied.get("generation"):
        target = pending["target"]
        if (
            target in valid
            and applied.get("state") == "applied"
            and applied.get("exit_verified") is True
            and applied.get("target") == target
        ):
            valid.pop(target)
            if pending["previous"]:
                valid[pending["previous"]] = now + limit
    if remove:
        valid.pop(remove, None)
    if key:
        if key not in valid and len(valid) >= maximum:
            if record.get("boot") != boot_id():
                durable(path, dict(boot=boot_id(), until=valid))
            raise ValueError("Cooldown capacity")
        valid[key] = min(until, now + limit)
    if (
        pending
        or key
        or (valid and record.get("boot") != boot_id())
        or len(valid) != len(record["until"])
    ):
        commit = dict(boot=boot_id(), until=valid)
        if intent:
            commit["intent"] = {k: intent[k] for k in ("generation", "target", "previous")}
        durable(path, commit)
    return valid


class Incident:
    def __init__(self, run):
        self.path = run / "incident.json"
        self.ledger = (Path("/etc/routepilot") if run == RUN else run) / "line-actions.json"
        self.offline = False
        self.healthy_since = None
        self.number = ""
        self.attempts = 0
        self.due = 0
        self.started = None
        self.workers = ThreadPoolExecutor(max_workers=3)
        self.jobs = {}
        self.wakeup = threading.Event()
        self.v6_job = self.v6_key = None
        self.v6_retry = self.v6_failures = 0
        self.retry_after = 0
        self.retry_count = 0
        self.action_permitted = False
        self.dns_checks = {}
        self.finished = {}
        self.deferred = {}
        self.wan_finished = None
        self.drops = []
        self.last_link = None
        self.fallback = None
        try:
            record = json.loads(self.path.read_text())
            if record["boot"] == boot_id():
                self.number = str(record["id"])
                self.started = float(record["started"]) if record["started"] is not None else None
                self.retry_after = float(record.get("retry_after", 0))
                self.retry_count = int(record.get("retry_count", 0))
                self.attempts = int(record["attempts"])
                self.due = float(record["due"])
        except (OSError, ValueError, TypeError, KeyError):
            pass

    @property
    def probes(self):
        try:
            times = json.loads((self.path.parent / "probe-window.json").read_text())
            return [t for t in times if 0 <= time.monotonic() - t < 60]
        except (OSError, ValueError, TypeError):
            return []

    def save(self):
        try:
            atomic(
                self.path,
                json.dumps(
                    dict(
                        id=self.number,
                        retry_count=self.retry_count,
                        retry_after=self.retry_after,
                        boot=boot_id(),
                        started=self.started,
                        attempts=self.attempts,
                        due=self.due,
                    )
                ),
            )
        except OSError:
            pass

    def degraded(self):
        self.healthy_since = None
        if not self.number:
            self.number = uuid.uuid4().hex
            self.started = time.monotonic()
            self.save()

    def begin_tick(self):
        # The authorization belongs to this decision, never to a future iteration.
        self.action_permitted = False

    def suspend(self, service):
        """Safety withdrawal is unconditional. A failed withdrawal is never
        authorization for repeated unmetered client restarts."""
        try:
            return service.suspend_capture()
        except Exception:
            for guard in (service.egress_guard, getattr(service, "ipv6_guard", None)):
                if guard is not None:
                    try:
                        if guard is service.egress_guard:
                            guard.block("reconnect")
                        else:
                            guard.block()
                    except (OSError, RuntimeError, subprocess.SubprocessError):
                        pass
            return False

    def recover(self, service, stage, failure):
        if stage == "apply" or (stage == "health" and not self.action_permitted):
            self.capture_failed()
        if not self.action_permitted and (isinstance(failure, Deferred) or not self.action()):
            return self.suspend(service), False
        self.action_permitted = False
        return service.stop(restore=False)["direct"], True

    def capture_failed(self):
        self.degraded()
        self.retry_count += 1
        self.retry_after = time.monotonic() + min(120, 12 * 2 ** min(4, self.retry_count - 1))
        self.save()

    def capture_ready(self):
        if self.retry_after:
            self.retry_after = 0
            self.save()

    def wait(self, seconds):
        if self.wakeup.wait(seconds):
            self.wakeup.clear()

    def link(self, connected):
        if not connected and self.last_link is True:
            now = time.monotonic()
            self.drops = [d for d in self.drops if now - d < 60] + [now]
        self.last_link = connected

    def flapping(self):
        return len(self.drops) >= 3 and time.monotonic() - self.drops[-3] < 60

    def healthy(self):
        if not self.number:
            return True
        now = time.monotonic()
        if self.healthy_since is None:
            self.healthy_since = now
        if now - self.healthy_since < 30:
            return False
        self.number, self.started, self.attempts, self.due = "", None, 0, 0
        self.drops.clear()
        self.retry_count = self.retry_after = 0
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass
        return True

    def attempt(self):
        self.degraded()
        if self.offline or time.monotonic() < self.due:
            return False
        self.due = time.monotonic() + min(120, 12 * 2 ** min(4, self.attempts))
        self.attempts += 1
        self.save()
        return True

    def direct(self, identity):
        from diagnostics import direct_alive

        # Resume the secondary observation rather than restarting the primary
        # on each supervisor tick when both have non-trivial latency.
        now = time.monotonic()
        resume = self.fallback and self.fallback[0] == identity and now < self.fallback[1]
        for target in ("taobao",) if resume else ("baidu", "taobao"):
            result = self.observe(
                ("wan", identity, target), lambda k=target: direct_alive(k), final=True
            )
            if result is None:
                return None
            if result:
                self.fallback = None
                self.wan_finished = self.finished.get(("wan", identity, target), now)
                return True
            self.fallback = (identity, now + 9) if target == "baidu" else None
        return False

    def action(self):
        if self.offline:
            return False
        now = time.monotonic()
        try:
            reserve(self.ledger, uuid.uuid4().hex, now + 600, now, 600, 2)
            self.action_permitted = True
            return True
        except (OSError, ValueError, RuntimeError):
            return False

    def ipv6_proof(self, key, plane, expected, timeout):
        """Only the supervisor consumes results. The worker cannot open a gate."""
        from probe_budget import admission

        now = time.monotonic()
        if key != self.v6_key:
            self.v6_key = key
            self.v6_retry = self.v6_failures = 0
        if self.v6_job is not None:
            context, future = self.v6_job
            if not future.done():
                return None if context == key else False
            self.v6_job = None
            if key == context:
                try:
                    address, finished = future.result()
                    if address and 0 <= now - finished <= 3:
                        self.v6_failures = 0
                        return address, finished
                except Deferred:
                    # No connection was attempted. Never apply network backoff
                    # or extend an old lease while waiting for a free slot.
                    from probe_budget import V6_LIMIT, next_attempt
                    self.v6_retry = next_attempt(self.path.parent, V6_LIMIT)
                    return False
                except Exception:
                    # Unknown, failed and cancelled proofs all keep IPv6 closed.
                    pass
                self.v6_retry = now + min(60, 6 * 2 ** self.v6_failures)
                self.v6_failures = min(self.v6_failures + 1, 4)
                return False
        if self.offline or now < self.v6_retry:
            return False

        def check():
            with admission(self.path.parent, "ipv6"):
                address = plane.probe_ipv6(list(expected), timeout=timeout)
                return address, time.monotonic()

        task = self.workers.submit(check)
        self.v6_job = key, task
        task.add_done_callback(lambda _: self.wakeup.set())
        return None

    def observe(self, key, call, *, final=False, history=False):
        """At most one outstanding observation per key. None means pending."""
        now = time.monotonic()
        self.deferred = {k: until for k, until in self.deferred.items() if now < until}
        if key in self.deferred:
            return None
        for old, (job, launched) in list(self.jobs.items()):
            if job.done() and now - launched > 6:
                del self.jobs[old]
        if key not in self.jobs:
            if len(self.jobs) >= 3:
                # Completed abandoned futures hold no slot. Evict the oldest
                # completed observation only when a new identity needs the space.
                done = next((k for k, (f, _) in self.jobs.items() if f.done()), None)
                if done is None:
                    return None
                del self.jobs[done]

            def sample():
                try:
                    with admission(self.path.parent, "final" if final else "normal"):
                        value = call()
                except Deferred:
                    value = None
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                    value = False
                return value, time.monotonic()

            self.jobs[key] = self.workers.submit(sample), now
        job, launched = self.jobs[key]
        try:
            value, finished = job.result(timeout=0.125 if final else 0.04)
        except FutureTimeout:
            # Only unfinished work may wake the supervisor. No writes in callbacks.
            if not getattr(job, "notified", False):
                job.notified = True
                job.add_done_callback(lambda _: self.wakeup.set())
            return None
        except Exception:
            del self.jobs[key]
            return None
        del self.jobs[key]
        # Only historical quality evidence can outlive the 3 s execution guard.
        if time.monotonic() - finished > (6 if history and not final else 3) or finished < launched:
            return None
        if value is None:
            # Inconclusive (including DNS and denied admission) is not pending.
            if len(self.deferred) >= 32:
                self.deferred.pop(next(iter(self.deferred)))
            self.deferred[key] = time.monotonic() + 6
            return None
        self.finished = {key: finished}
        return value
