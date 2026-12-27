"""Single mutation path for explicit and automatic changes of WARP entry.

The caller owns the backend and endpoint locks. Never hold the writer lock
during withdrawal, connection setup or a network probe. A changed power/config
generation permits cleanup but cannot authorize another connect.
"""

import time

import config_gate
import endpoint_control as entry
import line_coordinator as lines
import mplane
from public_errors import ControlError
from probe_budget import admission
from masque_config import selected_exit, expected_exit
from warp_cli import TunnelStatus, read_status


class Cancelled(ControlError):
    """This request lost authority. Resume only from a fresh supervisor pass."""


class Saving(Cancelled):
    """A writer is still staging. No evidence that the user's intent changed."""


def dispatch(checkpoint, invoke, *, run=None):
    """Serialize only the final local check + command with power commits."""
    if checkpoint is None:
        return invoke()
    with lines.power_lock(run):
        checkpoint()
        return invoke()


def ordinary_check(coord, main, reader):
    # Capture before I/O. Include changes without an apply nonce, but not the
    # derived LAN data which is absent from the persisted configuration.
    expected = {k: v for k, v in main.items() if k != "lan_networks"}

    def check():
        try:
            fresh = reader(timeout=2)["main"]
        except Exception as error:
            raise Cancelled("无法确认最新线路设置") from error
        if (
            coord.stopping()
            or expected != {k: v for k, v in fresh.items() if k != "lan_networks"}
            or not (fresh.get("enabled") == "1" or fresh.get("preparing") == "1")
        ):
            raise Cancelled("开关或线路设置已变化")
        if config_gate.read_lease(coord.run):
            raise Saving(config_gate.BUSY)

    return check


def check_context(manager, expected):
    """Also protect reconnects from a prior journal or explicit recovery."""
    coord = getattr(manager, "coordinator", None)
    current = entry.read_config(timeout=2)["main"]
    if entry.main_context(current) != expected or (coord and coord.stopping()):
        if coord:
            coord.refresh_required = True
        raise Cancelled("开关或线路设置已变化")
    if config_gate.read_lease(entry.RUN):
        if coord:
            coord.refresh_required = True
        raise Saving(config_gate.BUSY)
    return current


