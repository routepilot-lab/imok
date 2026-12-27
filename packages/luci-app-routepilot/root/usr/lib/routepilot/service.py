"""Own and apply the routing data plane."""

import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time
import uuid

from recovery_watch import ConnectRetry
from runtime import atomic, command, uci_value, RUN, RULES
from masque_config import (
    LEGACY_PRIORITY,
    MARK,
    TABLE,
    PRIORITY,
)
from mplane import Plane, cli, fw4_remove, net
from native import NativeDNS
from egress_guard import Guard
from ipv6_plane import (
    PEER_ADDRESS as IPV6_PEER,
    proxy_selectors as ipv6_proxy_selectors,
    require_lan_ipv6,
    clear_selected_conntrack as clear_ipv6_conntrack,
)

IPV6_OWNER = RUN / "ipv6-routing-owner"
from dns_runtime import classification_control, refresh_heartbeat
from domain_sets import classification_fingerprints, migration_commands
from worker_backend import WorkerLineFailure, WorkerPlane

from rules_update import finish_interrupted_update
from warp_cli import TunnelPending, TunnelStatus, UnknownTunnelStatus, read_status
from warp_bootstrap_dns import FIELDS as WARP_DNS_FIELDS

FALLBACK_MESSAGE = {
    "blocked": "已阻断启用断网保护设备的外网",
    "direct": "已撤回接管，允许宽带直连",
    "unknown": "当前网络路径未确认",
}

DHCP_LEASES = Path("/tmp/dhcp.leases")
UNKNOWN_PROBE_SECONDS = 4
UNKNOWN_STATUS_SECONDS = 300
GUARDED_STATUS_TIMEOUT = 2
UNKNOWN_RENEWAL_RESERVE = 2
TRANSIENT_PENDING_GRACE = 15
DNS_STARTUP_SECONDS = 8.0
DNS_READY_POLL = 0.05
POLICY_SELECTOR = ("fwmark", f"{MARK:#x}/0xff000000", "lookup", str(TABLE))
POLICY_RULE = ("from", "all", *POLICY_SELECTOR)


def verify_dns_path(spec, route):
    from dns_diagnostics import probe, TARGETS
    from native import dns_route
    index, path = route
    policy = dict(spec["policies"][index-1])
    for name in ("dns_domestic", "dns_foreign", "transport"):
        policy.setdefault(name, spec.get(name))
    policy.setdefault("china_domains", spec.get("china_domains", ()))
    for target in TARGETS:
        if dns_route(target[1], policy)[2] == path:
            return probe(policy, index-1, target, "udp", timeout=1)["state"] == "ok"
    return False


def dns_quality(run, runtime_id, epoch):
    # The process heartbeat and actual upstream replies are separate signals.
    try:
        state = json.loads((Path(run) / "dns-state.json").read_text())
        if (state.get("runtime_id"), state.get("table_epoch")) != (runtime_id, epoch):
            return ()
        return tuple((policy["index"], path) for policy in state["policies"]
                     for path, stats in policy.get("outcomes", {}).items() if stats["degraded"])
    except (AttributeError, KeyError, TypeError, ValueError, OSError):
        return ()


def check_dns_progress(service):
    epoch = getattr(service, "table_epoch", None)
    service.dns_degraded = ()
    if not epoch or not service.runtime_id or dns_state_ready(RUN, service.runtime_id, epoch):
        if epoch and service.runtime_id:
            service.dns_degraded = dns_quality(RUN, service.runtime_id, epoch)
        service._dns_stale = None
        return
    now = time.monotonic()
    key = (service.runtime_id, epoch)
    previous = getattr(service, "_dns_stale", None)
    if not previous or previous[0] != key:
        service._dns_stale = key, now + 12
        return
    if now < previous[1] or now < getattr(service, "_dns_retry", 0):
        return
    service._dns_stale = key, now + 12
    if refresh_heartbeat(RUN, *key, service.compiled.get("dns", {})):
        # A responsive listener with an unwritable status file must not churn.
        if dns_state_ready(RUN, *key):
            service._dns_stale = None
        return
    if dns_state_ready(RUN, *key) or service.recover_dns_child(stalled=True):
        service._dns_stale = None
        return
    raise RuntimeError("设备 DNS 心跳持续异常，正在恢复接管")


def dns_state_ready(run, runtime_id, table_epoch):
    if not runtime_id:
        return False
    try:
        dns = json.loads((Path(run) / "dns-state.json").read_text())
        return (
            isinstance(dns, dict)
            and dns.get("state") == "running"
            and dns.get("runtime_id") == runtime_id
            and (
                table_epoch is None
                or (
                    dns.get("table_epoch") == table_epoch
                    and not dns.get("classification_paused")
                )
            )
            and -1 <= time.time() - float(dns.get("time", 0)) <= 5
        )
    except (OSError, ValueError, TypeError, OverflowError):
        return False


def policy_rules(listing, priority):
    return [
        tuple(rule.split())
        for number, _, rule in (line.strip().partition(":") for line in listing.splitlines())
        if number == str(priority)
    ]


def ensure_policy_rule(family="-4"):
    if family not in ("-4", "-6"):
        raise ValueError("策略路由地址族无效")
    show = ["ip", family, "rule", "show"]
    listing = command(show).stdout
    current = policy_rules(listing, PRIORITY)
    if current and current != [POLICY_RULE]:
        raise ValueError("专用路由优先级被占用")
    if not current:
        command(["ip", family, "rule", "add", "pref", str(PRIORITY), *POLICY_SELECTOR])
        if policy_rules(command(show).stdout, PRIORITY) != [POLICY_RULE]:
            raise RuntimeError("专用策略路由规则未确认，未应用设备接管")
    if POLICY_RULE in policy_rules(listing, LEGACY_PRIORITY):
        command(["ip", family, "rule", "del", "pref", str(LEGACY_PRIORITY), *POLICY_SELECTOR])


