"""Opt-in MASQUE standby selection. Only the supervisor may alter the endpoint."""

from concurrent.futures import Future
import fcntl
import ipaddress
import json
import math
import sys
import threading
import time
import uuid

from incident import reserve
import endpoint_control as entry
import endpoint_quality as quality
import line_coordinator
import mplane
import network_reference
from masque_config import expected_exit, resolve_exit
from line_executor import execute
from warp_cli import TunnelStatus, parse_selected_network, parse_settings, read_status

INTERVAL = 1800
FAILURE_DELAY = 30
RETRY = 120
COOLDOWN = 1800
# Known alternate for the ZT client, never an assertion about the official list.
SUPPLEMENTS = {"162.159.197.2:443": "162.159.197.1:443", "162.159.197.2:8443": "162.159.197.1:8443"}


def pool(cache=None):
    if cache is None:
        cache = entry.read(entry.CACHE, {})
    values = cache.get("entries")
    if (
        cache.get("source") != "official_client_cached_config"
        or not isinstance(values, list)
        or not 1 <= len(values) <= 32
    ):
        return [], []
    normalized = dict.fromkeys(entry.address(v) for v in values)
    guide = network_reference.current()
    official = quality.eligible(normalized, guide)
    masque = ipaddress.IPv4Network(guide["masque"])
    extra = [
        alt
        for src, alt in SUPPLEMENTS.items()
        if src in official
        and alt not in official
        and ipaddress.IPv4Address(alt.partition(":")[0]) in masque
    ]
    return official, quality.eligible(extra, guide)


def survey(entries, *, recovery=False, excluded=()):
    official, extra = pool()
    if (
        not entries
        or len(entries) != len(official + extra)
        or set(entries) != set(official + extra)
    ):
        raise ValueError("候选已变化")
    if recovery:
        # Validate the complete cache before narrowing it. A handshake
        # with the failed current peer must never end fallback discovery.
        skip = set(excluded)
        skip.add(entry.override())
        entries = [v for v in entries if v not in skip]
    return quality.probe_pool(entries, recovery=recovery, quota=entry.RUN)


def measure_async(future, entries):
    # Keep the supervisor responsive even if a whole path times out.
    try:
        # A hung idle probe cannot own the only recovery window. Bound each
        # class to one reader, even across a selector or supervisor restart.
        urgent = getattr(future, "recovery", False)
        slot = "endpoint-recovery-quality.lock" if urgent else "endpoint-quality.lock"
        with (entry.RUN / slot).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = mplane.net(
                [sys.executable, "-B", __file__, "--recovery-survey" if urgent else "--survey"],
                data=json.dumps(
                    dict(entries=entries, excluded=future.excluded)
                    if urgent and getattr(future, "excluded", ())
                    else entries
                ),
                timeout=22 if urgent else 40,
            )
            future.set_result(json.loads(result.stdout))
    except Exception as error:
        future.set_exception(error)


def rank(result, entries, current, excluded, history=None):
    if result.get("transport") not in ("quic", "tls"):
        raise ValueError("无效的入口测量方式")
    rows = []
    seen = set()
    for row in result["rows"]:
        addr, failed, latency = row["address"], row["failed"], row["median_ms"]
        if (
            addr not in entries
            or (result["transport"] == "tls" and not addr.endswith((":443", ":8443")))
            or addr in seen
            or row["attempts"] != quality.ATTEMPTS
            or type(failed) is not int
            or not 0 <= failed <= quality.ATTEMPTS
        ):
            raise ValueError("无效的入口测量")
        seen.add(addr)
        if (
            addr == current
            or addr in excluded
            or failed > 1
            or not math.isfinite(latency)
            or latency <= 0
        ):
            continue
        rows.append(row)
    host = current.partition(":")[0]

    def cost(row):
        addr = row["address"]
        median = row["median_ms"]
        values = [
            v
            for v in (row.get("samples_ms") or [])
            if isinstance(v, (int, float)) and math.isfinite(v) and v > 0
        ]
        spread = max(values) - min(values) if len(values) > 1 else 0
        past = (history or {}).get(addr, median)
        # Reliability first. Prefer a different host only for close candidates.
        return (
            row["failed"],
            median
            + min(80, spread / 4)
            + min(60, max(0, past - median) / 4)
            + (20 if addr.partition(":")[0] == host else 0),
        )

    return sorted(rows, key=cost)


