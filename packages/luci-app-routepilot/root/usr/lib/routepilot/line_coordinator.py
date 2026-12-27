"""One supervisor owns the line. Decisions can also be replayed without I/O."""

from contextlib import contextmanager
import fcntl
import json
import os
import subprocess
import time
from runtime import RUN, atomic, command
from public_errors import ControlError
from request_input import read_request

WINDOW = 60
RESERVE = 24
QUIET = 30


def decide(
    *,
    enabled,
    paused=False,
    restoring=False,
    offline=False,
    outage=False,
    overdue=False,
    pressure=False,
    busy=False,
    ready=False,
    due=False,
    elapsed=0,
    remaining=WINDOW,
    attempted=False,
    compare=False,
    daily=False,
    low=False,
    control_failed=False,
):
    """Return a single exclusive action. No network, files or wall clock here."""
    if not enabled:
        return "stop"
    if paused:
        return "hold"
    if restoring:
        return "restore"
    if offline:
        return "wan"
    if pressure:
        return "memory"
    if overdue:
        return "rebuild"
    if busy:
        return "wait"
    if outage:
        if control_failed:
            return "control"
        if not low and not attempted and remaining >= RESERVE:
            if due:
                return "probe"
            if ready and elapsed >= QUIET:
                return "trial"
        return "reconnect"
    if compare:
        return "compare"
    if daily:
        return "daily"
    return "probe" if due and not low else "healthy"


def missing_uplink():
    # Inspect the local routing decision only. A failed diagnostic is not a WAN verdict.
    try:
        result = command(["ip", "-j", "-4", "route", "get", "1.1.1.1"], timeout=1, check=False)
        if result.returncode:
            return "network is unreachable" in (result.stderr or "").lower()
        routes = json.loads(result.stdout)
        return isinstance(routes, list) and not routes
    except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired):
        return False


@contextmanager
def power_lock(run=None):
    """Serialize power commits with the short automatic mutation phase."""
    import endpoint_control as entry

    run = run or entry.RUN
    run.mkdir(parents=True, exist_ok=True)
    with (run / "line-power.lock").open("a") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield


def preference():
    import endpoint_control as entry

    data, invalid = entry.optional(entry.CONFIG.with_name("coordinator.json"))
    return (
        "active" if not invalid and data.get("mode") == "active" else "shadow",
        data.get("revision", "") if not invalid else "",
    )


def status():
    import endpoint_control as entry

    selected, revision = preference()
    receipt, _ = entry.optional(entry.RUN / "coordinator-ack.json")
    events, _ = entry.optional(entry.RUN / "coordinator.json")
    stamp = receipt.get("at")
    fresh = isinstance(stamp, (int, float)) and -2 <= time.time() - stamp <= 15
    confirmed = fresh and receipt.get("mode") == selected and receipt.get("revision") == revision
    history = events.get("history", []) if events.get("pid") == receipt.get("pid") else []
    return dict(
        mode=selected,
        revision=revision,
        confirmed=confirmed,
        observed=receipt.get("mode") if fresh else None,
        events=history,
    )


def mode():
    return preference()[0]


def configure(request_id):
    import endpoint_control as entry

    payload = read_request(entry.INPUT, request_id, 2048)
    if (
        not isinstance(payload, dict)
        or set(payload) != {"mode", "previous"}
        or (payload["mode"] not in ("shadow", "active"))
    ):
        raise ControlError("调度方式无效")
    with entry.locked():
        entry.reject_new_requests()
        if mode() != payload["previous"]:
            raise ControlError("调度方式已变化，请刷新")
        entry.durable(
            entry.CONFIG.with_name("coordinator.json"),
            {"mode": payload["mode"], "revision": request_id.split(":")[0]},
        )
    return dict(mode=payload["mode"], request_id=request_id.split(":")[0])


class Coordinator:
    """Only the supervisor calls this object. No second worker can own a switch."""

    def __init__(self, run=RUN):
        self.run = run
        self.active = False
        self.history = []
        self.last = None
        self.incident = None
        self.deadline = None
        self.attempted = False
        self.low = False
        self.offline = False
        self.stopping = lambda: False
        self.probing = False
        self.epoch = 0
        self.context = {}
        self.sequence = 0
        self.refresh_required = False
        self.last_ack = None
        self.next_ack = 0

    def observe(self, enabled, service, stall, *, paused=False, restoring=False, config_id=""):
        self.context = dict(
            config_id=config_id,
            runtime_id=getattr(service, "runtime_id", None),
            endpoint_generation=getattr(service, "endpoint_generation", None),
        )
        self.refresh_required = False
        selected, revision = preference()
        self.active = selected == "active"
        if (selected, revision) != self.last_ack or time.monotonic() >= self.next_ack:
            try:
                atomic(
                    self.run / "coordinator-ack.json",
                    json.dumps(
                        dict(mode=selected, revision=revision, pid=os.getpid(), at=time.time())
                    ),
                    0o644,
                )
                self.last_ack = (selected, revision)
                self.next_ack = time.monotonic() + 5
            except OSError:
                pass
        self.offline = bool(
            enabled and service.recovery_started is not None and missing_uplink()
        )
        began = service.recovery_started if enabled and service.compiled is None else None
        key = (id(service.plane), began) if began is not None else None
        if key != self.incident:
            self.incident = key
            self.attempted = False
            self.epoch += 1
        origin = stall.since if stall.since is not None else began
        self.deadline = min(origin + stall.limit, began + WINDOW) if key and origin is not None else None
        if not enabled or paused or restoring:
            self.record(decide(enabled=enabled, paused=paused, restoring=restoring))
        elif self.offline:
            self.record("wan")
        elif began is not None and key and self.last and self.last[0] != self.epoch:
            self.record("reconnect")

    def select(self, now, started, due, ready, control_failed, baseline):
        verdict = decide(
            enabled=not self.stopping(),
            offline=self.offline,
            low=self.low,
            outage=started is not None,
            elapsed=now - started if started is not None else 0,
            remaining=self.deadline - now if self.deadline is not None else WINDOW,
            attempted=self.attempted,
            ready=ready,
            due=due,
            control_failed=control_failed,
        )
        self.record(verdict, baseline)
        if self.stopping():
            return "stop"
        return verdict if self.active else baseline

    def can_commit(self):
        # Shadow controls who chooses the action, never its safety bounds.
        return (
            not self.stopping()
            and self.deadline is not None
            and self.deadline - time.monotonic() >= RESERVE
            and not self.attempted
            and not self.offline
        )

    def routine(self, *, busy, pressure=False, compare=False, daily=False, overdue=False):
        decision = decide(
            enabled=not self.stopping(),
            pressure=pressure,
            busy=busy,
            compare=compare,
            daily=daily,
            overdue=overdue,
        )
        if decision not in ("healthy", "wait"):
            self.record(decision)
        return decision

    def record(self, action, baseline=None):
        key = (self.epoch, self.active, action, baseline, self.context.copy())
        if key == self.last:
            return
        self.last = key
        self.sequence += 1
        self.history = (
            self.history
            + [
                dict(
                    **self.context,
                    task_id=self.sequence,
                    at=int(time.time()),
                    action=action,
                    baseline=baseline,
                    incident=self.epoch,
                    mode="active" if self.active else "shadow",
                )
            ]
        )[-24:]
        try:
            atomic(
                self.run / "coordinator.json",
                json.dumps(dict(history=self.history, pid=os.getpid())),
                0o644,
            )
        except OSError:
            pass  # Diagnostics must not break forwarding.