def guard_fallback(guard, direct):
    if guard.state == "blocking":
        return "blocked"
    if guard.selectors or guard.state == "unverified":
        return "unknown"
    return "direct" if direct else "unknown"


class CaptureUnavailable(RuntimeError):
    def __init__(self, message, *, withdrawn=False):
        super().__init__(message)
        self.withdrawn = withdrawn


class CaptureCleanupUnconfirmed(RuntimeError):
    def __init__(self):
        super().__init__("接管清理未确认，正在停止线路")


def preflight(cfg):
    if uci_value("shadowsocksr.@global[0].global_server") not in ("", "nil"):
        raise ValueError("SSR 当前正在接管设备；本插件未改动 SSR，请先解决接管冲突")
    if (
        uci_value("openclash.config.enable") == "1"
        or uci_value("passwall.@global[0].enabled") == "1"
    ):
        raise CaptureUnavailable("其他分流软件正在启用，未接管任何设备")
    waiting = {}
    selected = []
    if cfg["main"].get("scope", "devices") != "lan":
        if not any(
            p.get("enabled") == "1" and p.get("mode") != "direct" for p in cfg["policies"]
        ):
            raise ValueError("请在「设备」启用至少一条代理策略")
        try:
            lines = DHCP_LEASES.read_text().splitlines()
        except FileNotFoundError:
            lines = []  # dnsmasq may not have written its first lease after boot.
        leases = {}
        for line in lines:
            parts = line.split()
            if len(parts) >= 3:
                leases.setdefault(parts[2], set()).add(parts[1].lower())
        known_macs = set().union(*leases.values())
        for policy in cfg["policies"]:
            if policy.get("enabled") != "1" or policy.get("mode") == "direct":
                continue
            ip, mac = policy.get("ip"), policy.get("mac", "").lower()
            if leases.get(ip) == {mac}:
                selected.append((ip, mac))
                continue
            reason = "lease_mismatch" if ip in leases or mac in known_macs else "lease_missing"
            waiting[policy["id"]] = dict(
                name=str(policy.get("name") or policy["id"])[:64], reason=reason
            )
    legacy = (
        cfg["main"].get("legacy_phone_ip", ""),
        cfg["main"].get("legacy_phone_mac", "").lower(),
    )
    if uci_value("warp_phone.main.enabled") == "1" and selected and legacy not in selected:
        raise ValueError("原手机 WARP 正在启用；本次仅支持对原手机进行替换试用")
    from masque_config import ipv6_proxy_expected
    ipv6_requested = bool(ipv6_proxy_selectors(cfg))
    ipv6_proxy = ipv6_requested and bool(ipv6_proxy_expected(cfg["main"]))
    if ipv6_proxy:
        from egress_guard import validate_activation
        validate_activation()
        require_lan_ipv6(cfg["main"], command)
        if not IPV6_OWNER.exists():
            if command(["ip", "-6", "route", "show", "table", str(TABLE)], check=False).stdout.strip():
                raise ValueError("IPv6 专用策略路由表被占用")
            rules6 = command(["ip", "-6", "rule", "show"]).stdout
            if any(policy_rules(rules6, priority) for priority in (PRIORITY, LEGACY_PRIORITY)):
                raise ValueError("IPv6 专用路由优先级被占用")
    owned = (RUN / "active-owner").exists()
    if not owned:
        if command(["nft", "list", "table", "inet", "routepilot"], check=False).returncode == 0:
            raise ValueError("专用 nftables 表被占用")
        if command(["ip", "-4", "route", "show", "table", str(TABLE)], check=False).stdout.strip():
            raise ValueError("专用策略路由表被占用")
        listing = command(["ip", "-4", "rule", "show"]).stdout
        if any(policy_rules(listing, priority) for priority in (PRIORITY, LEGACY_PRIORITY)):
            raise ValueError("专用路由优先级被占用")
    return waiting


def waiting_device_message(waiting):
    return "；".join(
        row["name"]
        + (
            "：等待 DHCP 租约"
            if row["reason"] == "lease_missing"
            else "：DHCP 地址与保存的策略不符"
        )
        for row in waiting.values()
    )


_last_routing_digest = None


def routing_digest(cfg, directory=None):
    global _last_routing_digest
    main = {k: v for k, v in cfg["main"].items()
            if k not in ("apply_nonce", "update_nonce", "update_hours", "warp_memory_recovery",
                         "warp_daily_rebuild", *WARP_DNS_FIELDS)
            and not k.endswith("_url")}
    digest = hashlib.sha256(json.dumps({**cfg, "main": main}, sort_keys=True).encode())
    paths = sorted((directory if directory is not None else RULES).glob("*.txt"))
    signature = []
    for path in paths:
        st = path.stat()
        signature.append((path, st.st_dev, st.st_ino, st.st_size, st.st_ctime_ns, st.st_mtime_ns))
    key = (digest.digest(), signature)
    if _last_routing_digest is not None and _last_routing_digest[0] == key:
        return _last_routing_digest[1]
    # Called under the rule snapshot lock. Keep the original byte-for-byte digest.
    for path in paths:
        with path.open("rb") as source:
            while chunk := source.read(64 * 1024):
                digest.update(chunk)
    result = digest.hexdigest()
    _last_routing_digest = (key, result)
    return result


