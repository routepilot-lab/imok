"""WARP maintenance: metadata checks never install; writes require a bound plan.

Only the owned Debian 12 ARM64 runtime is managed. All cloud identities remain
private. No route, DNS, UCI, registration, or Cloudflare API is changed here.
"""

from contextlib import contextmanager
from datetime import datetime
import fcntl
import ctypes
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid

from runtime import RUN, atomic, read_config
from request_input import claim_request, prepare_requests
from public_errors import ControlError
from warp_cli import VERSION, VERIFIED_VERSIONS, parse_version
import runtime_bootstrap as bootstrap

BASE = Path("/opt/routepilot")
PRIVATE = Path("/etc/routepilot/warp-maintenance")
SOURCE = "https://pkg.cloudflareclient.com/"
KEY_SHA256 = "0f37fc298c98e88ee3c0ee68c95b69f1dba9eb477abe3167e13982105911264d"
MAX_UPLOAD = 256 * 1024 * 1024
MAX_UNPACKED = 1536 * 1024 * 1024
OMIT = {"proc", "sys", "dev", "run", "tmp"}
JOB_PHASES = {
    "queued",
    "check_version",
    "download_base",
    "verify_base",
    "verify_sources",
    "download_warp",
    "download_packages",
    "verify_packages",
    "ready",
    "prepare_install",
    "install_packages",
    "verify_install",
    "commit",
    "installed",
    "complete",
}


def directory(path):
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    s = path.lstat()
    if not stat.S_ISDIR(s.st_mode) or s.st_uid != os.geteuid():
        raise ControlError("维护目录类型或属主异常，未继续操作")
    path.chmod(0o700)


def document(path, default=None):
    if not path.exists() and not path.is_symlink():
        return default
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd) as f:
            s = os.fstat(f.fileno())
            if (
                not stat.S_ISREG(s.st_mode)
                or s.st_uid != os.geteuid()
                or s.st_mode & 0o077
                or s.st_size > 65536
            ):
                raise ValueError()
            value = json.load(f)
            if not isinstance(value, dict):
                raise ValueError()
            return value
    except (OSError, ValueError):
        raise ControlError("维护记录损坏或权限异常，请由管理员检查；未重置记录") from None


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save(path, value):
    directory(path.parent)
    atomic(path, json.dumps(value, ensure_ascii=False) + "\n")
    sync_directory(path.parent)


def prepare():
    directory(BASE)
    directory(PRIVATE)
    directory(RUN)
    prepare_requests(RUN)
    directory(BASE / "runtime-uploads")
    return {"ready": True}


