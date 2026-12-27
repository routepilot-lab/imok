"""Bounded HTTPS reachability checks. No configurable shell/URL execution."""

import concurrent.futures
import fcntl
import json
import os
import subprocess
import sys
import time
import threading
from probe_budget import (
    admission,
    Deferred,
    followup_fits,
    usage,
    witness_interval,
    next_attempt,
    WITNESS_LIMIT,
)

_automatic = threading.local()

from runtime import RUN, atomic, command
from mplane import net

TARGETS = {
    "google": ("Google", "https://www.google.com/", "proxy"),
    "youtube": ("YouTube", "https://www.youtube.com/", "proxy"),
    "github": ("GitHub", "https://github.com/", "proxy"),
    "taobao": ("淘宝", "https://taobao.com/", "direct"),
    "baidu": ("百度", "https://www.baidu.com/", "direct"),
}
IDENTITY = ("exit", "exit_ip", "generation", "applied_nonce", "runtime_id", "backend")
REFRESH_SECONDS = 240
RETRYABLE_CURL_ERRORS = {6, 7, 18, 28}


def snapshot(name, run=None):
    try:
        value = json.loads(((RUN if run is None else run) / name).read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def ready(status, now):
    updated = status.get("time")
    return (
        status.get("state") == "running"
        and type(updated) in (int, float)
        and -5 <= now - updated <= 15
        and status.get("backend") in ("masque", "worker")
        and not status.get("recovering")
        and (
            not status.get("line_wait")
            or status.get("dns_only_wait") is True
            or status.get("ipv6_only_wait") is True
        )
        and status.get("tunnel_status") not in ("unknown", "pending")
        and status.get("egress_guard") not in ("blocking", "unverified")
        and all(status.get(key) for key in ("runtime_id", "generation", "exit", "exit_ip"))
    )


def same_line(first, second):
    return all(first.get(key) == second.get(key) for key in IDENTITY)


def recent_result(result, status, now):
    finished = result.get("finished_at")
    rows = result.get("results")
    return (
        result.get("state") == "done"
        and not result.get("stale")
        and same_line(result, status)
        and type(finished) in (int, float)
        and -5 <= now - finished < REFRESH_SECONDS
        and isinstance(rows, list)
        and len(rows) == len(TARGETS)
        and all(
            isinstance(row, dict) and row.get("state") in ("ok", "failed", "restricted")
            for row in rows
        )
        and all(any(row.get("id") == key for row in rows) for key in TARGETS)
    )


def classify(code, output):
    parts = output.strip().split()
    http = int(parts[0]) if parts and parts[0].isdigit() else 0
    try:
        ms = round(float(parts[1]) * 1000)
    except (ValueError, IndexError):
        ms = None
    if code == 0 and 200 <= http < 400:
        return dict(state="ok", message="可连接", http=http, ms=ms)
    if code == 0 and http >= 400:
        return dict(state="restricted", message="可达，但返回 HTTP " + str(http), http=http, ms=ms)
    messages = {
        6: "DNS 解析失败",
        7: "连接失败",
        18: "响应传输未完成",
        28: "超时",
        35: "TLS 握手失败",
        47: "重定向次数超限",
        60: "证书验证失败",
    }
    return dict(state="failed", message=messages.get(code, "未收到 HTTPS 响应"), http=http, ms=ms)


def probe(key, backend):
    name, url, route = TARGETS[key]
    args = [
        "curl",
        "-4",
        "-I",
        "-sS",
        "-L",
        "--max-redirs",
        "3",
        "--connect-timeout",
        "4",
        "--max-time",
        "10",
        "-o",
        "/dev/null",
        "-w",
        "%{http_code} %{time_total}",
        url,
    ]
    executor = command
    if route == "proxy" and backend == "worker":
        from worker_backend import curl as executor
    else:
        options = ["-q", "--noproxy", "*"]
        if route == "proxy":
            executor = net
            options += ["--interface", "if!CloudflareWARP"]
        args[1:1] = options

    def attempt(args, kind="sites"):
        try:
            if getattr(_automatic, "active", False):
                with admission(RUN, kind):
                    response = executor(args, check=False)
            else:
                response = executor(args, check=False)
            result = classify(response.returncode, response.stdout)
            if response.returncode == 6 and getattr(_automatic, "active", False):
                result["dns_failed"] = True
            return response.returncode, result
        except Deferred:
            return None, dict(state="pending", message="等待自动核验额度", http=0, ms=None)
        except Exception:
            return None, dict(state="failed", message="检测未完成", http=0, ms=None)

    mode = getattr(_automatic, "mode", "sites")
    if mode == "witness":
        # A second 6 s retry would own the next two recovery intervals.
        args[args.index("--max-time") + 1] = "2"
        args[args.index("--connect-timeout") + 1] = "2"
    code, result = attempt(args, mode)
    if mode == "sites" and code in RETRYABLE_CURL_ERRORS:
        first_failure = result
        retry = args.copy()
        retry[retry.index("--max-time") + 1] = "6"
        if route == "direct" and code == 28:
            retry[retry.index("--connect-timeout") + 1] = "6"
        _, second = attempt(retry, "retry")
        # Preserve a completed first attempt when the optional retry would
        # consume the credits for the next automatic connectivity report.
        if second["state"] != "pending":
            result = second
            if result["state"] == "ok":
                result["message"] = "重试后可连接"
            result["first_failure"] = first_failure
    return dict(id=key, name=name, route=route, **result)


def worker(key="all", automatic=False, *, restored=False):
    if key != "all" and key not in TARGETS:
        raise ValueError("Unknown target")
    with (RUN / "connectivity.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        run_check(key, automatic, restored=restored)


def run_check(key, automatic, *, restored=False):
    keys = list(TARGETS) if key == "all" else [key]
    current = snapshot("status.json")
    now = time.time()
    previous = snapshot("connectivity.json")
    if automatic and (
        not ready(current, now) or (not restored and not needs_check(previous, current, now))
    ):
        return
    items = {
        k: dict(id=k, name=TARGETS[k][0], route=TARGETS[k][2], state="pending", message="等待检测")
        for k in keys
    }
    state = dict(
        state="running",
        started_at=int(time.time()),
        finished_at=0,
        **{key: current.get(key) for key in IDENTITY},
        automatic=automatic,
        results=list(items.values()),
        stale=False,
    )

    if restored:
        state["restore_id"] = os.environ.get("ROUTEPILOT_RESTORE_ID") or os.urandom(12).hex()

    def publish():
        state["results"] = list(items.values())
        atomic(RUN / "connectivity.json", json.dumps(state, ensure_ascii=False), 0o644)

    resuming = (
        automatic
        and key == "all"
        and (
            restored
            or (
                previous.get("automatic") is True
                and previous.get("incomplete_batch") is True
                and same_line(previous, current)
            )
        )
    )
    mode = "resume" if resuming else "sites"

    def sample(k):
        _automatic.active = automatic
        _automatic.mode = mode
        try:
            return probe(k, current.get("backend"))
        finally:
            _automatic.active = False
            _automatic.mode = "sites"

    # In a busy window screen the direct path before committing a full
    # batch. The partial record cannot be used as a forwarding verdict.
    recent = recent_result(previous, current, now)
    if (
        automatic
        and key == "all"
        and (
            (restored and not followup_fits(RUN, len(keys)))
            or (
                not resuming
                and (
                    (previous.get("direct_pending") and same_line(previous, current))
                    or (
                        (not recent or (not unresolved(previous) and not failed_batch(previous)))
                        and len(usage(RUN)) >= 8
                    )
                )
            )
        )
    ):
        mode = "witness"
        dispatch = time.monotonic()
        direct = "taobao" if previous.get("last_direct") == "baidu" else "baidu"
        first = sample(direct)
        items[direct] = first
        if first["state"] == "restricted":
            keys.remove(direct)
            direct = "baidu" if direct == "taobao" else "taobao"
            first = sample(direct)
            items[direct] = first
        if first["state"] != "ok":
            state.update(
                state="done",
                stale=True,
                direct_pending=True,
                direct_hint=direct_activity(current, time.time(), RUN),
                last_direct=("taobao" if direct == "baidu" else "baidu")
                if first["state"] == "pending"
                else direct,
                finished_at=int(time.time()),
                probe_deferred=first["state"] == "pending",
                check_after=max(dispatch + witness_interval(RUN), next_attempt(RUN, WITNESS_LIMIT)),
            )
            publish()
            return
        keys.remove(direct)
        mode = "resume"

    # During a sustained blackout, probe one rotating witness first.
    # Do not invent a new timestamp for a full batch we never executed.
    if automatic and not restored and key == "all" and recent:
        witnesses = unresolved(previous)
        if witnesses:
            k = witnesses[int(now // 3) % len(witnesses)]
            if len(witnesses) == 2:
                # Prefer the other host after a restricted response.
                limited = {r["id"] for r in previous["results"] if r["state"] == "restricted"}
                retry = previous.get("retry_direct")
                if retry in witnesses:
                    k = retry
                elif len(limited.intersection(witnesses)) == 1:
                    k = next(w for w in witnesses if w not in limited)
                elif k == previous.get("last_direct"):
                    k = next(w for w in witnesses if w != k)
            retry = None
            mode = "witness"
            first = sample(k)
            mode = "resume"
            unavailable = (
                first.get("dns_failed") if TARGETS[k][2] == "proxy" else first["state"] != "ok"
            )
            if first["state"] == "restricted" and len(witnesses) == 2:
                other = next(w for w in witnesses if w != k)
                mode = "witness"
                second = sample(other)
                mode = "resume"
                if second["state"] == "pending":
                    first = second
                    retry = other
                if second["state"] == "ok":
                    items[k] = first
                    keys.remove(k)
                    k, first, unavailable = other, second, False
            if unavailable or first["state"] == "pending":
                # Base the next interval on dispatch, not completion.
                previous["recheck_at"] = int(now)
                previous["retry_direct"] = (retry or k) if first["state"] == "pending" else None
                previous["last_direct"] = k
                previous["probe_deferred"] = first["state"] == "pending"
                atomic(RUN / "connectivity.json", json.dumps(previous, ensure_ascii=False), 0o644)
                return
            items[k] = first
            keys.remove(k)
    if mode == "resume" and not followup_fits(RUN, len(keys)):
        # Do not spend each newly available credit on the first host of a
        # batch that cannot finish. An incomplete batch is never evidence.
        state.update(state="done", stale=True, incomplete_batch=True, finished_at=int(time.time()))
        publish()
        return
    publish()
    with concurrent.futures.ThreadPoolExecutor(max_workers=2 if automatic else 5) as pool:
        futures = {pool.submit(sample, k): k for k in keys}
        for future in concurrent.futures.as_completed(futures):
            items[futures[future]] = future.result()
            publish()
    after = snapshot("status.json")
    state["stale"] = (
        after.get("state") != "running"
        or not same_line(current, after)
        or (automatic and not ready(after, time.time()))
    )
    if any(item.get("state") == "pending" for item in items.values()):
        state["stale"] = True
        state["incomplete_batch"] = True
    state.update(state="done", finished_at=int(time.time()))
    publish()


def start(key="all", *, automatic=False, run=None, restored=False):
    if key != "all" and key not in TARGETS:
        raise ValueError("Unknown target")
    data = snapshot("connectivity.json", run)
    started = data.get("started_at")
    now = time.time()
    if (
        data.get("state") == "running"
        and type(started) in (int, float)
        and 0 <= started <= now + 5
        and now - started < 25
    ):
        return
    ticket = os.urandom(12).hex() if restored else None
    child = subprocess.Popen(
        [
            sys.executable,
            "-B",
            __file__,
            ("--restored" if restored else "--auto") if automatic else key,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        env=dict(os.environ, ROUTEPILOT_RESTORE_ID=ticket) if ticket else None,
    )
    if ticket:
        child.restore_id = ticket
    return child


class ForwardingFailure(RuntimeError):
    """Only the supervisor owns withdrawal, protection and restart."""


def direct_alive(key):
    try:
        return (
            command(
                [
                    "curl",
                    "-q",
                    "-4",
                    "--noproxy",
                    "*",
                    "-sSI",
                    "--max-time",
                    "2",
                    "-o",
                    "/dev/null",
                    TARGETS[key][1],
                ],
                timeout=3,
                check=False,
            ).returncode
            == 0
        )
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return False


def failed_batch(result):
    # Resolution-only failures are not independent proof of failed forwarding.
    if all(
        r.get("dns_failed") for r in result["results"] if r["id"] in ("google", "youtube", "github")
    ):
        return False
    rows = {r["id"]: r["state"] for r in result["results"]}
    return any(rows[k] == "ok" for k in ("baidu", "taobao")) and all(
        rows[k] == "failed" for k in ("google", "youtube", "github")
    )


def unresolved(result):
    rows = {r["id"]: r for r in result["results"]}
    direct = ("baidu", "taobao")
    proxy = ("google", "youtube", "github")
    if all(rows[k]["state"] in ("failed", "restricted") for k in direct):
        return direct
    if all(rows[k].get("dns_failed") for k in proxy):
        return proxy
    return ()


def direct_activity(current, now, run):
    # Read an existing uncached upstream counter only to wake a real probe.
    # Never infer working forwarding or grant a lease from this hint.
    report = snapshot("dns-state.json", run)
    try:
        if (
            report.get("state") == "running"
            and report.get("table_epoch")
            and report["runtime_id"] == current["runtime_id"]
            and 0 <= now - report["time"] <= 4
        ):
            count = 0
            for policy in report["policies"]:
                row = policy.get("outcomes", {}).get("domestic", {})
                count += row.get("total", 0) - row.get("failed", 0)
            return [report["runtime_id"], report["table_epoch"], count]
    except (AttributeError, KeyError, TypeError, ValueError):
        pass
    return None


def needs_check(result, current, now, run=None):
    if result.get("direct_pending") and same_line(result, current):
        due = result.get("check_after")
        if isinstance(due, (int, float)) and 0.5 < due - time.monotonic() <= 60:
            before = result.get("direct_hint")
            after = direct_activity(current, now, run or RUN)
            return bool(
                isinstance(before, list)
                and len(before) == 3
                and after
                and before[:2] == after[:2]
                and type(before[2]) is int
                and after[2] > before[2]
            )
    if not recent_result(result, current, now):
        return True
    # Display freshness must not silence the supervisor. Inconclusive WAN
    # and resolver results age faster than a confirmed healthy route.
    elapsed = now - result["finished_at"]
    if failed_batch(result):
        return elapsed >= 36
    if unresolved(result):
        last = result.get("recheck_at")
        if isinstance(last, (int, float)) and result["finished_at"] <= last <= now:
            # The parent already enforces a monotonic 3-second interval.
            # A child starting just over a wall-second boundary must not
            # veto the following turn. Allow one second of launch skew.
            return now - last >= 2
        return elapsed >= 3
    return elapsed >= 60


class QualityWatch:
    def __init__(self, run, incident=None):
        from incident import Incident

        self.run = run
        self.incident = incident or Incident(run)
        self.pending = self.consumed = None
        self.retry_at = 0
        self.session = None
        self.direct_ok = None
        self.secondary = False

    def tick(self, service, digest, nonce, *, busy):
        from line_coordinator import missing_uplink
        from service import dns_state_ready

        now = time.monotonic()
        if busy:
            return ""
        session = (service.runtime_id, getattr(service, "table_epoch", None), digest, nonce)
        if session != self.session:
            self.retry_at, self.session = 0, session
        if service.backend != "masque" or now < self.retry_at:
            self.pending = None
            return ""
        current = dict(
            exit=service.compiled["exit"],
            exit_ip=service.exit_ip,
            generation=digest,
            applied_nonce=nonce,
            runtime_id=service.runtime_id,
            backend=service.backend,
        )
        result = snapshot("connectivity.json", self.run)
        stamp = time.time()
        if not recent_result(result, current, stamp) or not failed_batch(result):
            self.pending = None
            return ""
        token = (*current.values(), getattr(service, "table_epoch", None), result["finished_at"])
        continuing = self.pending and self.pending[0] == token
        if token == self.consumed or not 0 <= stamp - result["finished_at"] < (
            60 if continuing else 36
        ):
            self.pending = None
            return ""
        if missing_uplink():
            return ""
        if not continuing:
            self.direct_ok = None
            self.secondary = False
            self.pending = (token, now, 0)
        _, due, phase = self.pending
        warning = "多个代理网站不可达，正在核验主线路。"
        if now < due:
            return warning
        plane = service.plane
        final = phase == 2
        if final and (self.direct_ok is None or now - self.direct_ok > 6):
            first = next(
                k
                for k in ("baidu", "taobao")
                if any(r["id"] == k and r["state"] == "ok" for r in result["results"])
            )
            other = "taobao" if first == "baidu" else "baidu"
            for target in (other,) if self.secondary else (first, other):
                alive = self.incident.observe(
                    (token, target), lambda k=target: direct_alive(k), final=True
                )
                if alive is None:
                    return warning
                if alive:
                    self.direct_ok = self.incident.finished.get((token, target), now)
                    break
                self.secondary = True
            else:
                self.pending = None
                self.consumed = token
                return ""
        observed = self.incident.observe(
            (token, phase),
            lambda: plane.probe(strict=True, timeout=2),
            final=final,
            history=not final,
        )
        if observed is None:
            return warning
        if (
            session != (service.runtime_id, getattr(service, "table_epoch", None), digest, nonce)
            or service.plane is not plane
            or service.exit_ip != current["exit_ip"]
            or snapshot("connectivity.json", self.run) != result
        ):
            self.pending = None
            return ""
        if observed:
            if observed != current["exit_ip"]:
                from warp_cli import TunnelPending, TunnelStatus

                service.connect_check()
                raise TunnelPending(TunnelStatus.CONNECTING)
            self.consumed, self.pending = token, None
            return ""
        if not final:
            self.pending = (token, now + (12 if not phase else 0), phase + 1)
            return warning
        self.pending = None
        service.connect_check()
        if (
            not dns_state_ready(self.run, service.runtime_id, service.table_epoch)
            or not 0 <= time.time() - result["finished_at"] < 60
            or snapshot("connectivity.json", self.run) != result
            or service.runtime_id != current["runtime_id"]
            or service.table_epoch != token[-2]
            or service.plane is not plane
            or time.monotonic() - self.direct_ok > 6
            or missing_uplink()
        ):
            return ""
        if time.monotonic() - self.incident.finished.get((token, phase), now) > 3:
            return ""
        if not self.incident.action():
            self.retry_at = now + 12
            return ""
        self.consumed = token
        self.retry_at = time.monotonic() + 300
        raise ForwardingFailure("代理网站与主线出口连续核验失败，正在恢复主线路")


def default_change(data):
    """Recognize only kernel main-table IPv4 default additions/deletions."""
    import struct

    offset = 0
    while offset + 16 <= len(data):
        length, kind = struct.unpack_from("=IH", data, offset)
        if length < 16 or offset + length > len(data):
            break
        if kind in (24, 25) and length >= 28:
            family, prefix, _, _, table = struct.unpack_from("=5B", data, offset + 16)
            if family == 2 and prefix == 0 and table == 254:
                return True
        offset += (length + 3) & ~3
    return False


class AutomaticCheck:
    def __init__(self, run):
        self.run = run
        self.next_check = 0
        self.route_lost = False
        self.child = None
        self.changed = threading.Event()
        self.stop = threading.Event()
        self.listener = None
        self.awaiting = False
        self.snapshot = None

    def watch(self, wakeup):
        # Linux IPv4 route events are hints only. Never alter a route here.
        import socket

        if not hasattr(socket, "AF_NETLINK"):
            return

        def listen():
            try:
                with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 0) as sock:
                    sock.bind((0, 0x40))  # RTMGRP_IPV4_ROUTE
                    sock.settimeout(1)
                    while not self.stop.is_set():
                        try:
                            data, sender = sock.recvfrom(65536)
                        except socket.timeout:
                            continue
                        if sender[0] == 0 and default_change(data):
                            self.changed.set()
                            wakeup.set()
            except OSError:
                return  # local snapshot still runs

        self.listener = threading.Thread(target=listen, daemon=True)
        try:
            self.listener.start()
        except RuntimeError:
            self.listener = None  # thread capacity, use the snapshot

    def close(self):
        self.stop.set()

    def observe_route(self):
        # No fork or external requests on the healthy path. The procfs
        # fallback also catches lost notifications or an unavailable socket.
        try:
            with open("/proc/net/route") as f:
                routes = tuple(
                    sorted(
                        tuple(v[i] for i in (0, 2, 3, 6))
                        for line in f
                        if len(v := line.split()) >= 8 and v[1] == v[7] == "00000000"
                    )
                )
        except OSError:
            routes = None
        if routes is not None:
            if self.snapshot is not None and routes != self.snapshot:
                self.changed.set()
            self.snapshot = routes
        if self.changed.is_set():
            self.changed.clear()
            self.route_lost = True
            self.next_check = 0

    def tick(self):
        self.observe_route()
        if self.child is not None:
            if self.child.poll() is None:
                return
            if self.awaiting:
                row = snapshot("connectivity.json", self.run)
                if (
                    row.get("state") != "done"
                    or not row.get("restore_id")
                    or row["restore_id"] != getattr(self.child, "restore_id", None)
                ):
                    self.route_lost = True
                self.awaiting = False
            self.child = None
        now = time.monotonic()
        if now < self.next_check:
            return
        self.next_check = now + 3
        current = snapshot("status.json", self.run)
        now = time.time()
        if not ready(current, now):
            return
        previous = snapshot("connectivity.json", self.run)
        # During a WAN outage observe the local route, without spending any
        # site probes. A return edge bypasses only cache age, never readiness.
        due = needs_check(previous, current, now, self.run)
        if (
            self.snapshot is None
            or self.route_lost
            or due
            or (
                recent_result(previous, current, now)
                and not any(
                    r["state"] == "ok" and r["id"] in ("baidu", "taobao")
                    for r in previous["results"]
                )
            )
        ):
            from line_coordinator import missing_uplink

            if missing_uplink():
                self.route_lost = True
                return
            if self.route_lost:
                self.child = start(automatic=True, run=self.run, restored=True)
                self.awaiting = self.child is not None
                # A skipped launch must not consume this edge. A synchronous
                # executor can acknowledge it with a fresh completed ticket.
                ack = snapshot("connectivity.json", self.run) if not self.awaiting else {}
                self.route_lost = not self.awaiting and not (
                    ack.get("state") == "done"
                    and ack.get("restore_id")
                    and ack["restore_id"] != previous.get("restore_id")
                )
                return
        if due:
            self.child = start(automatic=True, run=self.run)


if __name__ == "__main__":
    os.umask(0o077)
    action = sys.argv[1] if len(sys.argv) == 2 else "all"
    if action in ("--auto", "--restored"):
        worker(automatic=True, restored=action == "--restored")
    else:
        worker(action)