class Transition:
    def __init__(self, manager, service, main, record):
        self.manager = manager
        self.service = service
        self.record = record
        self.coord = getattr(manager, "coordinator", None)
        self.disconnected = False
        self.auto = bool(record.get("automatic"))
        self.expected = entry.main_context(dict(main))
        self.old = entry.read(entry.APPLIED, {})
        self.bounded = self.auto and self.coord is not None

    def refresh(self):
        if self.coord:
            self.coord.refresh_required = True

    def check(self, *, before=False, live=False):
        try:
            current = check_context(self.manager, self.expected)
            if (
                current.get("enabled") != "1"
                or entry.settings()["revision"] != self.record["revision"]
            ):
                raise Cancelled("开关或线路设置已变化")
            if before and entry.override() != self.record["previous"]:
                raise Cancelled("当前入口已变化")
            if live:
                if lines.missing_uplink():
                    raise Cancelled("宽带路由不可用，等待恢复")
                # Only automatic failover needs a *current* failed tunnel.
                state = read_status(mplane.cli, timeout=2)
                if state not in (TunnelStatus.DISCONNECTED, TunnelStatus.CONNECTING):
                    raise Cancelled("主线路已恢复或状态未确认")
            if self.bounded:
                c = self.coord
                if (lines.mode() == "active") != c.active or c.deadline is None:
                    raise Cancelled("调度方式已变化")
                if before and not c.can_commit():
                    raise Cancelled("恢复窗口不足")
                if not before and time.monotonic() >= c.deadline - 14:
                    raise Cancelled("已预留回退时间")
            return current
        except Cancelled:
            raise
        except Exception as exc:
            raise Cancelled("无法确认最新线路状态") from exc

    def restore_only(self, *, changed, defer=False):
        # Never label restoration of the setting as restoration of the tunnel.
        r = self.record
        self.refresh()
        if changed:
            r.update(state="rolling_back", phase="rollback")
            entry.durable(entry.TRANSACTION, r)
            def check_cleanup(*, final=False):
                # A stop still permits cleanup. A different exit never does.
                live = entry.read_config(timeout=2)["main"]
                old = self.expected["config"]
                if selected_exit(live) != selected_exit(old) or expected_exit(live) != expected_exit(old):
                    raise ControlError("出口设置已变化，请核对原入口")
                entry.check_restore(r, live, final=final)

            with lines.power_lock():
                check_cleanup()
                mplane.cli("disconnect", timeout=4)
            with lines.power_lock():
                check_cleanup()
                entry.set_override(r["previous"], timeout=4, wait=False)
            entry.wait_override(r["previous"])
            with lines.power_lock():
                check_cleanup(final=True)
            r.update(
                state="preserved",
                phase="restored",
                connected=False,
                exit_verified=False,
                attempted=r["target"],
                target=r["previous"],
                time=time.time(),
            )
        elif self.auto:
            r = self.old
        if defer:
            # Preserve the last acknowledged revision, so the next pass
            # considers the latest preference instead of consuming this one.
            r = self.old
        elif not self.auto:
            r.update(
                settings_restored=changed,
                disconnected=self.disconnected,
                state="rejected",
                phase="cancelled",
                connected=False,
                exit_verified=False,
                message="操作已取消，请核对开关和线路后重新提交",
                time=time.time(),
            )
        entry.durable(entry.APPLIED, r)
        entry.remove_durable(entry.TRANSACTION)

    def connect(self):
        r = self.record
        self.check()
        plane = self.service.plane
        if self.auto:
            deadline = time.monotonic() + 15
            if self.bounded:
                deadline = min(deadline, self.coord.deadline - 14)
            state = plane.connect(
                r["vnet"], deadline=deadline, keep_selection=True, checkpoint=self.check
            )
            self.check()
            if state is not TunnelStatus.CONNECTED or plane.protocol != "MASQUE":
                raise ControlError("新入口或原出口未确认")
            with admission(entry.RUN,"final"):
                if plane.probe(strict=True, timeout=3 if self.bounded else 5) != r["baseline"]:
                    raise ControlError("新入口或原出口未确认")
        else:
            entry.verify_connection(self.service, r["vnet"], r["baseline"], checkpoint=self.check)
        if entry.override() != r["target"]:
            raise ControlError("入口读回不匹配")
        self.check()

    def run(self):
        r = self.record
        # Do not withdraw a healthy manual line for an already stale request.
        if not self.auto:
            try:
                self.check(before=True)
            except Cancelled as exc:
                self.restore_only(changed=False, defer=isinstance(exc, Saving))
                return False
        entry.durable(entry.TRANSACTION, r)
        entry.durable(entry.APPLIED, r)
        if not self.auto:
            from supervisor import output

            output(
                "reconnecting",
                "正在应用入口；"
                + (
                    "将暂停受保护设备的外网访问"
                    if self.service.egress_guard.selectors
                    else "将短暂撤回接管并允许宽带直连"
                )
                + "，恢复后重新验证原出口",
                endpoint_generation=r["revision"],
            )
        if not self.service.suspend_capture():
            if not self.auto:
                raise ControlError("接管撤回未确认，未切换入口")
            self.restore_only(changed=False)
            return False
        changed = False
        try:
            with lines.power_lock():
                self.check(before=True, live=self.auto)
                self.disconnected = True
                mplane.cli("disconnect", timeout=2 if self.bounded else 4)
            with lines.power_lock():
                self.check(before=True)
                if self.bounded:
                    self.coord.attempted = True
                changed = True
                entry.set_override(r["target"], timeout=2 if self.bounded else 4)
            r.update(state="verifying", phase="verify")
            entry.durable(entry.APPLIED, r)
            self.connect()
        except Cancelled as exc:
            self.restore_only(changed=changed, defer=isinstance(exc, Saving))
            return False
        except Exception:
            if self.auto:
                self.restore_only(changed=True)
            else:
                try:
                    self.check()
                    self.manager.rollback(self.service, r, checkpoint=self.check)
                except Cancelled as exc:
                    self.restore_only(changed=True, defer=isinstance(exc, Saving))
                    return False
        else:
            r.update(
                state="applied", phase="done", connected=True, exit_verified=True, time=time.time()
            )
            self.manager.finish_verified(r)
            entry.clean_warning()
        if self.auto:
            self.service.endpoint_proof = (self.service.plane, r["vnet"], r["baseline"])
        return True


def execute(manager, service, main, record):
    transaction = Transition(manager, service, main, record)
    try:
        return transaction.run()
    except Exception as exc:
        if not manager.process_block:
            manager.halt_recovery(record)
        if transaction.auto:
            raise entry.RecoveryBlocked(manager.process_block) from exc
        raise ControlError("入口操作或恢复未确认，主线路暂停，请核对恢复记录") from exc
