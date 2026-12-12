"""Read the official client's account network directory without changing selection."""

import os
import signal
import subprocess
import time

from warp_cli import InvalidDirectory, parse_directory

TOTAL_SECONDS = 17
ATTEMPT_SECONDS = 8
REAP_SECONDS = 0.25
MESSAGES = {
    "timeout": "读取账户出口超时；当前出口未更改，请稍后刷新。",
    "client_unavailable": "账户出口查询暂不可用；当前出口未更改，请检查 WARP 登录环境后刷新。",
    "format_changed": "客户端返回的出口目录格式无法识别；当前出口未更改，请核对客户端版本。",
}


class DirectoryError(RuntimeError):
    """Only fixed local codes/messages may cross the read-only RPC boundary."""

    def __init__(self, code, *, attempts=0, retryable=False):
        self.code = code if code in MESSAGES else "client_unavailable"
        self.attempts = attempts if type(attempts) is int and 0 <= attempts <= 2 else 0
        self.retryable = bool(retryable)
        super().__init__(MESSAGES[self.code])


def failure_receipt(error=None):
    error = error if isinstance(error, DirectoryError) else DirectoryError("client_unavailable")
    return dict(available=False, networks=[], error_code=error.code,
                message=MESSAGES[error.code], attempts=error.attempts, time=int(time.time()))


def parse_networks(text):
    return parse_directory(text).networks


def _reap(child, deadline):
    """Kill only this query's session; never wait indefinitely for inherited pipes."""
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return child.poll() is not None
    try:
        child.communicate(timeout=min(REAP_SECONDS, remaining))
        return True
    except subprocess.TimeoutExpired:
        return child.poll() is not None


def _transient(text):
    text = text.lower()
    return any(part in text for part in (
        "timed out", "timeout", "temporar", "connection reset", "connection refused",
        "failed to connect", "unable to connect", "network is unreachable", "network unavailable",
        "service unavailable", "daemon is not running", "try again", "busy",
        "error communicating with daemon", "deadline exceeded", "deadline has elapsed",
        "connection closed", "transport error", "error sending request",
    ))


def _query(deadline):
    # Separate read-only process: no registration, UCI, connect, or selected-vnet writes.
    from mplane import NS, ROOT

    args = [
        "ip",
        "netns",
        "exec",
        NS,
        "chroot",
        str(ROOT),
        "/usr/bin/warp-cli",
        "--accept-tos",
        "vnet",
        "--no-paginate",
    ]
    child = None
    attempt_deadline = min(deadline, time.monotonic() + ATTEMPT_SECONDS)
    try:
        try:
            child = subprocess.Popen(
                args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                start_new_session=True, env={**os.environ, "LC_ALL": "C", "LANG": "C"},
            )
        except OSError:
            raise DirectoryError("client_unavailable") from None
        remaining = attempt_deadline - time.monotonic() - REAP_SECONDS
        if remaining <= 0:
            reaped = _reap(child, attempt_deadline)
            raise DirectoryError("timeout", retryable=reaped)
        try:
            text, diagnostic = child.communicate(timeout=remaining)
        except subprocess.TimeoutExpired:
            reaped = _reap(child, attempt_deadline)
            raise DirectoryError("timeout", retryable=reaped) from None
        except UnicodeError:
            _reap(child, attempt_deadline)
            raise DirectoryError("format_changed") from None
        if child.returncode:
            # Inspect only for fixed transient markers, never echo upstream text.
            raise DirectoryError("client_unavailable", retryable=_transient((text + diagnostic)[:8192]))
        try:
            return parse_networks(text)
        except (InvalidDirectory, ValueError, TypeError):
            raise DirectoryError("format_changed") from None
    finally:
        if child is not None:
            for stream in (child.stdout, child.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass


def read_networks():
    deadline = time.monotonic() + TOTAL_SECONDS
    for attempt in (1, 2):
        try:
            networks = _query(deadline)
            return dict(available=True, networks=networks, time=int(time.time()), attempts=attempt)
        except DirectoryError as error:
            error.attempts = attempt
            if attempt == 2 or not error.retryable or deadline - time.monotonic() <= REAP_SECONDS:
                raise
