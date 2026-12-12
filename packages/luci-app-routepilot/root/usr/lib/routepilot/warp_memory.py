"""Bounded, read-only memory observations of the supervisor's own WARP child."""

import json
import os
from pathlib import Path
import time

from connection_events import record
from runtime import atomic

SAMPLE_INTERVAL = 15
ANON_EMERGENCY_LIMIT_KIB = 416 * 1024
ANON_HARD_LIMIT_KIB = 320 * 1024
ANON_PRESSURE_KIB = 224 * 1024
AVAILABLE_FLOOR_KIB = 128 * 1024
AVAILABLE_EMERGENCY_KIB = 64 * 1024
SUSTAINED_SECONDS = 30
EMERGENCY_SUSTAINED_SECONDS = 15
MAX_SAMPLE_GAP = 35
SAMPLE_LOG_BYTES = 64 * 1024
COOLDOWN_SECONDS = 900
EMERGENCY_COOLDOWN_SECONDS = 120


class MemoryPressureRecovery(RuntimeError):
    def __init__(self):
        super().__init__("WARP 匿名内存或整机内存压力持续达到保护阈值，正在按保存的线路重建")


def kib(path, names):
    values = {}
    with path.open() as source:
        for line in source:
            key, _, value = line.partition(":")
            if key in names:
                fields = value.split()
                if len(fields) == 2 and fields[1] == "kB" and fields[0].isdigit():
                    values[names[key]] = int(fields[0])
    return values


def emergency_pressure(sample):
    if sample is None:
        return False
    anon = sample["anon_kib"]
    if anon >= ANON_EMERGENCY_LIMIT_KIB:
        return True
    return anon >= ANON_HARD_LIMIT_KIB and sample["available_kib"] <= AVAILABLE_EMERGENCY_KIB


def under_pressure(sample):
    if sample is None:
        return False
    anon = sample["anon_kib"]
    if anon >= ANON_HARD_LIMIT_KIB:
        return True
    return anon >= ANON_PRESSURE_KIB and sample["available_kib"] <= AVAILABLE_FLOOR_KIB


def _read_cooldown(path):
    try:
        raw = path.read_text().strip()
    except FileNotFoundError:
        return 0.0, 0.0
    if ":" in raw:
        started, _, until = raw.partition(":")
        return float(started), float(until)
    until = float(raw)
    return max(0.0, until - COOLDOWN_SECONDS), until


