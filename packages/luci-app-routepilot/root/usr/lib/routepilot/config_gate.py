"""Serialize plugin configuration writers, including LuCI's multi-RPC save.

Lock order: backend -> endpoint -> power/config. Never acquire either outer
lock here. A 5.3 form has a revocable reservation until settings_write owns
the lock. Legacy 5.2 browsers stage and commit via their own session.
"""

from contextlib import contextmanager
import hashlib
import json
import re
import time
import uuid

from line_coordinator import power_lock
from public_errors import ControlError
from runtime import atomic

BUSY = "另一个窗口正在保存设置，请稍后重试"
STALE = "配置已变化，请刷新后再保存"


def epoch(run):
    try:
        return (run / "config-epoch").read_text().strip()
    except FileNotFoundError:
        return "0"


def invalidate_views(run):
    atomic(run / "config-epoch", uuid.uuid4().hex, 0o644)


def read_lease(run):
    path = run / "config-writer.json"
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    if time.monotonic() < value["until"]:
        return value
    return None


@contextmanager
def writer(*, run=None, stop=False):
    import endpoint_control as entry

    run = run or entry.RUN
    while True:
        with power_lock(run):
            lease = read_lease(run)
            if lease and not stop:
                raise ControlError(BUSY)
            if not lease or lease["stage"] != "committing":
                if lease:
                    (run / "config-writer.json").unlink(missing_ok=True)
                yield
                return
        # The browser has already entered the commit RPC. Let it finish,
        # then commit the stop last. Never sleep holding the writer lock.
        time.sleep(0.05)


def reserve(token):
    return session(token, "begin")


def prepare(token):
    return session(token, "ready")


def validate(token):
    return session(token, "committing")


def release(token):
    return session(token, "finish")


def session(token, stage):
    import config_backup as backup
    import endpoint_control as entry

    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}:(?:0|[0-9a-f]{32})", token):
        raise ControlError("保存请求无效")
    owner, base = token.split(":")
    run = entry.RUN
    path = run / "config-writer.json"
    with power_lock(run):
        active = read_lease(run)
        if stage == "finish":
            if active and active["owner"] == owner:
                if (
                    active["stage"] == "committing"
                    and active["digest"] != hashlib.sha256(backup.UCI.read_bytes()).hexdigest()
                ):
                    invalidate_views(run)
                path.unlink(missing_ok=True)
            return dict(request_id=owner, epoch=epoch(run))
        if base != epoch(run) or backup.journal().exists():
            raise ControlError(STALE)
        digest = hashlib.sha256(backup.UCI.read_bytes()).hexdigest()
        if stage == "begin":
            if active:
                raise ControlError(BUSY)
        elif (
            not active
            or active["owner"] != owner
            or active["stage"] != "begin"
            or active["digest"] != digest
        ):
            raise ControlError(STALE)
        atomic(
            path,
            json.dumps(
                dict(
                    owner=owner,
                    digest=digest,
                    stage=stage,
                    until=time.monotonic() + (30 if stage == "begin" else 10),
                )
            ),
        )
        return dict(request_id=owner)
