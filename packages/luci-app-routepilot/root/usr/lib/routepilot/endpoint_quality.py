"""Measure handshakes against the official client's existing IPv4 candidate list."""

from concurrent.futures import ThreadPoolExecutor
import fcntl
from probe_budget import Deferred, admission, usage
import ipaddress
import json
import math
import os
import socket
import ssl
import subprocess
import sys
import time

from endpoint_control import CACHE, address, optional
from mplane import PEER, net
from public_errors import ControlError
from runtime import RUN, atomic, command, median_number
from speed_test import same_line, status

RESULT = RUN / "endpoint-quality.json"
SNI = "consumer-masque.cloudflareclient.com"
ZT_SNI = "zt-masque.cloudflareclient.com"
ATTEMPTS = 3
ATTEMPT_SECONDS = 0.9
MEASUREMENT_SECONDS = 28


def target_sni(host):
    try:
        addr = socket.inet_aton(host)
        if addr[:3] in (b"\xa2\x9f\xc5", b"\xa2\x9f\xc6"):  # 162.159.197.0/24, 162.159.198.0/24
            return ZT_SNI
    except OSError:
        pass
    return SNI


def eligible(normalized, guide=None):
    """Shared address roles. Documentation never adds a target."""
    import network_reference

    guide = guide or network_reference.current()
    dns = set(guide["doh"] + network_reference.DEFAULT["doh"])
    wg = ipaddress.IPv4Network(guide["wireguard"])
    official = [
        v
        for v in normalized
        if not v.startswith("[")
        and v.partition(":")[0] not in dns
        and ipaddress.IPv4Address(v.partition(":")[0]) not in wg
    ]
    return official


def candidates():
    data, invalid = optional(CACHE)
    entries = data.get("entries", [])
    if invalid or not isinstance(entries, list) or len(entries) > 32:
        raise ControlError("入口候选无效，请先重新读取")
    normalized = list(dict.fromkeys(address(value) for value in entries))
    return eligible(normalized)


def publish(record):
    atomic(RESULT, json.dumps(record, ensure_ascii=False), 0o644)