def prepare(service, main, cfg, previous, target):
    vnet = resolve_exit(main)
    expected = expected_exit(main)
    source = "configured"
    if not expected:
        verified = service.verified_exit
        if not verified or verified[0] is not service.plane or verified[1] != vnet:
            return None
        expected, source = verified[2], "verified_session"
    record = entry.validate_transaction(
        dict(
            revision=cfg["revision"],
            generation=uuid.uuid4().hex,
            automatic=True,
            previous=previous,
            target=target,
            vnet=vnet,
            baseline=expected,
            baseline_source=source,
            phase="apply",
            state="applying",
            time=time.time(),
        )
    )
    if not entry.capability().get("supported"):
        return None
    cli = mplane.cli
    if (
        (parse_settings(cli("settings", timeout=3).stdout) or {}).get("protocol") != "MASQUE"
        or parse_selected_network(cli("vnet", "--no-paginate", timeout=3).stdout) != vnet
        or entry.main_context(entry.read_config(timeout=3)["main"]) != entry.main_context(main)
        or entry.override() != previous
        or read_status(cli, timeout=3) not in (TunnelStatus.DISCONNECTED, TunnelStatus.CONNECTING)
    ):
        return None
    return record


class Selector:
    def __init__(self, revision):
        self.revision = revision
        self.job = self.context = self.result = None
        self.next_check = self.next_switch = 0
        self.cooling = {}
        self.failures = {}
        self.good = {}
        self.hard = {}
        self.loaded = False
        self.history = {}
        self.history_key = None
        self.last_status = None
        self.wan_proof = None
        self.cursor = 0
        self.unseen = set()

    def wan_ready(self, budget, key):
        warm = self.wan_proof
        if warm and warm[0] == key and 0 <= time.monotonic() - warm[1] <= 3:
            return True
        self.wan_proof = None
        alive = budget.direct(key)
        if alive is True:
            self.wan_proof = (key, budget.wan_finished)
        return alive

    def publish(self, state, **fields):
        value = dict(state=state, revision=self.revision, **fields)
        if value != self.last_status:
            entry.atomic(entry.RUN / "endpoint-auto.json", json.dumps(value))
            self.last_status = value

    def tick(self, manager, service, main, cfg, applied):
        # Called under both endpoint and backend locks, after recovery checks.
        if (
            main.get("enabled") != "1"
            or service.backend != "masque"
            or not service.plane.owned
            or service.update_job
            or manager.comparing
            or service.plane.protocol != "MASQUE"
            or main.get("warp_protocol", "auto") not in ("auto", "MASQUE")
            or applied.get("state") not in ("applied", "preserved")
        ):
            self.publish("paused")
            return False
        previous = entry.override()
        if previous != applied.get("target", ""):
            self.publish("changed")
            return False
        cache = entry.read(entry.CACHE, {})
        official, extra = pool(cache)
        entries = official + extra
        if not entries:
            self.publish("empty")
            return False
        coord = getattr(manager, "coordinator", None)
        now = time.monotonic()
        started = service.recovery_started
        outage = service.compiled is None and started is not None
        generation = applied.get("generation", applied.get("revision", ""))
        session = getattr(service, "runtime_id", "")
        key = (
            ("outage", started) if outage else ("online", session),
            generation,
            service.plane,
            getattr(service.plane, "client_pid", None),
            cfg["revision"],
            entry.main_context(main),
            entries,
            previous,
        )
        history_key = (tuple(entries), entry.main_context(main), cfg["revision"])
        ledger = entry.CONFIG.with_name("endpoint-cooldown.json")
        if not self.loaded or any(t <= now for t in self.hard.values()):
            try:
                refreshed = reserve(ledger, None, 0, now, COOLDOWN, 128, applied=applied)
                for old in self.hard:
                    if self.cooling.get(old) == self.hard[old]:
                        self.cooling.pop(old)
                self.hard = refreshed
                self.cooling.update(refreshed)
                self.loaded = True
            except (OSError, RuntimeError, ValueError):
                self.publish("error")
                return False
        if self.history_key != history_key:
            self.history_key = history_key
            self.unseen.clear()
            self.failures.clear()
            self.history.clear()
            self.good.clear()
            self.hard = {a: t for a, t in self.hard.items() if t > now}
            self.cooling = self.hard.copy()
        if self.context != key:
            self.good.clear()
            if self.job and self.job[0] != key:
                # Detached workers own only their Future, never a published result.
                self.job = None
            self.context, self.result, self.next_check = key, None, 0
        if coord:
            coord.context["endpoint_generation"] = generation
            coord.probing = bool(self.job and not self.job[2].done())
        # Preflight while the second survey is in flight. The same WAN proof
        # can cover any candidate in this exact revision and outage, never a new one.
        budget = getattr(coord, "budget", None)
        proof_key = (
            (
                "trial",
                coord.epoch,
                started,
                generation,
                id(service.plane),
                cfg["revision"],
                previous,
                tuple(entries),
            )
            if budget
            else None
        )
        if (
            budget
            and outage
            and self.job
            and not self.job[2].done()
            and now - started >= FAILURE_DELAY
            and coord.can_commit()
            and not coord.offline
            and not line_coordinator.missing_uplink()
        ):
            self.wan_ready(budget, proof_key)
        if self.job:
            context, launched, future, snapshot = self.job
            if not future.done():
                return False
            self.job = None
            if context == key and (not outage or launched >= started) and now - launched <= 60:
                self.next_check = now + RETRY
                try:
                    data = future.result()
                    rank(data, entries, "", set())
                except BlockingIOError:
                    self.next_check = now + (1 if outage else 5)
                    self.publish("busy", retry_seconds=1 if outage else 5)
                    return False
                except Exception:
                    self.next_check = now + (5 if outage else RETRY)
                    self.publish("error", retry_seconds=5 if outage else RETRY)
                    return False
                self.result = dict(data, checked_at=time.time(), measured=now, snapshot=snapshot)
                self.next_check = now + INTERVAL
                if outage and data.get("screened"):
                    # Keep progress across retries and subsequent outages.
                    # A budget denial is not a failed handshake.
                    visited = data.get("quic_screened") or data["screened"]
                    pending = self.unseen or set(entries)
                    self.unseen = pending - set(visited) - {previous} - set(self.hard)
                    self.cursor += max(0, len(visited) - 1)
                viable = rank(data, entries, "", set())
                deferred = set(data.get("deferred", ()))
                if not viable and not deferred:
                    # A shared outage is not evidence against individual peers.
                    self.good.clear()
                    self.failures.clear()
                    if outage:
                        self.next_check = now + 5
                observed = {r["address"] for r in data["rows"]}
                if deferred and outage and not viable:
                    self.next_check = now + 6
                for addr in set(self.good) - observed - deferred:
                    self.good.pop(addr)
                for row in data["rows"] if viable else ():
                    addr = row["address"]
                    bad = row["failed"] > 1
                    self.failures[addr] = self.failures.get(addr, 0) + 1 if bad else 0
                    if self.failures[addr] >= 3:
                        self.cooling[addr] = now + 6 * 3600
                    if not bad:
                        ms = row["median_ms"] + 120 * row["failed"]
                        self.history[addr] = (self.history.get(addr, ms) * 3 + ms) / 4
                    if row["failed"] or self.hard.get(addr, 0) > now:
                        self.good.pop(addr, None)
                    elif self.cooling.get(addr, 0) > now:
                        self.good[addr] = self.good.get(addr, 0) + 1
                        if self.good[addr] >= 2:
                            self.cooling.pop(addr)
                            self.good.pop(addr)
                        elif outage:
                            # Launch confirmation immediately if it can finish
                            # with room for final authorization and rollback.
                            elapsed = now - launched
                            latest = started + line_coordinator.WINDOW - line_coordinator.RESERVE
                            self.next_check = now if now + elapsed + 3 <= latest else now + 5
                # Do not discard an actionable result to reconfirm an unrelated
                # soft-cooled peer. Hard cooldowns and the current peer still veto.
                if outage and any(
                    r["address"] != previous
                    and self.hard.get(r["address"], 0) <= now
                    and self.cooling.get(r["address"], 0) <= now
                    for r in viable
                ):
                    self.next_check = now + RETRY
            else:
                self.next_check = 0
        due = now >= self.next_check or bool(
            outage and self.result and now - self.result["measured"] >= RETRY
        )
        if due and coord:
            action = coord.select(
                now,
                started if outage else None,
                True,
                False,
                service.reconnect.control_path == "failed",
                "probe",
            )
            if action != "probe":
                self.publish("deferred", reason=action)
                return False
        if due:
            self.result = None
            future = Future()
            future.recovery = outage
            future.excluded = [a for a in entries if self.hard.get(a, 0) > now or a == previous]
            # Rotate unobserved candidates between bounded batches. Retry a
            # promising soft-cooled peer first so its second sample is possible.
            offset = self.cursor % len(entries)
            batch = entries[offset:] + entries[:offset]
            batch.sort(
                key=lambda a: (
                    a in self.hard,
                    not self.good.get(a),
                    outage and a not in self.unseen,
                    outage and self.cooling.get(a, 0) > now,
                    self.history.get(a, float("inf")) if outage else 0,
                )
            )
            self.cursor += 1
            threading.Thread(target=measure_async, args=(future, batch), daemon=True).start()
            # Keep the UI evidence tied to the line and candidate list at launch.
            # The display snapshot is independent of the failover decision.
            snapshot = dict(
                runtime_id=session,
                endpoint_generation=generation,
                candidate_entries=official,
            )
            self.job = key, now, future, snapshot
            if coord:
                coord.probing = True
            self.publish("measuring", extra=extra)
            return False
        if not self.result:
            return False
        self.cooling = {
            a: until for a, until in self.cooling.items() if until > now and a in entries
        }
        # In official auto mode the active peer is unknown. If the entire
        # official list shares one IP, prefer another address during an outage.
        primary = previous
        if not primary and len({v.partition(":")[0] for v in official}) == 1:
            primary = official[0].partition(":")[0] + ":0"
        ranked = rank(self.result, entries, primary, self.cooling, self.history)
        fallback = [
            addr
            for addr in official
            if self.result["transport"] == "tls"
            and addr.rpartition(":")[2] in {"500", "1701", "4500", "4443", "8095"}
            and addr not in {r["address"] for r in self.result.get("quic_rows", [])}
            and addr not in self.result.get("deferred", ())
            and addr != previous
            and addr not in self.cooling
        ]
        self.publish(
            "ready" if ranked else "standby" if fallback else "unavailable",
            fallback=fallback,
            extra=extra,
            checked_at=self.result["checked_at"],
            transport=self.result["transport"],
            ranked=ranked,
            rows=self.result["rows"],
            quic_rows=self.result.get("quic_rows", []),
            untested=self.result.get("untested", []),
            cooldown_until={k: int(time.time() + v - now) for k, v in self.cooling.items()},
            cooling=list(self.cooling),
            **self.result["snapshot"],
        )
        if (
            not (ranked or fallback)
            or not outage
            or now - started < FAILURE_DELAY
            or now < self.next_switch
            or service.reconnect.control_path == "failed"
        ):
            return False
        if coord and coord.select(now, started, False, True, False, "trial") != "trial":
            return False
        target = ranked[0]["address"] if ranked else fallback[0]
        record = prepare(service, main, cfg, previous, target)
        if not record:
            self.publish("unconfirmed")
            return False
        if coord:
            if (
                not coord.can_commit()
                or entry.settings()["revision"] != cfg["revision"]
                or (coord.active and line_coordinator.mode() != "active")
            ):
                coord.record("deferred")
                return False
        # Persist intent before mutation. A crash cannot leave an unprotected retry.
        if budget:
            online = (
                False
                if coord.offline or line_coordinator.missing_uplink()
                else self.wan_ready(budget, proof_key)
            )
            if online is None:
                return False
            self.wan_proof = None
            if not online or not coord.can_commit() or not budget.action():
                coord.record("deferred")
                self.publish("deferred")
                return False
        try:
            self.hard = reserve(ledger, target, now + COOLDOWN, now, COOLDOWN, 128, intent=record)
        except OSError:
            if coord:
                coord.record("deferred")
            manager.halt_recovery(record)
            raise entry.RecoveryBlocked(manager.process_block) from None
        except (RuntimeError, ValueError):
            if coord:
                coord.record("deferred")
            self.publish("error")
            return False
        if coord:
            coord.record("switching")
        self.cooling[target] = now + COOLDOWN
        self.publish("switching", target=target)
        if not execute(manager, service, main, record):
            if coord:
                coord.record("deferred")
            self.next_switch = now + 5
            self.publish("deferred")
            return False
        now = time.monotonic()
        self.next_switch = now + RETRY
        add, remove = (previous, target) if record["exit_verified"] else (target, None)
        try:
            self.hard = reserve(ledger, add, now + COOLDOWN, now, COOLDOWN, 128, remove=remove)
            self.cooling.pop(remove, None)
            self.cooling.update(self.hard)
        except (OSError, ValueError, RuntimeError):
            self.loaded = False
            if coord:
                coord.record("deferred")
            self.publish("error")
            return True
        self.next_check = 0
        if coord:
            coord.record("verified" if record["exit_verified"] else "restored")
        self.publish("verified" if record["exit_verified"] else "restored", target=record["target"])
        return True


if __name__ == "__main__" and sys.argv[1:] in (["--survey"], ["--recovery-survey"]):
    payload = json.load(sys.stdin)
    if isinstance(payload, dict) and sys.argv[1] == "--recovery-survey":
        print(json.dumps(survey(payload["entries"], recovery=True, excluded=payload["excluded"])))
    else:
        print(json.dumps(survey(payload, recovery=sys.argv[1] == "--recovery-survey")))