@contextmanager
def job_lock(*, wait=False):
    directory(PRIVATE)
    fd = os.open(PRIVATE / ".job.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ControlError("已有版本检查或维护任务正在执行，请稍后再试") from None
        yield
    finally:
        os.close(fd)


def fields(text):
    return [
        dict(
            line.split(": ", 1)
            for line in p.splitlines()
            if ": " in line and not line.startswith(" ")
        )
        for p in text.split("\n\n")
    ]


def package_info(root, probe=True):
    # Older imOK runtimes unpacked the official .deb directly. Their binaries
    # work, but cloudflare-warp is absent from dpkg's database. Do not call that
    # a missing installation, and never guess a version from a filename.
    try:
        if root.is_symlink() or not all(
            (root / x).is_file()
            for x in ("usr/bin/warp-cli", "usr/bin/warp-svc", "usr/bin/apt-get")
        ):
            return None
        p = root / "var/lib/dpkg/status"
        if p.stat().st_size > 16 * 1024 * 1024:
            return None
        rows = [r for r in fields(p.read_text()) if r.get("Package") == "cloudflare-warp"]
        if rows:
            r = rows[0]
            if (
                len(rows) != 1
                or r.get("Status") != "install ok installed"
                or not VERSION.fullmatch(r.get("Version", ""))
                or r.get("Architecture") != "arm64"
            ):
                return None
            return {"version": r["Version"], "architecture": "arm64", "package_managed": True}
        with (root / "usr/bin/warp-cli").open("rb") as f:
            header = f.read(20)
        if header[:6] != b"\x7fELF\x02\x01" or int.from_bytes(header[18:20], "little") != 183:
            return None
        version = None
        if probe:
            text = run(["chroot", str(root), "/usr/bin/warp-cli", "--version"], 5, isolated=True)
            version = parse_version(text)
            if version is None:
                return None
        return {"version": version, "architecture": "arm64", "package_managed": False}
    except (OSError, ValueError, IndexError, ControlError):
        return None


def version_key(value):
    if not isinstance(value, str) or not VERSION.fullmatch(value):
        raise ControlError("官方版本格式暂不支持，未提供自动安装操作")
    return tuple(int(x) for x in re.split("[.-]", value))


def supported():
    try:
        return (
            os.uname().machine == "aarch64"
            and re.search(r"DISTRIB_RELEASE=['\"]?24\.10", Path("/etc/openwrt_release").read_text())
            is not None
        )
    except OSError:
        return False


def offline_network():
    # Used only by a dedicated maintenance child. Never alter the router or
    # the supervisor namespace. Refuse installation if isolation is unavailable.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.unshare(0x40000000) != 0:  # CLONE_NEWNET
        os._exit(126)


def run(args, timeout=30, isolated=False, *, input_data=None, operation=None, pass_fds=()):
    child = None
    try:
        child = subprocess.Popen(
            args,
            stdin=subprocess.PIPE if input_data is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            preexec_fn=offline_network if isolated else None,
            pass_fds=pass_fds,
            env={
                **os.environ,
                "DEBIAN_FRONTEND": "noninteractive",
                "SYSTEMD_OFFLINE": "1",
                "LC_ALL": "C",
            },
        )
        out, _ = child.communicate(input=input_data, timeout=timeout)
    except subprocess.TimeoutExpired:
        if child is not None:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.communicate()
        raise ControlError(
            (operation or "维护命令") + "超时，已终止本次命令组；未提交现用环境"
        ) from None
    except (OSError, subprocess.SubprocessError):
        raise ControlError(
            (operation or "维护命令") + "无法在隔离环境中启动；未提交现用环境"
        ) from None
    if child.returncode:
        if operation:
            raise ControlError(operation + "失败；未提交现用环境")
        raise ControlError(
            "安装或校验命令失败，现用环境未提交；请检查官方源连通性、依赖、隔离权限与存储空间"
        )
    return out.decode(errors="replace")


def download(relative, destination, limit):
    if not re.fullmatch(r"(pubkey\.gpg|dists/bookworm/main/binary-arm64/Packages)", relative):
        raise ControlError("软件源地址无效")
    retry = (
        ["--connect-timeout", "10", "--retry", "2", "--retry-connrefused", "--retry-max-time", "30"]
        if relative.endswith("/Packages")
        else []
    )
    run(
        [
            "curl",
            "--fail",
            "--silent",
            "--show-error",
            "--proto",
            "=https",
            "--max-time",
            "45",
            "--max-filesize",
            str(limit),
            "--output",
            str(destination),
            *retry,
            SOURCE + relative,
        ],
        50,
    )
    if not destination.is_file() or destination.stat().st_size > limit:
        raise ControlError("官方返回内容大小异常，未使用该结果")
    return destination.read_bytes()


def candidate(text):
    rows = []
    for r in fields(text):
        if r.get("Package") != "cloudflare-warp" or r.get("Architecture") != "arm64":
            continue
        v = r.get("Version", "")
        if not VERSION.fullmatch(v) or not re.fullmatch("[a-f0-9]{64}", r.get("SHA256", "")):
            raise ControlError("官方软件目录字段异常，未标记为可更新")
        expected = "pool/bookworm/main/c/cloudflare-warp/cloudflare-warp_" + v + "_arm64.deb"
        if (
            r.get("Filename") != expected
            or not r.get("Size", "").isdigit()
            or not 1024 <= int(r["Size"]) <= MAX_UPLOAD
        ):
            raise ControlError("官方软件包路径或大小异常")
        rows.append({"version": v, "sha256": r["SHA256"], "size": int(r["Size"])})
    if not rows:
        raise ControlError("官方源没有可识别的 Debian 12 ARM64 WARP 软件包")
    return max(rows, key=lambda r: version_key(r["version"]))


def check(*, scheduled=False):
    with job_lock():
        if scheduled and (
            document(PRIVATE / "job.json", {}).get("state") == "running"
            or not package_info(BASE / "runtime", probe=False)
            or not due()
        ):
            return
        previous = document(PRIVATE / "check.json", {})
        state = {
            **previous,
            "last_attempt_at": time.time(),
            "state": "checking",
            "message": "正在读取 Cloudflare 官方稳定源",
        }
        save(PRIVATE / "check.json", state)
        cache = PRIVATE / "Packages.download"
        try:
            try:
                catalog = download(
                    "dists/bookworm/main/binary-arm64/Packages", cache, 8 * 1024 * 1024
                )
            except ControlError:
                raise ControlError("未能读取 Cloudflare 官方版本目录") from None
            value = candidate(catalog.decode())
            state.update(
                state="checked",
                candidate=value,
                checked_at=time.time(),
                message="官方版本目录已读取；实际升级仍需验证软件源签名及软件包校验值",
            )
        except Exception as e:
            state.update(
                state="failed",
                message=str(e)
                if isinstance(e, ControlError)
                else "未能处理 Cloudflare 官方版本目录",
            )
        finally:
            cache.unlink(missing_ok=True)
            save(PRIVATE / "check.json", state)
    return state


def settings():
    d = document(PRIVATE / "settings.json", {"hours": 24})
    if set(d) != {"hours"} or type(d["hours"]) is not int or d["hours"] not in (0, 24, 72, 168):
        raise ControlError("检查频率记录异常，未恢复为默认设置")
    return d


def due(now=None):
    now = time.time() if now is None else now
    hours = settings()["hours"]
    c = document(PRIVATE / "check.json", {})
    last = c.get("last_attempt_at", 0)
    return bool(hours and (not last or now < last - 300 or now - last >= hours * 3600))


def identity(root):
    p = root / "var/lib/cloudflare-warp"
    h = hashlib.sha256((fingerprint(p, False) if p.exists() else "missing").encode())
    for rel in ("etc/machine-id", "var/lib/dbus/machine-id"):
        f = root / rel
        h.update(rel.encode())
        if f.is_symlink():
            h.update(os.readlink(f).encode())
        elif f.is_file():
            h.update(f.read_bytes())
    return h.hexdigest()


def fingerprint(root, exclude_mounts=True, *, owners=None):
    if root.is_symlink():
        raise ControlError("运行环境或身份根目录为符号链接，未继续操作")
    h = hashlib.sha256()
    if not root.exists():
        return "missing"

    def walk_error(error):
        raise error

    if owners is not None:
        info = root.lstat()
        owners.update(json.dumps([info.st_mode, info.st_uid, info.st_gid]).encode() + b"\0")
    for folder, dirs, files in os.walk(root, followlinks=False, onerror=walk_error):
        rel = Path(folder).relative_to(root)
        if exclude_mounts and rel == Path("."):
            dirs[:] = [d for d in dirs if d not in OMIT]
        dirs.sort()
        for name in sorted(dirs + files):
            p = Path(folder) / name
            s = p.lstat()
            if owners is not None:
                owners.update(
                    json.dumps([str(p.relative_to(root)), s.st_uid, s.st_gid]).encode() + b"\0"
                )
            h.update(
                json.dumps(
                    [
                        str(p.relative_to(root)),
                        stat.S_IFMT(s.st_mode),
                        s.st_mode & 0o7777,
                        s.st_size if stat.S_ISREG(s.st_mode) else 0,
                    ],
                    separators=(",", ":"),
                ).encode()
                + b"\0"
            )
            if stat.S_ISLNK(s.st_mode):
                h.update(b"link:" + os.readlink(p).encode())
            elif stat.S_ISREG(s.st_mode):
                with p.open("rb") as f:
                    for block in iter(lambda: f.read(1024 * 1024), b""):
                        h.update(block)
            elif not stat.S_ISDIR(s.st_mode):
                raise ControlError("运行环境含不支持的特殊文件，未制作恢复副本")
    return h.hexdigest()


def upgrade_source(root):
    if not root.is_dir() or root.is_symlink():
        raise ControlError("现用 WARP 环境缺失或目录类型异常，未开始替换")
    owners = hashlib.sha256()
    content = fingerprint(root, owners=owners)
    return content, owners.hexdigest()


def context(*, upgrading=False):
    p = BASE / "runtime"
    # Full identities/configs are never returned to RPC.
    cfg = read_config()["main"]
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        boot = "unavailable"
    info = package_info(p, probe=False)
    if info and not info["package_managed"]:
        # A timed-out --version probe must not make an unchanged package look different.
        # Bind legacy packages to the installed client bytes, without running it.
        info = {**info, "cli_hash": file_hash(p / "usr/bin/warp-cli")}
    options = {key: value for key, value in cfg.items() if not key.startswith(".")}
    try:
        entry = p.lstat()
    except FileNotFoundError:
        entry = None
    location = None
    if entry is not None:
        if upgrading:
            if not stat.S_ISDIR(entry.st_mode):
                raise ControlError("现用 WARP 路径不是普通目录，未继续升级")
            # Live tree contents are bound by the background transaction. A
            # filesystem inode is not a durable identifier for that content.
            location = [entry.st_mode, entry.st_uid, entry.st_gid]
        else:
            location = [entry.st_dev, entry.st_ino]
    values = {
        "boot": boot,
        "settings": options,
        "identity": identity(p),
        "package": info,
        "directory": location,
    }
    return {
        name: hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
        for name, value in values.items()
    }


def verify_context(expected, actual=None):
    if actual is None:
        actual = context()
    if expected == actual:
        return
    labels = {
        "boot": "路由器启动记录",
        "settings": "imOK 主配置",
        "identity": "WARP 账户文件或机器标识",
        "package": "现用 WARP 软件包",
        "directory": "现用环境目录",
    }
    if not isinstance(expected, dict) or expected.keys() != actual.keys():
        raise ControlError("维护记录版本已变化，请重新确认升级或安装")
    changed = "、".join(label for key, label in labels.items() if expected[key] != actual[key])
    raise ControlError(changed + "已变化，请重新核对并确认；未替换现用环境")


def mount_points():
    return [
        re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), line.split()[4])
        for line in Path("/proc/self/mountinfo").read_text().splitlines()
    ]


def inactive():
    cfg = read_config()["main"]
    if cfg.get("enabled", "0") != "0" or cfg.get("preparing", "0") != "0":
        raise ControlError(
            "请先在总览关闭 imOK，并结束登录准备，再进行安装、升级或回滚；版本检查不受影响"
        )
    owner = RUN / "masque-owner.json"
    if owner.exists() or owner.is_symlink():
        raise ControlError("WARP 运行环境仍被占用，请等待关闭完成后刷新")
    root = str(BASE / "runtime")
    try:
        for p in Path("/proc").glob("[0-9]*/root"):
            try:
                if os.readlink(p).rstrip("/") == root:
                    raise ControlError("WARP 环境还有进程运行，未替换文件")
            except (FileNotFoundError, PermissionError):
                pass
        if any(path == root or path.startswith(root + "/") for path in mount_points()):
            raise ControlError("WARP 环境仍有挂载，请由管理员检查，未自动卸载")
    except FileNotFoundError:
        raise ControlError("无法确认 Linux 进程和挂载状态，未执行维护") from None


def estimate(root):
    total = 0
    for folder, dirs, files in os.walk(root, followlinks=False):
        if Path(folder) == root:
            dirs[:] = [d for d in dirs if d not in OMIT]
        for name in files:
            p = Path(folder) / name
            if not p.is_symlink():
                total += p.stat().st_size
    return total


def backups():
    result = []
    folder = BASE / "runtime-backups"
    if not folder.exists():
        return result
    if folder.is_symlink():
        raise ControlError("恢复目录类型异常")
    for p in folder.iterdir():
        if not re.fullmatch("[a-f0-9]{32}", p.name) or p.is_symlink() or not p.is_dir():
            continue
        d = document(p / "meta.json", {})
        if d.get("id") == p.name and (p / "runtime").is_dir() and not (p / "runtime").is_symlink():
            result.append(
                {"id": p.name, "version": d.get("version"), "created_at": d.get("created_at")}
            )
    return sorted(result, key=lambda r: r["created_at"], reverse=True)