class WarpMemory:
    def __init__(self, run, proc=Path("/proc")):
        self.run = run
        self.proc = proc
        self.child = None
        self.latest = None
        self.next_sample = 0
        self.last_recorded = None
        self.last_dns_pid = None
        self.last_dns_anon = None
        self.last_sup_anon = None
        self.next_record = 0
        self.pressure_since = self.pressure_sample = None
        self.emergency_since = None
        self.cooldown_file = run / "memory-recovery-until"

    def _companion_metrics(self, dns):
        extra = {}
        dns_child = getattr(dns, "child", None)
        dns_pid = getattr(dns_child, "pid", None)
        if type(dns_pid) is int and dns_pid > 0 and dns_child.poll() is None:
            try:
                info = kib(
                    self.proc / str(dns_pid) / "status",
                    {"RssAnon": "dns_anon_kib", "VmRSS": "dns_rss_kib"},
                )
                if len(info) == 2 and dns_child.poll() is None:
                    extra.update(info, dns_pid=dns_pid)
            except (OSError, ValueError):
                pass
        sup_pid = os.getpid()
        try:
            info = kib(
                self.proc / str(sup_pid) / "status",
                {"RssAnon": "supervisor_anon_kib", "VmRSS": "supervisor_rss_kib"},
            )
            if len(info) == 2:
                extra.update(info, supervisor_pid=sup_pid)
        except (OSError, ValueError):
            pass
        return extra

    def _append_sample(self):
        # The supervisor is the single writer. Keep the LuCI history small
        # while retaining recent 15-second samples across child restarts.
        path = self.run / "memory-samples.jsonl"
        row = json.dumps(self.latest, separators=(",", ":")).encode("ascii") + b"\n"
        try:
            self.run.mkdir(parents=True, exist_ok=True)
            with path.open("ab") as out:
                if out.tell() + len(row) <= SAMPLE_LOG_BYTES:
                    out.write(row)
                    return
            path.replace(self.run / "memory-samples.previous.jsonl")
            with path.open("ab") as out:
                out.write(row)
        except OSError:
            pass  # Diagnostics must never interrupt routing or recovery.

    def sample(self, plane, dns=None):
        child = getattr(plane, "client_process", None)
        if child is not self.child:
            self.child = child
            self.latest = self.last_recorded = None
            self.last_dns_pid = self.last_dns_anon = self.last_sup_anon = None
            self.next_sample = self.next_record = 0
            self.pressure_since = self.pressure_sample = self.emergency_since = None
        if child is None or type(child.pid) is not int or child.pid <= 0:
            return None
        now = time.monotonic()
        if now < self.next_sample or child.poll() is not None:
            return self.latest
        self.next_sample = now + SAMPLE_INTERVAL
        try:
            data = kib(
                self.proc / str(child.pid) / "status",
                {"RssAnon": "anon_kib", "VmRSS": "rss_kib"},
            )
            data.update(kib(self.proc / "meminfo", {"MemAvailable": "available_kib"}))
        except (OSError, ValueError):
            self.latest = None
            return None
        if child.poll() is not None:
            return self.latest
        if len(data) != 3:
            self.latest = None
            return None
        extra = self._companion_metrics(dns)
        self.latest = dict(data, pid=child.pid, sampled_at=int(time.time()), **extra)
        self._append_sample()
        dns_pid = extra.get("dns_pid")
        dns_anon = extra.get("dns_anon_kib")
        sup_anon = extra.get("supervisor_anon_kib")
        companion_shifted = (
            (dns_pid is not None and dns_pid != self.last_dns_pid)
            or (
                dns_anon is not None
                and self.last_dns_anon is not None
                and abs(dns_anon - self.last_dns_anon) >= 16 * 1024
            )
            or (
                sup_anon is not None
                and self.last_sup_anon is not None
                and abs(sup_anon - self.last_sup_anon) >= 16 * 1024
            )
        )
        if (
            self.last_recorded is None
            or now >= self.next_record
            or abs(data["anon_kib"] - self.last_recorded) >= 64 * 1024
            or companion_shifted
        ):
            record(self.run, "memory", self.latest)
            self.last_recorded = data["anon_kib"]
            self.last_dns_pid = dns_pid
            self.last_dns_anon = dns_anon
            self.last_sup_anon = sup_anon
            self.next_record = now + 3600
        return self.latest

    def should_recover(self, enabled, sample, defer=False):
        # Only use fresh observations of the same live child, never a last-known
        # reading recovered after it exited, a single peak, or process VmSize.
        if (
            not enabled
            or self.child is None
            or self.child.poll() is not None
            or not under_pressure(sample)
        ):
            self.pressure_since = self.pressure_sample = self.emergency_since = None
            return False
        observed = self.next_sample - SAMPLE_INTERVAL
        if self.pressure_sample == observed:
            return False
        gap_reset = self.pressure_sample is None or observed - self.pressure_sample > MAX_SAMPLE_GAP
        if gap_reset:
            self.pressure_since = observed
            self.emergency_since = None
        self.pressure_sample = observed
        emergency = emergency_pressure(sample)
        if emergency:
            if self.emergency_since is None:
                self.emergency_since = observed
        else:
            self.emergency_since = None
        regular_due = observed - self.pressure_since >= SUSTAINED_SECONDS
        emergency_due = (
            self.emergency_since is not None
            and observed - self.emergency_since >= EMERGENCY_SUSTAINED_SECONDS
        )
        if not (regular_due or emergency_due):
            return False
        return self._allow_recovery(observed, regular_due, emergency_due, defer)

    def begin_pending(self, enabled, plane):
        """Recheck a queued recovery before spending its cooldown."""
        now = time.monotonic()
        if (
            not enabled
            or self.child is None
            or self.child is not getattr(plane, "client_process", None)
            or self.child.poll() is not None
            or self.pressure_sample is None
            or now - self.pressure_sample > MAX_SAMPLE_GAP
        ):
            self.pressure_since = self.pressure_sample = self.emergency_since = None
            return False
        # Refresh if a full sampling interval elapsed while waiting.
        if now >= self.next_sample:
            return self.should_recover(True, self.sample(plane))
        return self._allow_recovery(
            now,
            self.pressure_sample - self.pressure_since >= SUSTAINED_SECONDS,
            self.emergency_since is not None
            and self.pressure_sample - self.emergency_since >= EMERGENCY_SUSTAINED_SECONDS,
            False,
        )

    def _allow_recovery(self, observed, regular_due, emergency_due, defer):
        # /var/run is boot-local. Record the cooldown before stopping the
        # client, so a supervisor restart cannot immediately trigger it again.
        try:
            last_at, until = _read_cooldown(self.cooldown_file)
            regular_allowed = regular_due and observed >= until
            emergency_allowed = emergency_due and (
                not until or observed - last_at >= EMERGENCY_COOLDOWN_SECONDS
            )
            if not (regular_allowed or emergency_allowed):
                return False
            if defer:
                return True
            atomic(self.cooldown_file, f"{observed}:{observed + COOLDOWN_SECONDS}", 0o600)
        except (OSError, ValueError):
            return False
        self.pressure_since = self.pressure_sample = self.emergency_since = None
        return True
