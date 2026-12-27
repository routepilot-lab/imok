"""Apply a V3 form delta without session-wide UCI staging or a delayed commit RPC."""

import hashlib
import json
import re

import config_backup as backup
import config_gate as gate
import lan_discovery
import endpoint_control as entry
from line_coordinator import power_lock
from public_errors import ControlError
from request_input import claim_request
from runtime import atomic, command
from settings_schema import validate_devices, validate_live_scope, validate_row


def valid_name(name):
    return isinstance(name, str) and re.fullmatch("[a-zA-Z0-9_]{1,128}", name)


def fields(row):
    return {k: v for k, v in row.items() if not k.startswith(".")}


def check_value(value):
    items = value if isinstance(value, list) else [value]
    if not all(isinstance(v, str) and not re.search(r"[\x00-\x1f\x7f]", v) for v in items):
        raise ControlError("设置字段格式无效")


def conflict(name, key, before, current, proposed):
    # Do not echo arbitrary URLs, device identifiers or account fields.
    safe = {
        "update_hours",
        "dns_cache",
        "enabled",
        "ipv6_mode",
        "lan_mode",
        "mode",
        "scope",
        "preparing",
        "warp_protocol",
        "backend",
        "dns_transport",
    }
    values = (before, current, proposed)
    detail = ""
    if key in safe and all(
        isinstance(v, str) and re.fullmatch("[a-zA-Z0-9_-]{1,24}", v) for v in values
    ):
        detail = f"（打开时 {before}，现为 {current}，拟改为 {proposed}）"
    return ControlError(f"其他窗口已修改 {name}.{key}{detail}，本次未覆盖，请刷新后核对")


def protected(main, rows):
    if main.get("scope", "devices") != "devices":
        return {}
    return {
        (name, str(row.get("mac", "")).lower()): [row.get("ip", ""), row.get("name", "")]
        for name, row in rows.items()
        if row[".type"] == "policy"
        and row.get("enabled") == "1"
        and row.get("mode") != "direct"
        and row.get("egress_guard") == "1"
    }


def merge(values, edits, nonce, update, guard_ack=()):
    """Three-way merge only fields actually edited. Missing rows are never implicit deletes."""
    if not isinstance(edits, dict) or (update and edits):
        raise ControlError("保存请求无效")
    rows = {}
    for name, row in values.items():
        kind = row[".type"]
        if not valid_name(kind) or not valid_name(name):
            raise ControlError("配置节名称无效")
        rows[name] = {".type": kind, ".name": name, **fields(row)}
    if rows.get("main", {}).get(".type") != "main":
        raise ControlError(gate.STALE)
    for name, pair in edits.items():
        if not valid_name(name) or not isinstance(pair, list) or len(pair) != 2:
            raise ControlError("设置字段格式无效")
        old, new = pair
        kind = "main" if name == "main" else "policy"
        current = rows.get(name)
        if (current is None) != (old is None) or (current and current[".type"] != kind):
            raise ControlError(gate.STALE)
        if new is None:
            if kind != "policy" or not current or fields(current) != old:
                raise ControlError(gate.STALE)
            del rows[name]
            continue
        if kind == "policy" and current:
            if not isinstance(old, dict) or not isinstance(new, dict):
                raise ControlError("保存请求无效")
            # Bind even a one-field edit to its original device. A reassignment
            # must not carry over unrelated changes made to the prior device.
            identity = ("mac", "ip")
            if any(old.get(k) != current.get(k) for k in identity) or (
                any(old.get(k) != new.get(k) for k in identity) and old != fields(current)
            ):
                raise ControlError("设备或原策略已变化，请刷新后核对，本次未覆盖")
        if old is None:
            old = {}
            current = rows[name] = {".name": name, ".type": kind}
        if not isinstance(old, dict) or not isinstance(new, dict):
            raise ControlError("保存请求无效")
        for key in sorted(old.keys() | new.keys()):
            if old.get(key) == new.get(key):
                continue
            if not valid_name(key) or not backup.portable(kind, key):
                raise ControlError("设置包含不支持的字段，请刷新后重试")
            if current.get(key) not in (old.get(key), new.get(key)):
                raise conflict(name, key, old.get(key), current.get(key), new.get(key))
            if key in new:
                check_value(new[key])
                current[key] = new[key]
            else:
                current.pop(key, None)
        validate_row(kind, {k: v for k, v in current.items() if backup.portable(kind, k)})
    main = rows["main"]
    if not update:
        policies = [dict(row, id=k) for k, row in rows.items() if row[".type"] == "policy"]
        old_count = sum(r[".type"] == "policy" and r.get("enabled") == "1" for r in values.values())
        validate_devices(
            main, policies, previous_count=old_count if values["main"].get("scope") != "lan" else 0
        )
    before = protected(values["main"], values)
    after = protected(main, rows)
    lost = [[*key, *before[key]] for key in sorted(before.keys() - after.keys())]
    if list(guard_ack) != lost:
        raise ControlError("断网保护涉及的设备已变化，请刷新并重新确认")
    main["update_nonce" if update else "apply_nonce"] = nonce
    for row in rows.values():
        for key, value in fields(row).items():
            if not valid_name(key):
                raise ControlError("已有配置无法安全读回，未保存")
            check_value(value)
    return list(rows.values())