def pinned_backup():
    return document(PRIVATE / "backup-pin.json", {}).get("id", "")


def expiring_backups(rows, keep):
    pinned = pinned_backup()
    return [row for row in rows[keep:] if row["id"] != pinned]


def set_backup_pin(backup_id, expected):
    with job_lock():
        ensure_no_active_job()
        if recovery_required() or pinned_backup() != expected:
            raise ControlError("恢复状态或固定副本已变化，请刷新后重试")
        if backup_id != "" and not any(b["id"] == backup_id for b in backups()):
            raise ControlError("所选恢复副本不可用")
        save(PRIVATE / "backup-pin.json", {"id": backup_id})
        return {"saved": True, "pinned_backup": backup_id}


def registration_files_present(root):
    try:
        profile = root / "var/lib/cloudflare-warp"
        if not stat.S_ISDIR(profile.lstat().st_mode):
            return None
        for name in ("reg.json", "reg_mdm_orgs.json"):
            try:
                file = (profile / name).lstat()
            except FileNotFoundError:
                continue
            return True if stat.S_ISREG(file.st_mode) else None
    except FileNotFoundError:
        return False
    except OSError:
        return None
    return False


def status():
    c = document(PRIVATE / "check.json", {})
    s = settings()
    j = document(PRIVATE / "job.json", {})
    info = package_info(BASE / "runtime", probe=j.get("state") != "running")
    if info and info["version"] is None and j.get("state") == "running":
        info["version"] = j.get("local_version")
    fresh = c.get("state") == "checked" and -300 <= time.time() - c.get("checked_at", 0) < 7 * 86400
    remote = c.get("candidate") if fresh else None
    if j.get("state") == "running" and time.time() - j.get("updated_at", 0) > 1800:
        j = {
            **j,
            "state": "interrupted",
            "message": "维护任务未完成，请核对恢复副本；未自动重试安装",
        }
    download_id = j.pop("download_id", None)
    apt_status_name = j.pop("apt_status_name", None)
    j.pop("bytes_done", None)
    j.pop("bytes_total", None)
    phase = j.get("phase")
    if not isinstance(phase, str) or phase not in JOB_PHASES:
        j.pop("phase", None)
    if j.get("state") == "running" and phase in (
        "download_base",
        "download_warp",
        "download_packages",
    ):
        j.update(bootstrap.download_progress(sys.modules[__name__], download_id, phase))
    if j.get("state") == "running" and phase in ("prepare_install", "install_packages"):
        j["elapsed_seconds"] = max(0, int(time.time() - j.get("updated_at", time.time())))
        if phase == "install_packages":
            j.update(apt_progress(apt_status_name))
    return {
        "schema": 1,
        "supported": supported(),
        "installed": info is not None,
        "runtime_exists": (BASE / "runtime").exists(),
        "registration_files_present": registration_files_present(BASE / "runtime")
        if info
        else None,
        "local_version": info["version"] if info else None,
        "cli_version_verified": info["version"] in VERIFIED_VERSIONS
        if info and info["version"]
        else None,
        "check": c,
        "settings": s,
        "update_available": bool(
            info
            and info["version"]
            and remote
            and version_key(remote["version"]) > version_key(info["version"])
        ),
        "latest_version": remote["version"] if remote else None,
        "backups": backups(),
        "pinned_backup": pinned_backup(),
        "job": j,
        "recovery_required": recovery_required(),
        "next_check_at": c.get("last_attempt_at", 0) + s["hours"] * 3600
        if s["hours"] and c.get("last_attempt_at")
        else 0,
        "automatic_install": False,
        "environment": bootstrap.detect(sys.modules[__name__]),
        "online": bootstrap.summary(sys.modules[__name__]),
    }