def _write_dns_spec(dns_dict):
    spec = dict(dns_dict)
    policies = spec.get("policies")
    if isinstance(policies, list):
        shared_keys = (
            "china_domains",
            "mode_domains",
            "custom_direct_domains",
            "custom_proxy_domains",
        )
        if "china_domains" not in spec and policies and "china_domains" in policies[0]:
            spec["china_domains"] = policies[0]["china_domains"]
        spec["policies"] = [
            {k: v for k, v in p.items() if k not in shared_keys}
            for p in policies
        ]
    china_domains = spec.pop("china_domains", None)
    if china_domains is not None:
        china_file = RUN / "dns-china-domains.txt"
        atomic(china_file, "\n".join(china_domains) + ("\n" if china_domains else ""), 0o600)
        spec["china_domains_file"] = str(china_file)
    domain_rules = spec.pop("domain_rules", None)
    if domain_rules:
        rule_files = {}
        for mode, entries in domain_rules.items():
            if re.fullmatch(r"[a-z0-9_]{1,16}", str(mode)):
                mode_file = RUN / f"dns-mode-{mode}.txt"
                atomic(mode_file, "\n".join(entries) + ("\n" if entries else ""), 0o600)
                rule_files[mode] = str(mode_file)
        spec["domain_rule_files"] = rule_files
    atomic(RUN / "dns.json", json.dumps(spec), 0o600)


def clear_dns_redirects():
    for extra in (RUN / "dns-china-domains.txt", *RUN.glob("dns-mode-*.txt")):
        extra.unlink(missing_ok=True)
    spec = RUN / "dns.json"
    if not spec.is_file():
        return
    for policy in json.loads(spec.read_text())["policies"]:
        port = int(policy["port"])
        if not 12100 <= port <= 12107:
            raise ValueError("独立 DNS 端口超出接管范围")
        address = str(ipaddress.IPv4Network(policy["ip"]))
        for protocol in ("udp", "tcp"):
            # Existing DNAT connections outlive removal of their nft rule.
            command(
                [
                    "conntrack",
                    "-D",
                    "-p",
                    protocol,
                    "-s",
                    address,
                    "--dst-nat",
                    "--dport",
                    "53",
                    "--reply-port-src",
                    str(port),
                ],
                check=False,
                timeout=3,
            )
    spec.unlink()


def clear_ipv6_dns_redirects():
    # Owned translated ports identify these flows even after privacy addresses
    # rotate or a removed device disappears from the neighbor cache.
    for port in range(12100, 12108):
        for protocol in ("udp", "tcp"):
            command([
                "conntrack", "-D", "-f", "ipv6", "-p", protocol,
                "--dst-nat", "--dport", "53", "--reply-port-src", str(port),
            ], check=False, timeout=3)