def write(payload):
    run = entry.RUN
    if not isinstance(payload, dict) or set(payload) - {"guard_ack"} != {
        "owner",
        "epoch",
        "update",
        "edits",
    }:
        raise ControlError("保存请求无效")
    owner = payload["owner"]
    if (
        not isinstance(payload.get("guard_ack", []), list)
        or not isinstance(owner, str)
        or not re.fullmatch("[0-9a-f]{32}", owner)
        or type(payload["update"]) is not bool
    ):
        raise ControlError("保存请求无效")

    def verify():
        lease = gate.read_lease(run)
        if (
            not lease
            or lease["owner"] != owner
            or lease["stage"] != "ready"
            or payload["epoch"] != gate.epoch(run)
            or backup.journal().exists()
            or backup.UCI.is_symlink()
            or hashlib.sha256(backup.UCI.read_bytes()).hexdigest() != lease["digest"]
        ):
            raise ControlError(gate.STALE)

    with power_lock(run):
        verify()
        values = json.loads(
            command(["ubus", "call", "uci", "get", '{"config":"routepilot"}'], timeout=3).stdout
        )["values"]
        rows = merge(
            values, payload["edits"], owner, payload["update"], payload.get("guard_ack", [])
        )
        content = backup.staged_content(rows, timeout=3)

        # No other imOK writer (including stop) can commit between this
        # comparison and rename. A stalled or superseded request fails closed.
        def check_commit():
            # Uses the merged snapshot, never the LAN list from either browser.
            # Rule refreshes have no edits. Disabled configurations may be incomplete.
            main = next(row for row in rows if row[".name"] == "main")
            if not payload["update"] and main.get("enabled") == "1":
                policies = [row for row in rows if row[".type"] == "policy"]
                validate_live_scope(main, policies, lambda: lan_discovery.lan_interfaces(timeout=2))
            verify()

        atomic(backup.UCI, content, before_replace=check_commit)
        entry.sync_directory(backup.UCI.parent)
        (run / "config-writer.json").unlink()
    return {"nonce": owner, "saved": True}


def result(token):
    """Check the committed marker after a lost reply, never replay the edits."""
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}:(apply|update)", token):
        raise ControlError("保存请求无效")
    owner, kind = token.split(":")
    with power_lock(entry.RUN):
        # Fence the original RPC even if the read itself fails. write() must
        # re-check this exact lease before it can replace the configuration.
        lease = gate.read_lease(entry.RUN)
        if lease and lease["owner"] == owner and lease["stage"] == "ready":
            (entry.RUN / "config-writer.json").unlink(missing_ok=True)
        values = json.loads(
            command(["ubus", "call", "uci", "get", '{"config":"routepilot"}'], timeout=3).stdout
        )["values"]
        saved = values["main"].get(kind + "_nonce") == owner
        if saved:
            entry.sync_directory(backup.UCI.parent)
        return dict(request_id=owner, saved=saved, nonce=owner if saved else "")


def commit(request_id):
    with claim_request(entry.RUN / "settings-input", request_id, 2 * 1024 * 1024) as payload:
        return dict(write(payload), request_id=request_id.split(":")[0])