def file_hash(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def claim_upload(expected, target):
    p = BASE / "runtime-uploads/runtime.tgz"
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as src, target.open("xb") as dst:
        s = os.fstat(src.fileno())
        if (
            not stat.S_ISREG(s.st_mode)
            or s.st_uid != os.geteuid()
            or not 1 <= s.st_size <= MAX_UPLOAD
        ):
            raise ControlError("上传包类型或大小异常")
        os.fchmod(dst.fileno(), 0o600)
        remaining = MAX_UPLOAD + 1
        while remaining:
            block = src.read(min(1024 * 1024, remaining))
            if not block:
                break
            dst.write(block)
            remaining -= len(block)
        dst.flush()
        os.fsync(dst.fileno())
    if not remaining or file_hash(target) != expected:
        raise ControlError("上传包已变化或校验不符，未安装")


def upload_hash():
    p = BASE / "runtime-uploads/runtime.tgz"
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        s = os.fstat(f.fileno())
        if (
            not stat.S_ISREG(s.st_mode)
            or s.st_uid != os.geteuid()
            or not 1 <= s.st_size <= MAX_UPLOAD
        ):
            raise ControlError("上传包类型、属主或大小不正确")
        os.fchmod(f.fileno(), 0o600)
        h = hashlib.sha256()
        remaining = MAX_UPLOAD + 1
        while remaining:
            block = f.read(min(1024 * 1024, remaining))
            if not block:
                break
            h.update(block)
            remaining -= len(block)
        if not remaining:
            raise ControlError("上传文件超过大小限制")
        return h.hexdigest(), s.st_size


def recovery_required():
    journal = BASE / ".runtime-transaction.json"
    return journal.exists() or journal.is_symlink()


def make_plan(payload, *, expected_context=None):
    if not supported():
        raise ControlError("目前只支持 ARM64 OpenWrt 24.10，其他环境不执行安装")
    inactive()
    action = payload.get("operation")
    if action not in ("install", "online-install", "upgrade", "rollback", "recover"):
        raise ControlError("维护操作无效")
    info = package_info(BASE / "runtime")
    if recovery_required() and action not in ("rollback", "recover"):
        raise ControlError("上次替换未完成，请先回滚恢复")
    p = {
        "id": uuid.uuid4().hex,
        "operation": action,
        "created_at": time.time(),
        "context": context(upgrading=action == "upgrade"),
        "old_version": info["version"] if info else None,
    }
    if expected_context is not None:
        verify_context(expected_context, p["context"])
    need = 512 * 1024 * 1024
    if action == "online-install":
        if (BASE / "runtime").exists() or (BASE / "runtime").is_symlink():
            raise ControlError("已检测到运行环境，不会覆盖安装；请使用更新")
        p.update(bootstrap.plan(sys.modules[__name__]))
        need = p["required_bytes"]
    elif action == "install":
        if (BASE / "runtime").exists() or (BASE / "runtime").is_symlink():
            raise ControlError("已有运行环境，首次安装不能覆盖；请使用升级或人工修复")
        expected = payload.get("sha256", "")
        if not re.fullmatch("[a-f0-9]{64}", expected):
            raise ControlError("请填写可信发布者提供的 SHA-256，不能只凭文件名安装")
        actual, size = upload_hash()
        if actual != expected:
            raise ControlError("运行环境包校验不符，未安装")
        p.update(sha256=actual, upload_size=size)
        need = MAX_UNPACKED + 64 * 1024 * 1024
    elif action == "upgrade":
        s = status()
        if not info or not s["update_available"]:
            raise ControlError("没有有效的新版本信息，请先检查更新；不会降级或重复安装")
        try:
            base_release = (BASE / "runtime/usr/lib/os-release").read_text()
        except OSError:
            base_release = ""
        if "VERSION_CODENAME=bookworm" not in base_release:
            raise ControlError("已有运行环境不是受支持的 Debian 12 bookworm，未提供自动升级")
        p["candidate"] = s["check"]["candidate"]
        p["version"] = s["latest_version"]
        need = estimate(BASE / "runtime") * 2 + 256 * 1024 * 1024
    elif action == "recover":
        journal = document(BASE / ".runtime-transaction.json")
        if not journal or not (
            journal.get("phase") in ("prepared", "verified")
            or journal.get("phase") == "old_moved"
            and journal.get("had_runtime") is False
        ):
            raise ControlError("环境已进入替换阶段，请选择恢复副本回滚；不能直接解除阻断")
        p["transaction_id"] = journal.get("id")
        need = 0
    else:
        found = next((b for b in backups() if b["id"] == payload.get("backup_id")), None)
        if not found:
            raise ControlError("所选恢复副本不可用")
        p.update(backup_id=found["id"], version=found["version"])
        need = estimate(BASE / "runtime-backups" / found["id"] / "runtime") + 256 * 1024 * 1024
    free = shutil.disk_usage(BASE).free
    if free < need:
        raise ControlError(
            "可用存储不足，需要至少 %.0f MB；请先释放空间，未删除任何恢复副本" % (need / 1048576)
        )
    p["free_bytes"] = free
    p["required_bytes"] = need
    if action in ("upgrade", "rollback"):
        # A successful swap adds the current runtime to the front of this list.
        rows = backups()
        p["expiring_backups"] = expiring_backups(rows, 1 if (BASE / "runtime").exists() else 2)
        p["retained_backups"] = [b for b in rows if b not in p["expiring_backups"]]
        p["pinned_backup"] = pinned_backup()
    save(PRIVATE / "plan.json", p)
    return {k: v for k, v in p.items() if k not in ("context", "candidate", "sha256")}


def unpack(source, target):
    """Never follow archive links while writing. No devices, escapes or credentials."""
    with tarfile.open(source, "r:gz") as tf:
        members, total = [], 0
        for m in tf:
            members.append(m)
            total += m.size
            if len(members) > 100000 or total > MAX_UNPACKED or m.size < 0:
                raise ControlError("运行环境包解压大小或文件数量超限")
        seen, links = set(), []
        for m in members:
            q = PurePosixPath(m.name)
            if q.is_absolute() or ".." in q.parts:
                raise ControlError("运行环境包含越界路径")
            name = str(q)
            if name == ".":
                continue
            if (
                name
                in OMIT
                | {
                    "etc",
                    "usr",
                    "usr/bin",
                    "usr/sbin",
                    "usr/lib",
                    "usr/share",
                    "var",
                    "var/lib",
                    "var/lib/cloudflare-warp",
                }
                and not m.isdir()
            ):
                raise ControlError("运行环境的关键目录不能是文件或链接")
            if name in seen:
                raise ControlError("运行环境包含重复文件名")
            seen.add(name)
            if (
                (name.startswith("var/lib/cloudflare-warp/") and not m.isdir())
                or name in ("etc/machine-id", "var/lib/dbus/machine-id")
                and m.size
            ):
                raise ControlError("运行环境包包含已注册身份或设备标识，首次安装只接受未注册包")
            if (
                ".ssh" in q.parts
                or "reg.json" in q.parts
                or any(x in q.parts for x in ("id_rsa", "id_ed25519"))
            ):
                raise ControlError("运行环境包包含私人凭据目录")
            if not (m.isdir() or m.isfile() or m.issym() or m.islnk()):
                raise ControlError("运行环境包包含特殊设备或高权限文件")
            if m.issym() or m.islnk():
                links.append(m)
        for m in members:
            q = PurePosixPath(m.name)
            if str(q) == "." or m.issym() or m.islnk():
                continue
            p = target.joinpath(*q.parts)
            p.parent.mkdir(parents=True, exist_ok=True)
            if m.isdir():
                p.mkdir(exist_ok=True)
            else:
                with tf.extractfile(m) as src, p.open("xb") as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
            p.chmod(m.mode & 0o1777)
        for m in links:
            p = target.joinpath(*PurePosixPath(m.name).parts)
            # Links cannot be a parent of another archive member.
            rel = str(PurePosixPath(m.name))
            if any(n.startswith(rel + "/") for n in seen):
                raise ControlError("运行环境包的链接与目录冲突")
            p.parent.mkdir(parents=True, exist_ok=True)
            if m.issym():
                if not m.linkname or "\x00" in m.linkname:
                    raise ControlError("运行环境包链接无效")
                p.symlink_to(m.linkname)
            else:
                q = PurePosixPath(m.linkname)
                t = target.joinpath(*q.parts)
                if (
                    q.is_absolute()
                    or ".." in q.parts
                    or not t.is_file()
                    or t.is_symlink()
                    or not str(t.resolve()).startswith(str(target.resolve()) + os.sep)
                ):
                    raise ControlError("运行环境包硬链接无效")
                os.link(t, p)


def copy_runtime(source, target):
    def ignore(folder, names):
        return OMIT & set(names) if Path(folder) == source else set()

    shutil.copytree(source, target, symlinks=True, ignore=ignore)
    for name in OMIT:
        (target / name).mkdir(exist_ok=True)


def internal(root, rel, content, mode=0o644):
    p = root / rel
    # Never let a chroot-absolute symlink write into the host from Python.
    current = p.parent
    while current != root:
        if current.is_symlink():
            raise ControlError("运行环境的维护写入目录包含链接，未继续")
        current = current.parent
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.is_symlink():
        p.unlink()
    atomic(p, content, mode)


def test_runtime(root, version=None):
    for rel in OMIT | {"etc", "usr", "usr/bin", "usr/lib", "var", "var/lib"}:
        p = root / rel
        if p.is_symlink() or not p.is_dir():
            raise ControlError("运行环境关键目录结构异常，未执行程序")
    info = package_info(root)
    try:
        os_release = (root / "usr/lib/os-release").read_text()
    except OSError:
        raise ControlError("运行环境缺少 Debian 版本信息") from None
    if (
        not info
        or "VERSION_CODENAME=bookworm" not in os_release
        or version
        and info["version"] != version
    ):
        raise ControlError("运行环境不是受支持的 Debian 12 ARM64 WARP，未替换现用环境")
    daemon = root / "usr/bin/warp-svc"
    if (
        daemon.is_symlink()
        or not stat.S_ISREG(daemon.stat().st_mode)
        or not os.access(daemon, os.X_OK)
    ):
        raise ControlError("WARP 服务程序文件异常；未提交现用环境")
    with daemon.open("rb") as stream:
        header = stream.read(20)
    if header[:6] != b"\x7fELF\x02\x01" or int.from_bytes(header[18:20], "little") != 183:
        raise ControlError("WARP 服务程序不是 ARM64 ELF；未提交现用环境")
    text = run(
        ["chroot", str(root), "/usr/bin/warp-cli", "--version"],
        30,
        isolated=True,
        operation="读取 WARP 客户端版本",
    )
    if parse_version(text) != info["version"]:
        raise ControlError("WARP 程序自检版本不一致，未提交")
    # warp-svc can enter daemon initialization even with --help. The Debian
    # loader checks that the binary and its dependencies load without running it.
    loader = ["chroot", str(root), "/lib/ld-linux-aarch64.so.1"]
    run(
        loader + ["--verify", "/usr/bin/warp-svc"],
        30,
        isolated=True,
        operation="验证 WARP 服务程序格式",
    )
    output = run(
        loader + ["--list", "/usr/bin/warp-svc"],
        30,
        isolated=True,
        operation="检查 WARP 服务程序的依赖",
    )
    if "not found" in output:
        raise ControlError("WARP 服务程序缺少运行依赖；未提交现用环境")
    return info


def prefetch_upgrade():
    with job_lock():
        state = status()
        if not supported() or not state["update_available"] or recovery_required():
            raise ControlError("请先检查可升级版本并核对维护状态")
        source = BASE / "runtime"
        if "VERSION_CODENAME=bookworm" not in (source / "usr/lib/os-release").read_text():
            raise ControlError("此环境不支持 Debian 12 ARM64 更新包")
        ident = uuid.uuid4().hex
        stage = BASE / (".runtime-stage-" + ident)
        if shutil.disk_usage(BASE).free < estimate(source / "usr") + MAX_UPLOAD:
            raise ControlError("可用空间不足，未开始预下载")
        directory(stage)
        try:
            # Only distro tools, library links and the installed package database are
            # needed to resolve dependencies. Never copy the live WARP profile.
            for name in ("usr", "bin", "sbin", "lib", "lib64", "etc/alternatives"):
                path = source / name
                target = stage / name
                target.parent.mkdir(parents=True, exist_ok=True)
                if path.is_symlink():
                    target.symlink_to(os.readlink(path))
                elif path.is_dir():
                    shutil.copytree(path, target, symlinks=True)
            for name in ("var/lib/dpkg/status", "etc/passwd", "etc/group", "etc/nsswitch.conf"):
                path = source / name
                if path.is_file() and not path.is_symlink():
                    internal(stage, name, path.read_text())
            for name in ("dev", "tmp", "var/log/apt", "var/cache/apt/archives/partial"):
                (stage / name).mkdir(parents=True, exist_ok=True)
            (stage / "tmp").chmod(0o1777)
            upgrade_copy(
                stage,
                {"version": state["latest_version"], "candidate": state["check"]["candidate"]},
                download_only=True,
            )
            progress(
                "更新包、依赖及已核验的软件源目录已就绪，点击「备份并升级」后安装",
                "success",
                phase="complete",
            )
        finally:
            shutil.rmtree(stage)


UPGRADE_INDEX_TTL = 24 * 3600
UPGRADE_ORIGINS = (
    "https://deb.debian.org",
    bootstrap.DEBIAN_APT_MIRROR,
    bootstrap.DEBIAN_APT_BACKUP,
)


def index_expiry(lists, checked_at):
    expires = checked_at + UPGRADE_INDEX_TTL
    releases = [p for p in lists.iterdir() if p.name.endswith(("_InRelease", "_Release"))]
    # The sources list has three suites: Cloudflare, Debian and Debian security.
    if len(releases) != 3:
        return 0
    for release in releases:
        with release.open("rb") as stream:
            for line in stream:
                if line.lower().startswith(b"valid-until:"):
                    try:
                        value = line.split(b":", 1)[1].decode("ascii").strip()
                        # Avoid locale tables and optional email/_strptime modules on OpenWrt.
                        fields = re.fullmatch(
                            r"(?:[A-Za-z]{3}, +)?(\d{1,2}) ([A-Za-z]{3}) (\d{4}) "
                            r"(\d{2}:\d{2}:\d{2}) (UTC|GMT|[+-]\d{4})",
                            value,
                        )
                        if not fields:
                            return 0
                        day, month, year, clock, zone = fields.groups()
                        months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
                        offset = "+00:00" if zone in ("UTC", "GMT") else zone[:3] + ":" + zone[3:]
                        date = datetime.fromisoformat(
                            f"{year}-{months.index(month) + 1:02}-{int(day):02}T{clock}{offset}"
                        )
                        expires = min(expires, date.timestamp())
                    except (TypeError, ValueError, OverflowError, UnicodeError):
                        return 0
    return expires


def save_upgrade_index(root, plan, origin, checked_at):
    saved = BASE / "runtime-upgrade-downloads"
    lists = root / "var/lib/apt/lists-imok"
    ready = PRIVATE / "verified-upgrade-index.json"
    # Write the private receipt last. A crash or replacement with different
    # bytes can only cause a cache miss, never a partly trusted index.
    ready.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(dir=saved) as temp:
        incoming = Path(temp) / "lists"
        incoming.mkdir()
        for item in lists.iterdir():
            if item.name == "lock" or item.name in ("partial", "auxfiles"):
                continue
            if not stat.S_ISREG(item.lstat().st_mode):
                return False
            # The prefetch tree is disposable; moving avoids a second index copy.
            item.rename(incoming / item.name)
        expires = index_expiry(incoming, checked_at)
        if expires <= time.time():
            return False
        receipt = {
            "schema": 1,
            "candidate": plan["candidate"],
            "origin": origin,
            "checked_at": checked_at,
            "expires": expires,
            "lists_hash": fingerprint(incoming, exclude_mounts=False),
            "dpkg_hash": file_hash(root / "var/lib/dpkg/status"),
            "debian_key_hash": file_hash(root / "usr/share/keyrings/debian-archive-keyring.gpg"),
        }
        target = saved / "verified-lists"
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        else:
            target.unlink(missing_ok=True)
        incoming.rename(target)
        internal(
            saved,
            "verified-cloudflare.asc",
            (root / "usr/share/keyrings/imok-cloudflare.asc").read_text(),
            0o600,
        )
        save(ready, receipt)
    return True


def restore_upgrade_index(root, plan):
    saved = BASE / "runtime-upgrade-downloads"
    try:
        record = document(PRIVATE / "verified-upgrade-index.json", {})
        if (
            record.get("schema") != 1
            or record.get("candidate") != plan.get("candidate")
            or record["candidate"]["version"] != plan["version"]
            or record["origin"] not in UPGRADE_ORIGINS
            or not record["checked_at"]
            <= time.time()
            < record["expires"]
            <= record["checked_at"] + UPGRADE_INDEX_TTL
            or not bootstrap.private_dir(saved)
            or record["dpkg_hash"] != file_hash(root / "var/lib/dpkg/status")
            or record["debian_key_hash"]
            != file_hash(root / "usr/share/keyrings/debian-archive-keyring.gpg")
        ):
            return None
        keyfile = saved / "verified-cloudflare.asc"
        if not 0 < bootstrap.file_size(keyfile) <= 65536:
            return None
        key = keyfile.read_bytes()
        if hashlib.sha256(key).hexdigest() != KEY_SHA256:
            return None
        source = saved / "verified-lists"
        if source.is_symlink() or not source.is_dir():
            return None
        lists = root / "var/lib/apt/lists-imok"
        lists.parent.mkdir(parents=True, exist_ok=True)
        # Authenticate the bytes in the installation copy before APT sees them.
        with tempfile.TemporaryDirectory(dir=lists.parent) as tmp:
            copied = Path(tmp) / "lists"
            shutil.copytree(source, copied, symlinks=True)
            if fingerprint(copied, exclude_mounts=False) != record["lists_hash"]:
                return None
            if lists.is_symlink():
                raise ControlError("副本的软件源目录为链接，未安装")
            if lists.exists():
                shutil.rmtree(lists)
            copied.rename(lists)
        internal(root, "usr/share/keyrings/imok-cloudflare.asc", key.decode())
        return record
    except (OSError, KeyError, TypeError, ValueError, ControlError):
        return None


def upgrade_copy(root, plan, *, download_only=False):
    progress("正在检查本地预下载记录", phase="verify_packages")
    snapshot = restore_upgrade_index(root, plan)
    if snapshot is None:
        progress("没有匹配且有效的预下载记录，正在联网验证软件源签名", phase="verify_sources")
        keyfile = PRIVATE / "key.download"
        try:
            key = download("pubkey.gpg", keyfile, 65536)
            if hashlib.sha256(key).hexdigest() != KEY_SHA256:
                raise ControlError("官方签名公钥发生变化，需先审核公钥；未自动信任新密钥")
            internal(root, "usr/share/keyrings/imok-cloudflare.asc", key.decode())
        finally:
            keyfile.unlink(missing_ok=True)
    try:
        host_ca = Path("/etc/ssl/certs/ca-certificates.crt")
        if not (root / "etc/ssl/certs/ca-certificates.crt").is_file() and host_ca.is_file():
            ca_text = host_ca.read_text()
            if "-----BEGIN CERTIFICATE-----" in ca_text:
                internal(root, "etc/ssl/certs/ca-certificates.crt", ca_text)
    except OSError:
        pass
    internal(root, "usr/sbin/policy-rc.d", "#!/bin/sh\nexit 101\n", 0o755)
    internal(root, "etc/resolv.conf", Path("/etc/resolv.conf").read_text())
    for name, minor in [("null", 3), ("zero", 5), ("random", 8), ("urandom", 9)]:
        if not (root / "dev" / name).exists():
            os.mknod(root / "dev" / name, stat.S_IFCHR | 0o666, os.makedev(1, minor))
    args = [
        "chroot",
        str(root),
        "/usr/bin/apt-get",
        "-o",
        "Dir::Etc::sourcelist=sources.list.d/imok-warp.list",
        "-o",
        "Dir::Etc::sourceparts=-",
        "-o",
        "Dir::State::lists=lists-imok",
        "-o",
        "Acquire::Retries=1",
        "-o",
        "Acquire::http::Timeout=30",
        "-o",
        "Acquire::https::Timeout=30",
    ]
    if (root / "etc/ssl/certs/ca-certificates.crt").is_file():
        args += ["-o", "Acquire::https::CaInfo=/etc/ssl/certs/ca-certificates.crt"]
    cache = root / "var/cache/apt/archives"
    install = [
        "--yes",
        "--no-remove",
        "--no-install-recommends",
        "install",
        "cloudflare-warp=" + plan["version"],
    ]
    ident = root.name.removeprefix(".runtime-stage-")
    if not re.fullmatch("[a-f0-9]{32}", ident):
        ident = uuid.uuid4().hex
    work = BASE / (".runtime-prepare-" + ident)
    directory(work)
    saved = BASE / "runtime-upgrade-downloads"
    directory(saved)
    cache.mkdir(parents=True, exist_ok=True)
    module = sys.modules[__name__]
    last_error = None
    try:
        attempts = [(snapshot["origin"], True)] if snapshot else []
        attempts.extend((origin, False) for origin in UPGRADE_ORIGINS)
        for origin, reused in attempts:
            lists = root / "var/lib/apt/lists-imok"
            if not reused and lists.exists():
                if lists.is_symlink():
                    raise ControlError("副本的软件源目录为链接，未安装")
                shutil.rmtree(lists)
            (lists / "partial").mkdir(parents=True, exist_ok=True)
            bootstrap.write_apt_sources(module, root, origin)
            try:
                if reused:
                    progress(
                        "使用预下载时已验证的目录，正在本地核对安装包", phase="verify_packages"
                    )
                else:
                    progress("正在联网核验 Cloudflare 和 Debian 软件源签名", phase="verify_sources")
                    checked_at = time.time()
                    run(args + ["--error-on=any", "update"], 180, operation="读取并验证软件源索引")
                warp, deps = bootstrap.signed_plan(
                    module,
                    root,
                    {**plan["candidate"], "version": plan["version"]},
                    origin,
                    install=install,
                )
                rows = [warp, *deps]
                names = {row["name"] for row in rows}
                for folder in (saved, cache):
                    for item in folder.glob("*.deb"):
                        if item.name not in names:
                            item.unlink()
                missing = []
                restored = set()
                for row in rows:
                    target = cache / row["name"]
                    if bootstrap.matches(module, target, row, apt_owned=True):
                        continue
                    target.unlink(missing_ok=True)
                    source = saved / row["name"]
                    if bootstrap.file_size(source) == row["size"]:
                        shutil.copyfile(source, target)
                        target.chmod(0o644)
                        if bootstrap.matches(module, target, row):
                            restored.add(row["name"])
                            continue
                        target.unlink()
                    missing.append(row)
                if missing:
                    required = sum(row["size"] for row in missing)
                    if shutil.disk_usage(BASE).free < 2 * required:
                        raise ControlError("可用空间不足以下载并缓存更新包")
                    save(
                        work / "progress.json",
                        {
                            "upgrade": True,
                            "dependencies": {row["name"]: row["size"] for row in rows},
                        },
                    )
                    progress(
                        "正在下载缺少的更新包和依赖，已校验的文件可复用",
                        phase="download_packages",
                        download_id=ident,
                    )
                    try:
                        run(args + ["--download-only"] + install, 600, operation="下载更新包或依赖")
                    except ControlError:
                        # Keep every completed signed package even if another transfer failed.
                        for row in missing:
                            bootstrap.save_package(module, cache / row["name"], saved, row)
                        raise
            except ControlError as error:
                last_error = error
                continue
            progress("正在核对软件包大小和 SHA-256", phase="verify_packages")
            for row in rows:
                if row["name"] in restored:
                    # Already hashed the installation copy. Recheck only if APT ran afterwards.
                    if not missing or bootstrap.matches(
                        module, cache / row["name"], row, apt_owned=True
                    ):
                        continue
                    raise ControlError("本地缓存复制后发生变化，未安装")
                if not bootstrap.save_package(module, cache / row["name"], saved, row):
                    raise ControlError("下载的软件包与签名目录不符，未安装")
            if reused and not snapshot["checked_at"] <= time.time() < snapshot["expires"]:
                last_error = ControlError("预下载的软件源目录已过期，请重新联网核验")
                continue
            if download_only and not reused:
                if not save_upgrade_index(root, plan, origin, checked_at):
                    raise ControlError("更新包已缓存，目录缺少有效的发布信息，升级时需再次联网核验")
            last_error = None
            break
        if last_error is not None:
            raise last_error
        if not download_only:
            install_apt(
                args + ["--no-download"] + install, 600, "正在独立副本中安装已校验组件；未启动隧道"
            )
    finally:
        shutil.rmtree(work)


def apt_progress(name):
    if not isinstance(name, str) or not re.fullmatch(r"warp-apt-[a-z0-9_]{6,40}", name):
        return {}
    try:
        fd = os.open(RUN / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(f.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
            ):
                return {}
            offset = max(0, info.st_size - 8192)
            f.seek(offset)
            events = f.read(info.st_size - offset).split(b"\n")
    except OSError:
        return {}
    result = {}
    for event in events[bool(offset) : -1]:
        row = re.fullmatch(rb"pmstatus:[a-z0-9+.-]+:(\d{1,3})(?:\.\d+)?:([\x20-\x7e]+)", event)
        if not row or int(row[1]) > 100:
            continue
        result["install_percent"] = max(result.get("install_percent", 0), int(row[1]))
        if row[2].startswith(
            (
                b"Preparing to configure ",
                b"Configuring ",
                b"Installed ",
                b"Running post-installation ",
            )
        ):
            result["install_step"] = "configure"
        elif row[2].startswith((b"Preparing ", b"Unpacking ", b"Installing ")):
            result["install_step"] = "unpack"
    return result


def install_apt(args, timeout, message):
    directory(RUN)
    # APT marks its status descriptor close-on-exec. Keep stdout/stderr separate
    # so dpkg and its scripts can still write to their normal outputs.
    with tempfile.NamedTemporaryFile(prefix="warp-apt-", dir=RUN) as status_file:
        progress(message, phase="install_packages", apt_status_name=Path(status_file.name).name)
        fd = status_file.fileno()
        run(
            args + ["-o", f"APT::Status-Fd={fd}", "-o", "Dpkg::Use-Pty=0"],
            timeout,
            isolated=True,
            operation="安装 WARP 和依赖",
            pass_fds=(fd,),
        )


def progress(message, state="running", *, phase=None, download_id=None, apt_status_name=None):
    previous = document(PRIVATE / "job.json", {})
    previous.pop("download_id", None)
    previous.pop("apt_status_name", None)
    if phase is not None:
        previous["phase"] = phase
    if download_id is not None:
        previous["download_id"] = download_id
    if apt_status_name is not None:
        previous["apt_status_name"] = apt_status_name
    save(
        PRIVATE / "job.json",
        {**previous, "state": state, "message": message, "updated_at": time.time()},
    )


def prune_backups(keep=2):
    if recovery_required():
        return
    folder = BASE / "runtime-backups"
    if not folder.is_dir() or folder.is_symlink():
        return
    for row in expiring_backups(backups(), keep):
        shutil.rmtree(folder / row["id"], ignore_errors=True)
    for failed in BASE.glob(".runtime-failed-*"):
        if not failed.is_symlink() and failed.is_dir():
            shutil.rmtree(failed, ignore_errors=True)


def swap(stage, version, *, expected_source=None):
    root = BASE / "runtime"
    ident = uuid.uuid4().hex
    backup = BASE / "runtime-backups" / ident
    journal = BASE / ".runtime-transaction.json"
    old = package_info(root)
    if expected_source is None:
        before = fingerprint(root) if root.exists() else None
    else:
        observed = upgrade_source(root)
        if observed != expected_source:
            raise ControlError("现用 WARP 文件内容、权限或属主在升级期间发生变化；未替换现用环境")
        before = observed[0]
    directory(backup)
    save(
        backup / "meta.json",
        {
            "id": ident,
            "version": old["version"] if old else None,
            "created_at": time.time(),
            "fingerprint": before,
        },
    )
    save(
        journal,
        {
            "id": ident,
            "phase": "prepared",
            "had_runtime": root.exists(),
            "new_version": version,
            "new_fingerprint": fingerprint(stage),
        },
    )
    try:
        if root.exists():
            os.rename(root, backup / "runtime")
            sync_directory(backup)
            sync_directory(BASE)
            save(journal, {"id": ident, "phase": "old_moved", "had_runtime": True})
        # First install has no backup to restore. Keep the prepared fingerprint
        # until verification so recovery can identify a promoted copy.
        os.rename(stage, root)
        sync_directory(BASE)
        # No daemon or network service is started by a successful transaction.
        test_runtime(root, version)
        save(
            journal,
            {
                "id": ident,
                "phase": "verified",
                "had_runtime": before is not None,
                "new_version": version,
                "new_fingerprint": fingerprint(root),
            },
        )
        journal.unlink()
        sync_directory(BASE)
    except Exception:
        if (backup / "runtime").exists():
            if root.exists():
                os.rename(root, BASE / (".runtime-failed-" + ident))
            os.rename(backup / "runtime", root)
            sync_directory(BASE)
            sync_directory(backup)
            journal.unlink(missing_ok=True)
            sync_directory(BASE)
        elif before is None:
            if root.exists():
                os.rename(root, BASE / (".runtime-failed-" + ident))
            journal.unlink(missing_ok=True)
            sync_directory(BASE)
        elif before is not None and root.exists() and fingerprint(root) == before:
            journal.unlink(missing_ok=True)
            sync_directory(BASE)
        raise
    prune_backups()


def recover(plan):
    path = BASE / ".runtime-transaction.json"
    d = document(path)
    if (
        not d
        or d.get("id") != plan.get("transaction_id")
        or not re.fullmatch("[a-f0-9]{32}", d.get("id", ""))
    ):
        raise ControlError("维护记录已变化，请重新核对")
    source = BASE / "runtime-backups" / d["id"]
    meta = document(source / "meta.json")
    if not meta or meta.get("id") != d["id"] or "fingerprint" not in meta:
        raise ControlError("维护证据缺失，未解除阻断")
    root = BASE / "runtime"
    old = source / "runtime"
    phase = d.get("phase")
    first_install = d.get("had_runtime") is False
    if (
        (phase == "prepared" or phase == "old_moved" and first_install)
        and not old.exists()
        and not old.is_symlink()
    ):
        if meta.get("fingerprint") is None:
            if root.exists() or root.is_symlink():
                if not first_install or fingerprint(root) != d.get("new_fingerprint"):
                    raise ControlError("无法核对首次安装文件，请由管理员检查，未解除阻断")
                test_runtime(root, d.get("new_version"))
        elif phase != "prepared" or fingerprint(root) != meta.get("fingerprint"):
            raise ControlError("现用环境与维护前不一致，请使用恢复副本")
    elif phase == "verified" and fingerprint(root) == d.get("new_fingerprint"):
        test_runtime(root, d.get("new_version"))
    else:
        raise ControlError("不能证明文件替换已安全结束，请选择恢复副本回滚")
    path.unlink()
    sync_directory(BASE)
    progress("未完成维护已核对，现用文件保持；仍需手动开启并检查联网", "success", phase="complete")


def execute(plan_id, confirmation):
    if confirmation != "CONFIRM" or not re.fullmatch("[a-f0-9]{32}", plan_id or ""):
        raise ControlError("缺少明确的维护确认，未执行")
    with job_lock():
        p = document(PRIVATE / "plan.json", {})
        if p.get("id") != plan_id or not -5 <= time.time() - p.get("created_at", 0) <= 300:
            raise ControlError("维护确认已过期或已使用，请重新检查")
        if not supported():
            raise ControlError("当前平台不支持维护，请重新检查")
        upgrading = p["operation"] == "upgrade"
        verify_context(p.get("context"), context(upgrading=upgrading))
        directory(RUN)
        from runtime_guard import maintenance

        with maintenance(RUN, BASE):
            inactive()
            if recovery_required() and p["operation"] not in ("rollback", "recover"):
                raise ControlError("检测到未完成的环境替换，请先核对恢复状态")
            if "expiring_backups" in p and (
                p.get("pinned_backup") != pinned_backup()
                or p["expiring_backups"]
                != expiring_backups(backups(), 1 if (BASE / "runtime").exists() else 2)
            ):
                raise ControlError("将保留或淘汰的副本发生变化，请重新预览")
            (PRIVATE / "plan.json").unlink()
            if shutil.disk_usage(BASE).free < p["required_bytes"]:
                raise ControlError("可用存储已变化，未开始维护")
            if p["operation"] == "recover":
                recover(p)
                return
            stage = BASE / (".runtime-stage-" + uuid.uuid4().hex)
            upload_copy = BASE / (".claimed-" + uuid.uuid4().hex + ".tgz")
            expected_source = None
            try:
                progress("正在准备独立副本；原环境尚未替换", phase="prepare_install")
                if p["operation"] == "install":
                    stage.mkdir(mode=0o700)
                    claim_upload(p["sha256"], upload_copy)
                    progress("正在解包运行环境；尚未提交安装", phase="install_packages")
                    unpack(upload_copy, stage)
                    progress("运行环境已解包，正在自检；尚未提交安装", phase="verify_install")
                    test_runtime(stage)
                    registration = stage / "var/lib/cloudflare-warp"
                    if (
                        registration.is_symlink()
                        or registration.exists()
                        and any(registration.iterdir())
                    ):
                        raise ControlError("首次安装包含身份数据，未安装")
                elif p["operation"] == "online-install":
                    bootstrap.install(sys.modules[__name__], p, stage)
                elif upgrading:
                    progress("正在记录现用 WARP 文件以便在替换前比对", phase="prepare_install")
                    expected_source = upgrade_source(BASE / "runtime")
                    copy_runtime(BASE / "runtime", stage)
                    original_identity = identity(BASE / "runtime")
                    upgrade_copy(stage, p)
                    progress("正在自检升级副本；现用环境尚未替换", phase="verify_install")
                    test_runtime(stage, p["version"])
                    if identity(stage) != original_identity:
                        raise ControlError("升级程序改动了账户或配置，未提交该副本")
                else:
                    source = BASE / "runtime-backups" / p["backup_id"]
                    meta = document(source / "meta.json")
                    if not meta or fingerprint(source / "runtime") != meta.get("fingerprint"):
                        raise ControlError("恢复副本校验失败，未回滚")
                    copy_runtime(source / "runtime", stage)
                    current = BASE / "runtime/var/lib/cloudflare-warp"
                    if current.exists():
                        target = stage / "var/lib/cloudflare-warp"
                        if target.is_symlink():
                            raise ControlError("恢复副本身份目录异常")
                        if target.exists():
                            shutil.rmtree(target)
                        shutil.copytree(current, target, symlinks=True)
                    for rel in ("etc/machine-id", "var/lib/dbus/machine-id"):
                        f = BASE / "runtime" / rel
                        if f.is_file() and not f.is_symlink():
                            internal(stage, rel, f.read_text())
                        elif f.is_symlink():
                            dest = stage / rel
                            internal(stage, rel, "")
                            dest.unlink()
                            dest.symlink_to(os.readlink(f))
                    if (BASE / "runtime").exists() and identity(stage) != identity(
                        BASE / "runtime"
                    ):
                        raise ControlError("恢复副本未能保留当前身份，未回滚")
                    progress("正在自检恢复副本；现用环境尚未替换", phase="verify_install")
                    test_runtime(stage, p["version"])
                inactive()
                verify_context(p["context"], context(upgrading=upgrading))
                progress("副本自检通过，正在核对并替换现用环境", phase="commit")
                swap(stage, package_info(stage)["version"], expected_source=expected_source)
                if p["operation"] == "install":
                    (BASE / "runtime-uploads/runtime.tgz").unlink(missing_ok=True)
                if p["operation"] == "online-install":
                    save(
                        PRIVATE / "online.json",
                        {
                            "state": "installed",
                            "version": p["version"],
                            "message": "WARP 已安装，请登录自己的账户并手动开启",
                        },
                    )
                    try:
                        bootstrap.cleanup_ready(sys.modules[__name__])
                    except (OSError, ControlError):
                        pass  # A committed runtime is independent of its old preparation cache.
                progress(
                    "WARP 环境已安装"
                    if p["operation"] in ("install", "online-install")
                    else "WARP 已升级，原环境已保留用于回滚"
                    if p["operation"] == "upgrade"
                    else "WARP 已回滚，当前账户配置已保留",
                    "success",
                    phase="installed"
                    if p["operation"] in ("install", "online-install")
                    else "complete",
                )
            except Exception as e:
                if p["operation"] == "online-install" and isinstance(e, bootstrap.StalePreparation):
                    bootstrap.invalidate_ready(sys.modules[__name__], e)
                elif p["operation"] == "online-install":
                    retry = (
                        bootstrap.retry_state(sys.modules[__name__], p, e)
                        if isinstance(e, bootstrap.OnlineSelfTestError)
                        else None
                    )
                    save(
                        PRIVATE / "online.json",
                        retry
                        or {
                            "state": "failed",
                            "message": str(e)
                            if isinstance(e, ControlError)
                            else "安装未完成，请重新准备；未自动启用",
                        },
                    )
                progress(
                    str(e)
                    if isinstance(e, ControlError)
                    else "维护未完成，请检查恢复状态；未自动启动或重试",
                    "failed",
                )
                raise
            finally:
                upload_copy.unlink(missing_ok=True)
                if stage.exists() and not stage.is_symlink():
                    shutil.rmtree(stage)


def launch(action, token):
    subprocess.Popen(
        ["/usr/bin/python3", "/usr/libexec/routepilot-runtime", "_job", action, token],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


def ensure_no_active_job():
    j = document(PRIVATE / "job.json", {})
    pending = document(PRIVATE / "pending.json", {})
    now = time.time()
    if (
        j.get("state") == "running"
        and -5 <= now - j.get("updated_at", 0) < 1800
        or pending.get("token")
        and -5 <= now - pending.get("created_at", 0) < 60
    ):
        raise ControlError("已有维护任务正在执行，请等待结果")


def queue(action, payload, *, request_id=None):
    with job_lock():
        ensure_no_active_job()
        if action == "first-install":
            inactive()
            runtime = BASE / "runtime"
            if runtime.exists() or runtime.is_symlink():
                raise ControlError("已检测到运行环境，不会覆盖安装；请使用更新")
            if recovery_required():
                raise ControlError("请先核对上次未完成的维护")
            bootstrap.cleanup_orphaned_ready(sys.modules[__name__])
            env = bootstrap.detect(sys.modules[__name__])
            if not env["can_prepare"]:
                raise ControlError("；".join(env["issues"]))
            payload = {"context": context()}
        token = uuid.uuid4().hex
        save(
            PRIVATE / "pending.json",
            {"action": action, "token": token, "payload": payload, "created_at": time.time()},
        )
        local = package_info(BASE / "runtime")
        save(
            PRIVATE / "job.json",
            {
                "state": "queued",
                "local_version": local["version"] if local else None,
                "request_id": request_id,
            },
        )
        messages = {
            "check": "正在检查版本",
            "prefetch-upgrade": "正在准备预下载 WARP 更新包和依赖",
            "prepare-online": "正在自动检测并准备安装文件",
            "first-install": "正在检查首次安装条件",
            "execute": "维护请求已提交；正在再次核对条件",
        }
        progress(messages[action], phase="check_version" if action == "check" else "queued")
    try:
        launch(action, token)
    except Exception:
        with job_lock(wait=True):
            if document(PRIVATE / "pending.json", {}).get("token") == token:
                (PRIVATE / "pending.json").unlink()
                progress("维护进程未能启动，请重试；未执行安装", "failed")
        raise ControlError("维护进程未能启动") from None


def first_install():
    prepare()
    queue("first-install", {})
    return {"queued": True}


def dispatch(action, request_id):
    prepare()
    with claim_request(RUN / "runtime-input", request_id, 4096) as payload:
        if not isinstance(payload, dict):
            raise ControlError("维护请求格式无效")
        if action == "settings":
            h = payload.get("hours")
            if type(h) is not int or h not in (0, 24, 72, 168):
                raise ControlError("请选择支持的检查频率")
            save(PRIVATE / "settings.json", {"hours": h})
            result = {"saved": True}
        elif action == "pin-backup":
            result = set_backup_pin(payload.get("backup_id"), payload.get("expected_pin"))
        elif action == "plan":
            with job_lock():
                ensure_no_active_job()
                result = {"plan": make_plan(payload)}
        elif action in ("check", "execute", "prepare-online", "first-install", "prefetch-upgrade"):
            if (
                action == "prepare-online"
                and "refresh" in payload
                and payload["refresh"] not in bootstrap.COMPONENTS
            ):
                raise ControlError("请选择有效的下载组件")
            if action == "first-install" and payload != {"confirmation": "CONFIRM"}:
                raise ControlError("请先确认首次安装 WARP")
            queue(action, payload, request_id=request_id.split(":")[0])
            result = {"submitted": True}
        else:
            raise ControlError("不支持的维护操作")
    return {"request_id": request_id.split(":")[0], **result}


def job(action, token):
    # Claim a queued operation once; a scheduler cannot consume a UI confirmation.
    with job_lock(wait=True):
        d = document(PRIVATE / "pending.json", {})
        if d.get("token") != token or d.get("action") != action:
            raise ControlError("维护队列已过期")
        (PRIVATE / "pending.json").unlink()
        if not -5 <= time.time() - d.get("created_at", 0) < 60:
            progress("维护任务未及时启动，请重新提交", "failed")
            raise ControlError("维护队列已过期")
    try:
        if action == "check":
            c = check()
            progress(
                c["message"],
                "success" if c["state"] == "checked" else "failed",
                phase="complete" if c["state"] == "checked" else "check_version",
            )
        elif action == "prefetch-upgrade":
            prefetch_upgrade()
        elif action == "prepare-online":
            bootstrap.prepare(sys.modules[__name__], refresh=d["payload"].get("refresh"))
        elif action == "first-install":
            expected = d["payload"]["context"]
            verify_context(expected)
            module = sys.modules[__name__]
            try:
                with job_lock():
                    plan = make_plan({"operation": "online-install"}, expected_context=expected)
            except bootstrap.StalePreparation:
                bootstrap.prepare(module, continuous=True)
                with job_lock():
                    plan = make_plan({"operation": "online-install"}, expected_context=expected)
            execute(plan["id"], "CONFIRM")
        elif action == "execute":
            p = d["payload"]
            execute(p.get("plan_id"), p.get("confirmation"))
    except Exception as e:
        progress(
            str(e) if isinstance(e, ControlError) else "维护任务未完成，请刷新核对恢复状态",
            "failed",
        )


def recover_interrupted_check():
    # The whole index fetch has a 50-second command deadline. Only the lock
    # owner may change its state; an unusually slow live reader is left alone.
    def expired(record):
        age = time.time() - record.get("last_attempt_at", 0)
        return record.get("state") == "checking" and (age > 120 or age < -300)

    path = PRIVATE / "check.json"
    if expired(document(path, {})):
        with job_lock():
            state = document(path, {})
            if expired(state):
                state.update(state="failed", message="上次版本检查已中断，请重新检查更新")
                save(path, state)


def watch():
    # One process, bounded daily metadata reads; independent of tunnel enablement.
    while True:
        try:
            recover_interrupted_check()
            j = document(PRIVATE / "job.json", {})
            if j.get("state") == "running" and time.time() - j.get("updated_at", 0) > 120:
                with job_lock():
                    j = document(PRIVATE / "job.json", {})
                    if j.get("state") == "running" and time.time() - j.get("updated_at", 0) > 120:
                        progress(
                            "上次维护进程未完成，请核对恢复状态；未自动重试安装", "interrupted"
                        )
                j = document(PRIVATE / "job.json", {})
            if (
                j.get("state") != "running"
                and package_info(BASE / "runtime", probe=False)
                and due()
            ):
                check(scheduled=True)
        except Exception:
            pass
        time.sleep(60)