class Service:
    def __init__(self):
        self.backend = "masque"
        self.plane = Plane()
        self.dns = NativeDNS()
        self.egress_guard = Guard()
        self.ipv6_guard = self.egress_guard.ipv6
        self.ipv6_exit_ip = ""
        self.ipv6_proxy_warning = ""
        self.ipv6_verified_at = 0.0
        self.compiled = None
        self.exit_ip = ""
        self.runtime_id = ""
        self.update_job = None
        self.worker_failed_nonce = None
        self.recovery_started = None
        self.reconnect = ConnectRetry()
        self.recovery_reason = None
        self.connected_since = None
        self.transient_pending_since = None
        self.bootstrap_resolv_restored = False
        self.last_status_check = None
        self.unknown_since = None
        self.expected_exit = ""
        self.verified_exit = None
        self.endpoint_proof = None
        self.table_epoch = None
        self.last_fw4_check = None

    def _wait_dns_ready(self, runtime_id, table_epoch, *, timeout=DNS_STARTUP_SECONDS):
        deadline = time.monotonic() + timeout
        while True:
            if not self.dns.alive():
                raise RuntimeError("独立 DNS 未启动，已撤回设备策略")
            if dns_state_ready(RUN, runtime_id, table_epoch):
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("独立 DNS 监听就绪超时，已撤回设备策略")
            time.sleep(min(DNS_READY_POLL, remaining))

    def note_unknown_status(self):
        self.connected_since = None
        self.transient_pending_since = None
        if self.unknown_since is None:
            self.unknown_since = time.monotonic()
        self.recovery_started = None
        self.reconnect.state = None
        self.recovery_reason = None

    def verify_unknown_exit(self, vnet, expected, *, timeout=UNKNOWN_PROBE_SECONDS):
        self.note_unknown_status()
        if not expected and self.verified_exit is not None:
            plane, previous_vnet, ip = self.verified_exit
            if plane is self.plane and previous_vnet == vnet:
                expected = ip
        try:
            if timeout <= 0 or not ipaddress.IPv4Address(expected).is_global:
                raise ValueError("missing confirmed exit")
            started = time.monotonic()
            budget=getattr(self,"incident",None)
            if budget:
                from probe_budget import admission
                with admission(budget.path.parent,"final"):
                    observed=ipaddress.IPv4Address(self.plane.probe(strict=True,timeout=timeout))
            else:
                observed = ipaddress.IPv4Address(self.plane.probe(strict=True, timeout=timeout))
            if str(observed) != expected or time.monotonic() - started > timeout:
                raise ValueError("exit unconfirmed")
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            self.egress_guard.block("reconnect")
            raise UnknownTunnelStatus() from None
        return str(observed)

    def tunnel_ready(self):
        guarded = bool(self.egress_guard.selectors)
        state = read_status(cli, timeout=GUARDED_STATUS_TIMEOUT if guarded else None)
        self.last_status_check = time.monotonic()
        incident = getattr(self, "incident", None)
        if incident:
            incident.link(state is TunnelStatus.CONNECTED)
        if state is TunnelStatus.UNKNOWN:
            self.note_unknown_status()
            if not guarded and self.compiled:
                self.verify_unknown_exit(self.compiled["vnet"], self.expected_exit)
            return
        self.unknown_since = None
        now = self.last_status_check
        if state is TunnelStatus.CONNECTED:
            if (self.transient_pending_since is not None or self.recovery_started is not None) and self.exit_ip and self.compiled is not None:
                incident = getattr(self, "incident", None)
                plane = self.plane
                try:
                    def verify():
                        return plane.probe(strict=True, timeout=2)
                    proof = incident.observe(("blip", self.runtime_id, self.table_epoch,
                                              self.transient_pending_since),verify) if incident else verify()
                except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
                    proof = False
                if proof != self.exit_ip:
                    if proof or self.transient_pending_since is None or now - self.transient_pending_since >= TRANSIENT_PENDING_GRACE:
                        raise TunnelPending(self.recovery_reason)
                    return
            if (
                self.transient_pending_since is not None
                or self.bootstrap_resolv_restored
                or getattr(self.plane, "bootstrap_resolv_active", False) is True
            ) and hasattr(self.plane, "sync_tunnel_resolv"):
                self.plane.sync_tunnel_resolv()
            self.bootstrap_resolv_restored = False
            # A withdrawn plane must pass _apply's strict exit check first.
            if self.compiled is None and self.recovery_started is not None and self.exit_ip:
                return
            self.transient_pending_since = None
            self.recovery_started = None
            if self.reconnect.incident is None:
                self.reconnect = ConnectRetry()
            self.recovery_reason = None
            if self.connected_since is None:
                self.connected_since = now
            return
        if getattr(self, "ipv6_guard", None) and self.ipv6_guard.active:
            self.ipv6_guard.block()
        if guarded:
            self.egress_guard.block("reconnect")
        if hasattr(self.plane, "restore_bootstrap_resolv"):
            self.plane.restore_bootstrap_resolv()
            self.bootstrap_resolv_restored = True
        was_established = (
            self.connected_since is not None or self.transient_pending_since is not None
        )
        self.connected_since = None
        if self.recovery_started is None:
            self.recovery_started = now
        if self.recovery_reason is None:
            self.recovery_reason = state
        # RecoveryWatch in the supervisor owns the shared pending/unknown deadline.
        self.reconnect.state = state.value
        incident = getattr(self, "incident", None)
        if incident:
            incident.degraded()
            self.reconnect.incident = incident
        if state is TunnelStatus.DISCONNECTED:
            from line_executor import dispatch

            check = getattr(self, "connect_check", None)

            def retry(*args, **options):
                return dispatch(check, lambda: cli(*args, **options), run=RUN)

            self.reconnect.disconnected(retry)
        if not guarded and self.compiled is not None and was_established:
            if self.transient_pending_since is None:
                self.transient_pending_since = now
            if (now - self.transient_pending_since < TRANSIENT_PENDING_GRACE
                    and not (incident and incident.flapping())):
                return
            self.transient_pending_since = None
        raise TunnelPending(self.recovery_reason, connect_sent=bool(self.reconnect.attempts))

    def suspend_capture(self, *, protection_reason="reconnect"):
        direct = self.withdraw(protection_reason=protection_reason)
        if self.backend == "worker" and protection_reason == "capture_unavailable":
            direct = fw4_remove("worker", verify=True) and direct
        self.dns.stop()
        self.compiled = None
        self.runtime_id = ""
        self.transient_pending_since = None
        self.last_status_check = None
        return direct

    def _remove_ipv6_routes(self):
        if not IPV6_OWNER.exists():
            return True
        for args in (
            ["ip", "-6", "rule", "del", "pref", str(PRIORITY), *POLICY_SELECTOR],
            ["ip", "-6", "rule", "del", "pref", str(LEGACY_PRIORITY), *POLICY_SELECTOR],
            ["ip", "-6", "route", "del", "default", "via", IPV6_PEER, "dev", "rp-host", "table", str(TABLE)],
            ["ip", "-6", "route", "del", "unreachable", "default", "metric", "4294967295", "table", str(TABLE)],
        ):
            command(args, check=False)
        rules = command(["ip", "-6", "rule", "show"]).stdout
        routes = command(["ip", "-6", "route", "show", "table", str(TABLE)], check=False).stdout
        clean = not routes.strip() and not any(
            POLICY_RULE in policy_rules(rules, priority) for priority in (PRIORITY, LEGACY_PRIORITY)
        )
        if clean:
            IPV6_OWNER.unlink(missing_ok=True)
        return clean

    def withdraw(self, *, protection_reason="capture_stopped"):
        self.egress_guard.block(protection_reason)
        if getattr(self, "ipv6_guard", None):
            self.ipv6_guard.block()
        self.ipv6_exit_ip = ""
        self.ipv6_verified_at = 0.0
        owner = RUN / "active-owner"
        clean = True
        if (self.compiled and self.compiled.get("ipv6_proxy")) or (getattr(self, "ipv6_guard", None) and self.ipv6_guard.active) or IPV6_OWNER.exists():
            try:
                clear_ipv6_dns_redirects()
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
                clean = False
        try:
            clean = self._remove_ipv6_routes() and clean
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
            clean = False
        if owner.exists():
            # Keep the journal until all owned capture resources are verified absent.
            for args in (
                ["nft", "delete", "table", "inet", "routepilot"],
                [
                    "ip",
                    "-4",
                    "rule",
                    "del",
                    "pref",
                    str(PRIORITY),
                    *POLICY_SELECTOR,
                ],
                [
                    "ip",
                    "-4",
                    "rule",
                    "del",
                    "pref",
                    str(LEGACY_PRIORITY),
                    *POLICY_SELECTOR,
                ],
                [
                    "ip",
                    "-4",
                    "route",
                    "del",
                    "default",
                    "via",
                    "10.254.239.2",
                    "dev",
                    "rp-host",
                    "table",
                    str(TABLE),
                ],
                ["ip", "-4", "route", "del", "default", "dev", "rp-backup", "table", str(TABLE)],
                [
                    "ip",
                    "-4",
                    "route",
                    "del",
                    "unreachable",
                    "default",
                    "metric",
                    "4294967295",
                    "table",
                    str(TABLE),
                ],
            ):
                try:
                    command(args, check=False)
                except Exception:
                    clean = False
            try:
                tables = json.loads(command(["nft", "-j", "list", "tables"]).stdout)["nftables"]
                rules = command(["ip", "-4", "rule", "show"]).stdout
                routes = json.loads(
                    command(["ip", "-j", "-4", "route", "show", "table", "all"]).stdout
                )
                clean = clean and not any(
                    t.get("table", {}).get("name") == "routepilot"
                    and t["table"].get("family") == "inet"
                    for t in tables
                )
                clean = clean and not any(
                    POLICY_RULE in policy_rules(rules, priority)
                    for priority in (PRIORITY, LEGACY_PRIORITY)
                )
                clean = clean and not any(str(r.get("table")) == str(TABLE) for r in routes)
            except Exception:
                clean = False
            if clean:
                try:
                    clear_dns_redirects()
                except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
                    clean = False
            if clean:
                owner.unlink(missing_ok=True)
        try:
            self.dns.stop()
        except Exception:
            clean = False
        self.compiled = None
        self.table_epoch = None
        self.last_fw4_check = None
        self.transient_pending_since = None
        self.last_status_check = None
        return clean

    def stop(self, restore=True):
        self.connected_since = None
        self.transient_pending_since = None
        self.bootstrap_resolv_restored = False
        self.last_status_check = None
        self.recovery_reason = None
        self.unknown_since = None
        self.verified_exit = None
        self.endpoint_proof = None
        self.expected_exit = ""
        self.recovery_started = None
        self.reconnect = ConnectRetry()
        clean = True
        if self.update_job and self.update_job.poll() is None:
            try:
                os.killpg(self.update_job.pid, signal.SIGTERM)
                self.update_job.wait(timeout=3)
            except Exception:
                try:
                    os.killpg(self.update_job.pid, signal.SIGKILL)
                    self.update_job.wait(timeout=3)
                except Exception:
                    clean = False
        self.update_job = None
        finish_interrupted_update()
        try:
            clean = self.withdraw() and clean
        except Exception:
            clean = False
        try:
            self.plane.stop()  # Includes only imok-owned resources.
            if self.backend != "worker":
                WorkerPlane().stop()
        except Exception:
            clean = False
        if restore and clean:
            try:
                clear_dns_redirects()
            except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
                clean = False
        legacy = "无需恢复旧手机策略"
        marker = RUN / "phone-paused"
        if marker.exists():
            legacy = "旧手机策略保持暂停"
            if restore:
                try:
                    if uci_value("warp_phone.main.enabled") == "1":
                        command(["/etc/init.d/warp-phone", "start"])
                        legacy = "旧手机策略启动命令已成功执行"
                    else:
                        legacy = "旧手机策略已由配置关闭，无需恢复"
                    marker.unlink(missing_ok=True)
                except Exception:
                    legacy = "旧手机策略恢复失败，请检查服务"
                    clean = False
        return dict(direct=clean, legacy=legacy)

    def tunnel_mss(self):
        try:
            args = [
                "ip",
                "-j",
                "link",
                "show",
                "dev",
                "rp-backup" if self.backend == "worker" else "CloudflareWARP",
            ]
            execute = command if self.backend == "worker" else net
            mtu = int(json.loads(execute(args, timeout=2).stdout)[0]["mtu"])
            if 576 <= mtu <= 65535:
                return mtu - 40
        except (OSError, RuntimeError, ValueError, KeyError, IndexError, subprocess.TimeoutExpired):
            pass
        return 1280 - 40

    def install_capture_table(self, compiled, *, exists, old=None, live_dns=False, epoch=None):
        old_epoch = self.table_epoch
        epoch = epoch or uuid.uuid4().hex
        if live_dns:
            self.egress_guard.block("reconfigure")
            classification_control(RUN, self.runtime_id, old_epoch)
        transaction = ("delete table inet routepilot\n" if exists else "") + compiled["nft"]
        if exists and old:
            old_sets = classification_fingerprints(old)
            new_sets = classification_fingerprints(compiled)
            if any(old_sets.get(name) == value for name, value in new_sets.items()):
                started = time.monotonic()
                snapshot = command(["nft", "-n", "list", "table", "inet", "routepilot"], timeout=3)
                transaction += "\n" + migration_commands(
                    snapshot.stdout, old_sets, new_sets, time.monotonic() - started
                )
        command(["nft", "-f", "-"], data=transaction)
        if live_dns:
            classification_control(RUN, self.runtime_id, old_epoch, resume=epoch)
        self.table_epoch = epoch
        compiled["dns"]["table_epoch"] = epoch

    def apply(self, cfg, compiled):
        if self.backend != "worker":
            return self._apply(cfg, compiled)
        try:
            return self._apply(cfg, compiled)
        except (WorkerLineFailure, UnknownTunnelStatus):
            raise
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
            try:
                clean = self.suspend_capture(protection_reason="capture_unavailable")
            except Exception:
                clean = False
            if not clean:
                raise CaptureCleanupUnconfirmed() from error
            message = (
                str(error) if isinstance(error, (ValueError, RuntimeError)) else "本地接管暂不可用"
            )
            raise CaptureUnavailable(message, withdrawn=True) from error

    def _apply(self, cfg, compiled):
        self.ipv6_guard.configure(cfg)
        self.egress_guard.block("reconfigure")
        self.ipv6_guard.block()
        self.ipv6_proxy_warning = compiled.get("ipv6_proxy_warning", "")
        self.ipv6_exit_ip = ""
        self.ipv6_verified_at = 0.0
        if not compiled.get("ipv6_proxy") and not self._remove_ipv6_routes():
            raise RuntimeError("IPv6 旧接管路由清理未确认")
        # Validate the complete nft transaction before pausing the original phone policy.
        exists = (
            command(["nft", "list", "table", "inet", "routepilot"], check=False).returncode == 0
        )
        candidate = ("delete table inet routepilot\n" if exists else "") + compiled["nft"]
        command(["nft", "-c", "-f", "-"], data=candidate)
        if self.backend != "worker":
            self.plane.protocol_preference = cfg["main"].get("warp_protocol", "auto")
        try:
            options = {"retry": self.reconnect} if self.backend == "masque" else {}
            state = self.plane.connect(compiled["vnet"], **options)
        except UnknownTunnelStatus:
            self.note_unknown_status()
            raise
        if self.backend != "worker":
            self.bootstrap_resolv_restored = False
        if compiled["nft"].startswith("table inet routepilot {"):
            from masque_config import mss_clamp

            compiled["nft"] = mss_clamp(compiled["nft"], self.backend, self.tunnel_mss())
            command(
                ["nft", "-c", "-f", "-"],
                data=("delete table inet routepilot\n" if exists else "") + compiled["nft"],
            )
        guarded = bool(self.egress_guard.selectors)
        expected = (
            "" if self.backend == "worker" else cfg["main"].get("expected_" + compiled["exit"], "")
        )
        # Recheck the same exit immediately before capture, even if the automatic
        # trial used an observed baseline rather than a configured address.
        proof = self.endpoint_proof
        after_trial = (self.backend == "masque" and proof is not None
                       and proof[0] is self.plane and proof[1] == compiled["vnet"])
        if after_trial:
            if state is not TunnelStatus.CONNECTED or self.plane.protocol != "MASQUE":
                raise UnknownTunnelStatus()
            expected = expected or proof[2]
        if state is TunnelStatus.UNKNOWN:
            self.exit_ip = self.verify_unknown_exit(compiled["vnet"], expected)
        else:
            self.unknown_since = None
            incident=getattr(self,"incident",None)
            if self.backend=="masque" and incident and (incident.number or after_trial or guarded):
                from probe_budget import admission
                with admission(incident.path.parent,"final"):
                    self.exit_ip=self.plane.probe(strict=True)
            elif after_trial or (self.backend=="masque" and guarded):
                self.exit_ip=self.plane.probe(strict=True)
            else:
                self.exit_ip=self.plane.probe()
        observed_ip = ipaddress.IPv4Address(self.exit_ip)
        if guarded and not observed_ip.is_global:
            raise ValueError("未确认可用的公网出口，断网保护保持阻断")
        if expected and self.exit_ip != expected:
            raise ValueError("实际公网出口不符合所选服务器；未应用新设备策略")
        if compiled.get("ipv6_proxy"):
            if self.backend != "masque":
                raise ValueError("当前备用线路不支持 IPv6 代理")
            if getattr(self, "incident", None) is not None:
                # Keep local route/conflict checks on the single writer.
                # Only the external proof can run after IPv4 capture.
                if not self.ipv6_guard.active or self.ipv6_guard.state != "blocking":
                    raise RuntimeError("未确认 IPv6 阻断，取消接管")
                self.plane.prepare_ipv6(gated=True)
            else:
                self.plane.prepare_ipv6()
                self.ipv6_exit_ip = self.plane.probe_ipv6(compiled["ipv6_proxy_expected"])
                self.ipv6_verified_at = time.monotonic()
        # Never change the original UCI or boot enablement. Pause its runtime only.
        taking_phone = any(
            d["mode"] != "direct"
            and (
                (
                    d.get("scope") == "lan"
                    and cfg["main"].get("legacy_phone_ip")
                    and ipaddress.ip_address(cfg["main"]["legacy_phone_ip"])
                    in ipaddress.ip_network(d["ip"])
                )
                or (
                    d["ip"] == cfg["main"].get("legacy_phone_ip")
                    and d["mac"] == cfg["main"].get("legacy_phone_mac", "").lower()
                )
            )
            for d in compiled["devices"]
        )
        if taking_phone and uci_value("warp_phone.main.enabled") == "1":
            atomic(RUN / "phone-paused", "restore original phone service on stop\n")
            command(["/etc/init.d/warp-phone", "stop"])
        elif not taking_phone and (RUN / "phone-paused").exists():
            if uci_value("warp_phone.main.enabled") == "1":
                command(["/etc/init.d/warp-phone", "start"])
            (RUN / "phone-paused").unlink()
        old = self.compiled
        if compiled.get("ipv6_proxy") or (old and old.get("ipv6_proxy")):
            clear_ipv6_dns_redirects()
        self.dns.stop()
        (RUN / "dns-state.json").unlink(missing_ok=True)
        try:
            # Start and confirm the new DNS child has bound all listeners and
            # published matching runtime_id/table_epoch before switching traffic.
            epoch = uuid.uuid4().hex
            runtime_id = uuid.uuid4().hex
            compiled["dns"]["table_epoch"] = epoch
            compiled["dns"]["runtime_id"] = runtime_id
            if self.backend == "worker":
                compiled["dns"]["proxy_dns_override"] = "https://dns.google/dns-query"
                for policy in compiled["dns"]["policies"]:
                    policy["proxy_dns_override"] = compiled["dns"]["proxy_dns_override"]
            _write_dns_spec(compiled["dns"])
            self.dns.start(RUN / "dns.json")
            self._wait_dns_ready(runtime_id, epoch)
            self.plane.forward(compiled["devices"])
            self.last_fw4_check = time.monotonic()
            atomic(RUN / "active-owner", "routepilot devices and route table 51990\n")
            if self.backend == "worker":
                command(["sysctl", "-w", "net.ipv4.conf.rp-backup.rp_filter=0"], check=False)
            command(
                [
                    "ip",
                    "-4",
                    "route",
                    "replace",
                    "unreachable",
                    "default",
                    "metric",
                    "4294967295",
                    "table",
                    str(TABLE),
                ]
            )
            command(
                ["ip", "-4", "route", "replace", *self.tunnel_route(), "table", str(TABLE)]
            )
            # fw4 reload triggered by the original service may recreate its table only.
            exists = (
                command(["nft", "list", "table", "inet", "routepilot"], check=False).returncode == 0
            )
            self.install_capture_table(compiled, exists=exists, old=old, epoch=epoch)
            ensure_policy_rule()
            if compiled.get("ipv6_proxy"):
                atomic(IPV6_OWNER, "routepilot owned IPv6 policy table 51990\n")
                command(["ip", "-6", "route", "replace", "unreachable", "default", "metric", "4294967295", "table", str(TABLE)])
                command(["ip", "-6", "route", "replace", "default", "via", IPV6_PEER, "dev", "rp-host", "table", str(TABLE)])
                ensure_policy_rule("-6")
            self.compiled = compiled
            self.runtime_id = runtime_id
            current_addresses = {d["ip"] for d in compiled["devices"]}
            previous_addresses = {d["ip"] for d in old["devices"]} if old else set()
            if (
                old
                and old.get("config_digest") == compiled.get("config_digest")
                and old.get("config_digest")
                and current_addresses != previous_addresses
            ):
                addresses = current_addresses ^ previous_addresses
            else:
                addresses = current_addresses | previous_addresses
            for address in sorted(addresses):
                command(["conntrack", "-D", "-s", address], check=False)
                if self.backend != "worker":
                    net(["conntrack", "-D", "-s", address], check=False)
            if compiled.get("ipv6_proxy"):
                clear_ipv6_conntrack(compiled["devices"], command, net)
        except Exception:
            # An attached supervisor always withdraws unsafe state (even
            # without a restart credit). Never stop the same plane here too.
            if self.backend != "worker" and getattr(self, "incident", None) is None:
                self.stop(restore=False)
            raise
        self.endpoint_proof = None
        self.expected_exit = expected
        self.transient_pending_since = None
        self.last_status_check = time.monotonic()
        if state is TunnelStatus.CONNECTED:
            self.recovery_started = self.recovery_reason = None
            if self.connected_since is None:
                self.connected_since = self.last_status_check
        if self.backend == "masque" and observed_ip.is_global:
            self.verified_exit = (self.plane, compiled["vnet"], self.exit_ip)

    def confirm_egress_ready(self):
        # Only the explicit IPv6 failure branch may exempt IPv4 from waiting.
        self.ipv6_only_wait = False
        ipv6 = getattr(self, "ipv6_guard", None)
        ipv6_active = bool(ipv6 and ipv6.active and self.compiled and self.compiled.get("ipv6_proxy"))
        if not self.egress_guard.selectors and not ipv6_active:
            return
        deadline = None
        if getattr(self, "unknown_since", None) is not None:
            now = time.monotonic()
            deadline = min(
                self.egress_guard.renewal_deadline(),
                now + UNKNOWN_PROBE_SECONDS + UNKNOWN_RENEWAL_RESERVE,
            )
            timeout = min(UNKNOWN_PROBE_SECONDS, deadline - now - UNKNOWN_RENEWAL_RESERVE)
            self.verify_unknown_exit(self.compiled["vnet"], self.expected_exit, timeout=timeout)

        ready = dns_state_ready(RUN, self.runtime_id, getattr(self, "table_epoch", None))
        if not ready:
            self.egress_guard.block("dns_not_ready")
            if ipv6:
                ipv6.block()
            return False
        # IPv4 and IPv6 are independent leases: an IPv6-only outage must not
        # expire a healthy protected IPv4 route.
        if deadline is None:
            self.egress_guard.allow()
        else:
            try:
                self.egress_guard.allow(deadline=deadline)
            except (TimeoutError, subprocess.TimeoutExpired):
                self.egress_guard.block("reconnect")
                raise UnknownTunnelStatus() from None
        if ipv6_active:
            try:
                ipv6_deadline = min(deadline, ipv6.renewal_deadline()) if deadline is not None else None
                if deadline is not None or time.monotonic() - self.ipv6_verified_at >= 6 or not self.ipv6_exit_ip:
                    timeout = 3 if ipv6_deadline is None else min(3, ipv6_deadline - time.monotonic() - UNKNOWN_RENEWAL_RESERVE)
                    if timeout <= 0:
                        raise TimeoutError("IPv6 防泄漏续期预算已用尽")
                    owner = getattr(self, "incident", None)
                    expected = tuple(self.compiled["ipv6_proxy_expected"])
                    if owner is None:
                        self.ipv6_exit_ip = self.plane.probe_ipv6(list(expected), timeout=timeout)
                        self.ipv6_verified_at = time.monotonic()
                    else:
                        key = (self.runtime_id, self.table_epoch, id(self.plane),
                               getattr(self.plane, "client_pid", None), expected,
                               getattr(self, "unknown_since", None))
                        proof = owner.ipv6_proof(key, self.plane, expected, timeout)
                        if not proof:
                            # While refreshing a valid lease leave its existing
                            # expiry untouched. Never renew with pending data.
                            if (proof is None and deadline is None and self.ipv6_exit_ip
                                    and ipv6.state == "ready"
                                    and time.monotonic() - self.ipv6_verified_at < 9):
                                return True
                            raise TimeoutError("IPv6 出口尚未确认")
                        self.ipv6_exit_ip, self.ipv6_verified_at = proof
                self.plane.check_ipv6(deadline=ipv6_deadline)
                ipv6.allow(deadline=ipv6_deadline)
                self.ipv6_proxy_warning = ""
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
                ipv6.block()
                self.ipv6_only_wait = True
                self.ipv6_proxy_warning = "IPv6 出口尚未确认，IPv6 保持阻断；IPv4 保留当前线路"
                self.ipv6_exit_ip = ""
                return False
        return True

    def recover_dns_child(self, *, stalled=False):
        # Only repair a failed child for the exact still-installed capture table.
        # A new epoch or failed listener check goes through full withdrawal.
        coord = getattr(self, "coordinator", None)
        now = time.monotonic()
        if not (coord and (coord.active or stalled) and not coord.stopping() and self.runtime_id
                and self.table_epoch and now >= getattr(self, "_dns_retry", 0)):
            return False
        self._dns_retry = now + 60
        self.egress_guard.block("dns_not_ready")
        if self.ipv6_guard.active:
            self.ipv6_guard.block()
        coord.record("dns")
        self.dns.stop()
        (RUN / "dns-state.json").unlink(missing_ok=True)
        spec = dict(self.compiled["dns"], runtime_id=self.runtime_id, table_epoch=self.table_epoch)
        _write_dns_spec(spec)
        self.dns.start(RUN / "dns.json")
        self._wait_dns_ready(self.runtime_id, self.table_epoch)
        return True

    def health(self):
        if not self.compiled:
            return
        log = RUN / "client.log"
        if log.exists() and log.stat().st_size > 2 * 1024 * 1024:
            log.write_text("")
        try:
            if not self.dns.alive() and not self.recover_dns_child():
                raise RuntimeError("设备 DNS 已停止，将撤回当前线路接管")
            if self.backend != "worker":
                self.tunnel_ready()
            if self.unknown_since is None:
                self.plane.optimize()
            # Always check forwarding integrity.
            self.check_capture()
            check_dns_progress(self)
        except WorkerLineFailure:
            raise
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
            if self.backend != "worker":
                raise
            raise CaptureUnavailable("备用线路本地接管暂不可用，正在恢复") from error

    def check_capture(self):
        now = time.monotonic()
        if (
            self.egress_guard.selectors
            or self.last_fw4_check is None
            or now - self.last_fw4_check >= 12
        ):
            listing = command(["nft", "-a", "list", "chain", "inet", "fw4", "forward"]).stdout
            tag = (
                "routepilot-worker-device-out"
                if self.backend == "worker"
                else "routepilot-device-out"
            )
            if (
                tag not in listing
                or (self.backend == "worker" and "routepilot-worker-udp" not in listing)
                or (self.backend != "worker" and "routepilot-control-out" not in listing)
            ):
                self.plane.forward(self.compiled["devices"])
            self.last_fw4_check = now
        if command(["nft", "list", "table", "inet", "routepilot"], check=False).returncode:
            self.install_capture_table(self.compiled, exists=False, live_dns=True)
        listing = command(["ip", "-4", "rule", "show"]).stdout
        if policy_rules(listing, PRIORITY) != [POLICY_RULE]:
            raise RuntimeError("专用策略路由规则已丢失，将撤回 WARP 接管")
        routes = command(
            ["ip", "-4", "route", "show", "table", str(TABLE)], check=False
        ).stdout.splitlines()
        expected = self.tunnel_route()
        if not any(row.split()[: len(expected)] == expected for row in routes):
            raise RuntimeError("专用路由已丢失，将撤回 WARP 接管")
        if self.compiled.get("ipv6_proxy"):
            rules6 = command(["ip", "-6", "rule", "show"]).stdout
            if policy_rules(rules6, PRIORITY) != [POLICY_RULE]:
                raise RuntimeError("IPv6 专用路由规则已丢失，IPv6 保持阻断")
            routes6 = command(["ip", "-6", "route", "show", "table", str(TABLE)], check=False).stdout.splitlines()
            expected6 = ["default", "via", IPV6_PEER, "dev", "rp-host"]
            if not any(row.split()[:len(expected6)] == expected6 for row in routes6):
                raise RuntimeError("IPv6 专用路由已丢失，IPv6 保持阻断")

    def tunnel_route(self):
        if self.backend == "worker":
            return ["default", "dev", "rp-backup"]
        return ["default", "via", "10.254.239.2", "dev", "rp-host"]