def start():
    current = status()
    if current["backend"] != "masque" or current.get("protocol") != "MASQUE":
        raise ControlError("候选测量需要运行中的 MASQUE 主线路")
    if not candidates():
        raise ControlError("请先读取 IPv4 入口候选")
    with (RUN / "endpoint-quality.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ControlError("已有入口候选测量正在进行，请稍候查看结果") from None
        publish(dict(state="running", started_at=time.time()))
        try:
            subprocess.Popen(
                [sys.executable, "-B", __file__, "--worker", str(lock.fileno())],
                pass_fds=(lock.fileno(),),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            publish(dict(state="error", finished_at=time.time()))
            raise
    return dict(state="submitted")


def quic_handshake(host, port):
    sni = target_sni(host)
    result = command(
        [
            "curl",
            "-q",
            "-4",
            "-sS",
            "--head",
            "--http3-only",
            "--noproxy",
            "*",
            "--interface",
            "if!" + PEER,
            "--proto",
            "=https",
            "--max-time",
            str(ATTEMPT_SECONDS),
            "--resolve",
            f"{sni}:{port}:{host}",
            "-o",
            "/dev/null",
            "-w",
            "%{time_appconnect}",
            f"https://{sni}:{port}/",
        ],
        timeout=ATTEMPT_SECONDS + 0.15,
        check=False,
    )
    seconds = float(result.stdout)
    return (
        seconds * 1000 if result.returncode in (0, 28) and 0 < seconds <= ATTEMPT_SECONDS else None
    )


def tcp_handshake(host, port):
    sni = target_sni(host)
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.set_alpn_protocols(["h2"])
    start_at = time.monotonic()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as conn:
        conn.setsockopt(
            socket.SOL_SOCKET, getattr(socket, "SO_BINDTODEVICE", 25), PEER.encode() + b"\0"
        )
        conn.settimeout(ATTEMPT_SECONDS)
        conn.connect((host, int(port)))
        remaining = ATTEMPT_SECONDS - (time.monotonic() - start_at)
        if remaining <= 0:
            return None
        conn.settimeout(remaining)
        with context.wrap_socket(conn, server_hostname=sni) as encrypted:
            if encrypted.selected_alpn_protocol() != "h2":
                return None
    return (time.monotonic() - start_at) * 1000


def measure(entries, probe, *, deadline=None, quota=None, activity="survey", fallback=False):
    deferred = []
    mixed = (
        activity == "rescue"
        and quota is not None
        and probe is quic_handshake
        and any(v.endswith((":443", ":8443")) for v in entries)
    )
    # Mixed QUIC confirmation must not spend the TLS screening reserve.
    confirm_kind = "screen" if mixed else activity

    # Screen all candidates before spending three attempts per address.
    # Only complete observations can update ranking or failure history.
    def attempt(host, port, kind=activity):
        try:
            if quota is None:
                ms = probe(host, port)
            else:
                with admission(quota, kind):
                    ms = probe(host, port)
            if ms is not None and math.isfinite(ms) and ms > 0:
                return ms
        except Deferred:
            raise
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
            pass
        return None

    def screen(entry):
        if (
            deadline is not None
            and time.monotonic() + (ATTEMPT_SECONDS + 0.2) * ATTEMPTS > deadline
        ):
            deferred.append(entry)
            return None
        try:
            return attempt(
                *entry.rsplit(":", 1),
                kind="fallback" if fallback or probe is tcp_handshake else "screen",
            )
        except Deferred:
            deferred.append(entry)
            return None

    screened = {}

    def one(entry, *, priority=False):
        if (
            deadline is not None
            and time.monotonic() + (ATTEMPT_SECONDS + 0.2) * ATTEMPTS > deadline
        ):
            deferred.append(entry)
            return None
        host, port = entry.rsplit(":", 1)
        values, samples = [], []
        for i in range(ATTEMPTS):
            try:
                ms = (
                    screened[entry]
                    if i == 0 and entry in screened
                    else attempt(host, port, "fallback" if priority else confirm_kind)
                )
            except Deferred:
                deferred.append(entry)
                return None
            if priority and i == 1 and ms is None and len(usage(quota)) >= 20:
                # An inconclusive pair is never ranked. Keep the remaining
                # fallback slots for a complete TLS observation.
                deferred.append(entry)
                return None
            samples.append(None if ms is None else round(ms, 2))
            if ms is not None:
                values.append(ms)
        return dict(
            address=entry,
            samples_ms=samples,
            median_ms=round(median_number(values), 2) if values else None,
            failed=ATTEMPTS - len(values),
            attempts=ATTEMPTS,
        )

    with ThreadPoolExecutor(max_workers=2 if quota is not None else 4) as pool:
        if activity == "rescue" and quota is not None:
            # Bound the first pass so even a full 32-entry list leaves
            # opportunities to confirm a responding peer. Selector rotates.
            # Leave room for TLS after a QUIC blackout. With TLS only,
            # screen new addresses before spending credits on repeated misses.
            cap = 8 if mixed else 22 if fallback else 20
            batch = entries[:cap]
            deferred.extend(entries[cap:])
            # A faster worker must not borrow the last screening credit
            # ahead of the second peer already selected for this pair.
            # Under pressure, stop screening as soon as a live peer
            # responds. Retain three samples for any accepted candidate.
            offset = 0
            if mixed and len(usage(quota)) >= 12:
                for entry in batch:
                    screened[entry] = screen(entry)
                    offset += 1
                    if screened[entry] is not None or entry in deferred:
                        deferred.extend(batch[offset:])
                        batch = batch[:offset]
                        break
            # Re-evaluate before each pair, including TLS-only builds.
            # With a single screen left submit exactly the leading peer.
            ceiling = 22 if fallback or probe is tcp_handshake else 20
            for offset in range(offset, len(batch), 2):
                if len(usage(quota)) >= ceiling - 1:
                    deferred.extend(batch[offset + 1 :])
                    batch = batch[: offset + 1]
                    screened[batch[offset]] = screen(batch[offset])
                    break
                pair = batch[offset : offset + 2]
                screened.update(zip(pair, pool.map(screen, pair)))
            visited = [v for v in batch if v not in deferred]
            first = [v for v in batch if screened[v] is not None]
            missed = [v for v in batch if screened[v] is None and v not in deferred]
            # After failed QUIC, TLS may use slots 21 and 22. Finish the
            # first responding peer before another can split the last pair.
            priority = None
            partial = None
            if mixed and first and len(usage(quota)) >= 19:
                peer = first.pop(0)
                priority = one(peer, priority=True)
                if priority is None:
                    partial = peer
            confirmed = map(one, first)
            rows = [r for r in confirmed if r is not None]
            if priority:
                rows.insert(0, priority)
            # If QUIC is unavailable keep a chance for TLS rather than
            # spending the rest on addresses that did not answer.
            if mixed and not any(r["failed"] <= 1 for r in rows):
                deferred.extend(missed)
            else:
                if missed and len(usage(quota)) >= 22:
                    rows.extend(r for r in map(one, missed) if r is not None)
                else:
                    rows.extend(r for r in pool.map(one, missed) if r is not None)
        else:
            rows = [r for r in pool.map(one, entries) if r is not None]
    viable = [row for row in rows if row["failed"] <= 1]
    recommended = min(viable, key=lambda row: (row["failed"], row["median_ms"])) if viable else None
    result = dict(rows=rows, recommended=recommended["address"] if recommended else None)
    if activity == "rescue" and quota is not None:
        result["screened"] = visited
        if partial:
            result["partial"] = partial
    if deferred:
        result["deferred"] = sorted(deferred)
    return result


def probe_pool(entries, *, manual=False, recovery=False, quota=None):
    deadline = time.monotonic() + (MEASUREMENT_SECONDS - 2 if manual else 36)
    if recovery:
        deadline = time.monotonic() + 19
        # Keep the supervisor rotation. Sorting TLS ports first here starves QUIC-only peers.
    features = command(["curl", "-V"], timeout=2).stdout
    http3 = any(
        "HTTP3" in line.split() for line in features.splitlines() if line.startswith("Features:")
    )
    activity = "rescue" if recovery else "idle"
    quic = (
        measure(
            entries,
            quic_handshake,
            quota=quota,
            activity=activity,
            deadline=deadline - 8 if recovery else deadline,
        )
        if http3
        else None
    )
    seen = {r["address"] for r in quic["rows"]} if quic else set()
    if quic:
        quic["untested"] = [v for v in entries if v not in seen]
        if quic["recommended"]:
            return dict(quic, transport="quic")
    tcp = [v for v in entries if v.endswith((":443", ":8443"))]
    if recovery and quic and quic.get("partial") in tcp and len(usage(quota)) == 21:
        # Only one TLS screen plus two confirmations fit. Prefer the
        # address that gave the sole sign of life, never a partial verdict.
        tcp.remove(quic["partial"])
        tcp.insert(0, quic["partial"])
    if not tcp and quic:
        return dict(quic, transport="quic")
    result = dict(
        measure(
            tcp,
            tcp_handshake,
            quota=quota,
            activity=activity,
            deadline=deadline,
            fallback=recovery and http3,
        ),
        transport="tls_tcp" if manual else "tls",
    )
    if quic:
        result["quic_rows"] = quic["rows"]
        if recovery:
            result["quic_screened"] = quic.get("screened", [])
            result["screened"] = list(
                dict.fromkeys(result.get("screened", []) + quic.get("screened", []))
            )
        if quic.get("deferred"):
            completed = {row["address"] for row in result["rows"]}
            result["deferred"] = sorted(
                set(result.get("deferred", []) + quic["deferred"]) - completed
            )
    seen.update(r["address"] for r in result["rows"])
    result["untested"] = [addr for addr in entries if addr not in seen]
    return result


def in_namespace(entries):
    if entries != candidates():
        raise ControlError("候选已变化，请重新测量")
    return probe_pool(entries, manual=True)


def worker(fd):
    with os.fdopen(fd, "a"):
        try:
            current = status()
            entries = candidates()
            result = json.loads(
                net(
                    [sys.executable, "-B", __file__, "--probe"],
                    data=json.dumps(entries),
                    timeout=MEASUREMENT_SECONDS,
                ).stdout
            )
            latest = status()
            if (
                not same_line(current, latest)
                or latest.get("endpoint_generation") != current.get("endpoint_generation")
                or entries != candidates()
            ):
                publish(dict(state="stale", finished_at=time.time()))
                return
            publish(
                dict(
                    result,
                    state="done",
                    finished_at=time.time(),
                    runtime_id=current.get("runtime_id"),
                    endpoint_generation=current.get("endpoint_generation", ""),
                    candidate_entries=entries,
                )
            )
        except (OSError, ValueError, RuntimeError, KeyError, subprocess.TimeoutExpired):
            publish(dict(state="error", finished_at=time.time()))


if __name__ == "__main__":
    if sys.argv[1:] == ["--probe"]:
        print(json.dumps(in_namespace(json.load(sys.stdin))))
    elif len(sys.argv) == 3 and sys.argv[1] == "--worker":
        worker(int(sys.argv[2]))
