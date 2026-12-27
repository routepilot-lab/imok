"""Isolated official-client namespace. Never changes the host default route."""

import json
import ipaddress
import os
import re
from pathlib import Path
import signal
import stat
import subprocess
import time

from runtime import command, atomic, RUN
from udp_buffers import tune
from runtime_guard import guarded_start, release_plane
from warp_bootstrap_dns import bootstrap_resolver, select_resolver
from warp_cli import (
    InvalidDirectory,
    TunnelPending,
    TunnelStatus,
    UnknownTunnelStatus,
    WarpClientExited,
    parse_directory,
    parse_selected_network,
    read_status,
    read_tunnel_colo,
)

ROOT = Path("/opt/routepilot/runtime")
NS = "routepilot"
EXIT_SELECTION_MISMATCH = "WARP 当前出口与已保存出口不同；检测未切换出口"
HOST = "rp-host"
PEER = "rp-client"
NETNS_CONFIG = Path("/etc/netns") / NS / "resolv.conf"
RETRYABLE_PROBE_CODES = {6, 7, 18, 28, 35, 52, 56}

from ipv6_plane import (
    ensure_namespace as ensure_ipv6_namespace,
    namespace_rules as ipv6_namespace_rules,
    warp_has_ipv6,
    verify_namespace as verify_ipv6_namespace,
)


def net(args, **kwargs):
    return command(["ip", "netns", "exec", NS] + args, **kwargs)


def cli(*args, check=True, timeout=None):
    return net(
        ["chroot", str(ROOT), "/usr/bin/warp-cli", "--accept-tos", *args],
        check=check,
        timeout=timeout
        if timeout is not None
        else (5 if "--help" in args or args and args[0] in ("status", "settings") else 30),
    )


def fw4_remove(backend="masque", *, verify=False):
    if backend not in ("masque", "worker"):
        raise ValueError("专用防火墙归属无效")
    clean = True
    for chain in ("forward", "input"):
        args = ["nft", "-a", "list", "chain", "inet", "fw4", chain]
        listing = command(args, check=False)
        for line in listing.stdout.splitlines():
            worker = 'comment "routepilot-worker-' in line
            if 'comment "routepilot-' in line and worker == (backend == "worker"):
                handle = line.rsplit(" # handle ", 1)[-1].strip()
                if handle.isdigit():
                    command(
                        ["nft", "delete", "rule", "inet", "fw4", chain, "handle", handle],
                        check=False,
                    )
        if verify:
            confirmed = command(args, check=False)
            clean = (
                clean
                and confirmed.returncode == 0
                and not any(
                    'comment "routepilot-' in line
                    and ('comment "routepilot-worker-' in line) == (backend == "worker")
                    for line in confirmed.stdout.splitlines()
                )
            )
    return clean


def control_nat(wan):
    return f"""table inet routepilot_control {{
 chain namespace_nat {{ type nat hook postrouting priority 99; policy accept;
  ip saddr 10.254.239.2 oifname "{wan}" masquerade
 }}
}}
"""


def control_repairs(wan, listing, table):
    """Repair only imOK's control path in one transaction, preserving device rules."""
    changes = []
    if table is None:
        # Refuse to append to an existing table if its read failed or raced a reload.
        changes.extend(["create table inet routepilot_control", control_nat(wan)])
    elif not re.match(r"^table inet routepilot_control\s*\{", table.strip()) or any(
        name != "namespace_nat" for name in re.findall(r"\bchain\s+(\S+)", table)
    ):
        raise ValueError("未确认专用出网表归属")
    elif not all(item in table for item in (
        "chain namespace_nat", "hook postrouting",
        f'ip saddr 10.254.239.2 oifname "{wan}" masquerade',
    )):
        changes.extend(["delete table inet routepilot_control", control_nat(wan)])
    for rule in fw4_rule_text([], wan, HOST, True).splitlines():
        body = rule.removeprefix("insert rule inet fw4 forward ")
        tag = body[body.index('comment "'):]
        rows = [line.strip() for line in listing.splitlines() if tag in line]
        if len(rows) == 1 and rows[0].split(" # handle")[0].replace(", ", ",") == body:
            continue
        for row in rows:
            handle = re.search(r"# handle ([0-9]+)$", row)
            if not handle:
                raise ValueError("无法核验控制规则编号")
            changes.append("delete rule inet fw4 forward handle " + handle[1])
        changes.append(rule)
    return "\n".join(changes) + "\n" if changes else ""


def fw4_install(devices, proxy="rp-host", control=True):
    if proxy not in ("rp-host", "rp-backup"):
        raise ValueError("专用接口无效")
    routes = json.loads(command(["ip", "-j", "-4", "route", "get", "1.1.1.1"]).stdout)
    wan = routes[0].get("dev", "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", wan) or wan in (
        "rp-host",
        "rp-backup",
        "CloudflareWARP",
        "warp_test",
    ):
        raise ValueError("无法确定独立的宽带接口，未修改分流")
    backend = "worker" if proxy == "rp-backup" else "masque"
    fw4_remove(backend)
    command(["nft", "-f", "-"], data=fw4_rule_text(devices, wan, proxy, control))


def fw4_rule_text(devices, wan, proxy, control, *, preview_offload=False):
    """Render the production rules or the offline offload acceptance candidate."""
    backend = "worker" if proxy == "rp-backup" else "masque"
    lines = [
        'insert rule inet fw4 forward iifname "rp-host" ip saddr 10.254.239.2 oifname "eth1" accept comment "routepilot-control-out"',
        'insert rule inet fw4 forward oifname "rp-host" ip daddr 10.254.239.2 ct state established,related accept comment "routepilot-control-return"',
    ]
    if not control:
        lines = []
    for index, p in enumerate(devices):
        if p["mode"] == "direct":
            continue
        # Before fw4's flow-add rule; selected flows cannot retain a stale exit.
        source = (
            ('iifname "%s" ip saddr %s' % (p["lan_interface"], p["ip"]))
            if p.get("scope") == "lan"
            else ("ether saddr %s ip saddr %s" % (p["mac"], p["ip"]))
        )
        lines.append(
            'insert rule inet fw4 input iifname "%s" ip saddr %s meta l4proto { tcp, udp } th dport %d ct status dnat accept comment "routepilot-device-dns"'
            % (p["lan_interface"], p["ip"], p.get("dns_port", 12100 + index))
        )
        if preview_offload and p.get("scope") == "device" and p.get("egress_guard") is False:
            egress = '"rp-host"'
            ingress = 'iifname "rp-host" '
        else:
            egress = '{ "rp-host", "eth1" }'
            ingress = ""
        lines.extend(
            [
                'insert rule inet fw4 forward %s oifname %s accept comment "routepilot-device-out"'
                % (source, egress),
                'insert rule inet fw4 forward %sip daddr %s ct state established,related accept comment "routepilot-device-return"'
                % (ingress, p["ip"]),
            ]
        )
        if backend == "masque" and p.get("ipv6_mode") == "proxy":
            source6 = ('iifname "%s"' % p["lan_interface"]) + (
                "" if p.get("scope") == "lan" else " ether saddr %s" % p["mac"]
            )
            lines.extend([
                'insert rule inet fw4 input %s meta nfproto ipv6 meta l4proto { tcp, udp } th dport %d ct status dnat accept comment "routepilot-device-dns6"'
                % (source6, p.get("dns_port", 12100 + index)),
                'insert rule inet fw4 forward %s meta nfproto ipv6 oifname "rp-host" accept comment "routepilot-device-out6"' % source6,
                'insert rule inet fw4 forward iifname "rp-host" oifname "%s" meta nfproto ipv6 ct state established,related accept comment "routepilot-device-return6"' % p["lan_interface"],
            ])
    text = (
        "\n".join(lines).replace('"eth1"', '"' + wan + '"').replace('"rp-host"', '"' + proxy + '"')
        + "\n"
    )
    if backend == "worker":
        text = text.replace('comment "routepilot-', 'comment "routepilot-worker-')
        # Reject only packets classified for this backup. Domestic/direct UDP
        # and the DNS redirect retain the user's existing policy.
        text += 'insert rule inet fw4 forward oifname "rp-backup" meta l4proto udp reject with icmp type port-unreachable comment "routepilot-worker-udp"\n'
    return text


def tunnel_resolv(text, *, pinned_private=()):
    """Strip non-global WAN peers once tunnel connects unless warp-svc owns loopback DNS
    or the administrator explicitly configured private bootstrap resolvers."""
    servers, others = [], []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "nameserver":
            try:
                servers.append((line, ipaddress.ip_address(parts[1])))
                continue
            except ValueError:
                pass
        others.append(line)
    if any(ip.is_loopback for _, ip in servers):
        return text
    explicit = []
    for raw in pinned_private:
        try:
            addr = ipaddress.IPv4Address(raw)
        except (ipaddress.AddressValueError, TypeError, ValueError):
            continue
        if not addr.is_global and not addr.is_loopback and str(addr) not in explicit:
            explicit.append(str(addr))
    if explicit:
        # Prefer tunnel-routed 1.1.1.1 while keeping the administrator's verified
        # private bootstrap resolver as fallback instead of unprobed 223.5.5.5.
        kept = ["nameserver 1.1.1.1", *(f"nameserver {ip}" for ip in explicit)]
        return "\n".join([*kept, *others]) + "\n"
    kept = [line for line, ip in servers if ip.is_global]
    if not kept:
        kept = ["nameserver 1.1.1.1"]
    return "\n".join([*kept, *others]) + "\n"


class Plane:
    def __init__(self):
        self.owned = False
        self.client_process = None
        self.client_pid = None
        self.last_buffer_check = 0
        self.last_control_check = 0
        self.control_wan = ""
        self.protocol = None
        self.protocol_managed = None
        self.protocol_preference = "auto"
        self.organization = ""
        self.protocol_checked = 0
        self.protocol_observed_at = 0
        self.protocol_warning = ""
        self.colo_session = None
        self.colo_checked = 0
        self.colo = None
        self.dns_preferences = None
        self.warp_dns = None
        self.bootstrap_resolv_active = False
        self.ipv6_enabled = False

    def _pinned_private_resolvers(self):
        raw = []
        prefs = self.dns_preferences
        if isinstance(prefs, dict):
            mode = prefs.get("warp_dns_mode", "auto")
            if mode == "pinned":
                raw.append(prefs.get("warp_dns_pinned", ""))
            elif mode == "custom":
                custom = prefs.get("warp_dns_custom", ())
                if isinstance(custom, (list, tuple)):
                    raw.extend(custom)
        if isinstance(self.warp_dns, dict) and self.warp_dns.get("source") in ("pinned", "custom"):
            raw.append(self.warp_dns.get("address", ""))
        result = []
        for item in raw:
            try:
                addr = ipaddress.IPv4Address(item)
            except (ipaddress.AddressValueError, TypeError, ValueError):
                continue
            if not addr.is_global and not addr.is_loopback and str(addr) not in result:
                result.append(str(addr))
        return tuple(result)

    def sync_tunnel_resolv(self):
        chroot_resolv = ROOT / "etc/resolv.conf"
        if chroot_resolv.is_file():
            atomic(
                NETNS_CONFIG,
                tunnel_resolv(
                    chroot_resolv.read_text(),
                    pinned_private=self._pinned_private_resolvers(),
                ),
                0o644,
            )
            self.bootstrap_resolv_active = False

    def restore_bootstrap_resolv(self):
        chroot_resolv = ROOT / "etc/resolv.conf"
        if chroot_resolv.is_file():
            try:
                atomic(NETNS_CONFIG, chroot_resolv.read_text(), 0o644)
                self.bootstrap_resolv_active = True
            except OSError:
                pass

    def exists(self):
        return any(
            line.split()[0] == NS
            for line in command(["ip", "netns", "list"]).stdout.splitlines()
            if line.split()
        )

    def start(self):
        if self.owned:
            if self.client_process is None or self.client_process.poll() is not None:
                raise WarpClientExited()
            if not self.exists():
                raise RuntimeError("WARP 专用网络已丢失，正在重新建立线路")
            return
        self._start()

    @guarded_start
    def _start(self):
        if not (ROOT / "usr/bin/warp-svc").exists():
            raise ValueError("尚未安装适用于此路由器的 MASQUE 运行环境")
        if self.exists() or command(["ip", "link", "show", HOST], check=False).returncode == 0:
            raise ValueError("专用网络名称被占用，未修改现有网络")
        if (
            command(["nft", "list", "table", "inet", "routepilot_control"], check=False).returncode
            == 0
        ):
            raise ValueError("专用控制表被占用")
        for route in json.loads(
            command(["ip", "-j", "-4", "route", "show", "table", "main"]).stdout
        ):
            if route.get("dst", "default") != "default" and ipaddress.ip_network(
                route["dst"], strict=False
            ).overlaps(ipaddress.ip_network("10.254.239.0/30")):
                raise ValueError("专用隧道网段与现有网络重叠，未修改现有网络")
        wan = json.loads(command(["ip", "-j", "-4", "route", "get", "1.1.1.1"]).stdout)[0].get(
            "dev", ""
        )
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", wan):
            raise ValueError("宽带接口名称无效")
        # These identifiers are private to this package. Journal intent first.
        atomic(RUN / "masque-owner.json", json.dumps({"namespace": NS, "root": str(ROOT)}))
        self.owned = True
        try:
            for name in (
                "proc",
                "sys",
                "dev/net",
                "run/dbus",
                "tmp",
                "root",
                "var/lib/cloudflare-warp",
            ):
                (ROOT / name).mkdir(parents=True, exist_ok=True)
            from warp_control import configure_protocol

            configure_protocol(ROOT, self.protocol_preference, self.organization)
            (ROOT / "tmp").chmod(0o1777)
            for name, minor in (("null", 3), ("zero", 5), ("random", 8), ("urandom", 9)):
                path = ROOT / "dev" / name
                if not path.exists():
                    os.mknod(path, stat.S_IFCHR | 0o666, os.makedev(1, minor))
                    path.chmod(0o666)
            tun = ROOT / "dev/net/tun"
            if not tun.exists():
                os.mknod(tun, stat.S_IFCHR | 0o600, os.makedev(10, 200))
            command(["ip", "netns", "add", NS])
            command(["ip", "link", "add", HOST, "type", "veth", "peer", "name", PEER])
            command(["ip", "link", "set", PEER, "netns", NS])
            command(["ip", "addr", "add", "10.254.239.1/30", "dev", HOST])
            command(["ip", "link", "set", HOST, "up"])
            command(["sysctl", "-w", f"net.ipv4.conf.{HOST}.rp_filter=0"], check=False)
            net(["ip", "link", "set", "lo", "up"])
            net(["ip", "addr", "add", "10.254.239.2/30", "dev", PEER])
            net(["ip", "link", "set", PEER, "up"])
            net(["ip", "route", "add", "default", "via", "10.254.239.1"])
            net(["sysctl", "-w", "net.ipv4.ip_forward=1"])
            net(["sysctl", "-w", "net.ipv4.conf.all.rp_filter=0"])
            net(["sysctl", "-w", "net.ipv4.conf.rp-client.rp_filter=0"])
            command(["nft", "-f", "-"], data=control_nat(wan))
            fw4_install([])
            self.control_wan = wan
            self.last_control_check = time.monotonic()
            if self.dns_preferences is None:
                resolver = bootstrap_resolver(wan, net)
            else:
                resolver, self.warp_dns = select_resolver(wan, net, self.dns_preferences)
            atomic(NETNS_CONFIG, resolver, 0o644)
            atomic(ROOT / "etc/resolv.conf", resolver, 0o644)
            self.bootstrap_resolv_active = True
            if not os.path.ismount(ROOT / "proc"):
                command(["mount", "-t", "proc", "proc", str(ROOT / "proc")])
            # Regenerate machine id only on a fresh installation, not a migration.
            net(["chroot", str(ROOT), "dbus-uuidgen", "--ensure=/etc/machine-id"])
            for path in (ROOT / "run/dbus/pid", ROOT / "run/dbus/system_bus_socket"):
                path.unlink(missing_ok=True)
            (ROOT / "run/dbus").mkdir(parents=True, exist_ok=True)
            net(["chroot", str(ROOT), "dbus-daemon", "--system", "--fork", "--nopidfile"])
            # No shared host systemd, D-Bus socket, resolv.conf or credentials.
            with open(RUN / "client.log", "ab") as log:
                self.client_process = subprocess.Popen(
                    ["ip", "netns", "exec", NS, "chroot", str(ROOT), "/usr/bin/warp-svc"],
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                    start_new_session=True,
                    env={**os.environ, "RUST_LOG": "warn"},
                )
                self.client_pid = self.client_process.pid
            time.sleep(2)
            if self.client_process.poll() is not None:
                raise RuntimeError("WARP 进程在启动期间退出")
        except Exception:
            self.stop()
            raise

    def ensure_control_firewall(self):
        if not self.owned:
            return
        now = time.monotonic()
        if self.last_control_check and now - self.last_control_check < 12:
            return
        self.last_control_check = now
        try:
            routes = json.loads(
                command(["ip", "-j", "-4", "route", "get", "1.1.1.1"], timeout=3).stdout
            )
            if not isinstance(routes, list) or not routes or not isinstance(routes[0], dict):
                return "failed"
            wan = routes[0].get("dev", "")
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", wan) or wan in (
                "lo",
                "rp-host",
                "rp-backup",
                "CloudflareWARP",
                "warp_test",
            ):
                return "failed"
            listing = command(
                ["nft", "-a", "list", "chain", "inet", "fw4", "forward"], timeout=3
            ).stdout
            current = command(
                ["nft", "list", "table", "inet", "routepilot_control"], check=False, timeout=3
            )
            changes = control_repairs(wan, listing, current.stdout if not current.returncode else None)
            if changes:
                command(["nft", "-f", "-"], data=changes, timeout=3)
            self.control_wan = wan
            return "repaired" if changes else "ok"
        except (OSError, RuntimeError, ValueError, IndexError, KeyError, TypeError, subprocess.TimeoutExpired):
            return "failed"

    def tunnel_colo(self, runtime_id, connected_since):
        session = (runtime_id, connected_since)
        now = time.monotonic()
        if session != self.colo_session or now - self.colo_checked >= 30:
            self.colo = read_tunnel_colo(cli)
            self.colo_checked = now
            self.colo_session = session
        return self.colo

    def optimize(self):
        if self.client_pid and time.monotonic() - self.protocol_checked >= 12:
            from warp_control import UnrecognizedProtocol, parse_settings

            self.protocol_checked = time.monotonic()
            try:
                settings = parse_settings(cli("settings").stdout)
                effective = settings["protocol"]
            except UnrecognizedProtocol:
                self.protocol_warning = "客户端有效协议无法识别，当前版本可能不受支持"
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
                # Optional telemetry must not destroy a connected data plane.
                self.protocol_warning = "协议查询暂不可用；当前连接保留，协议显示为上次确认值"
            else:
                self.protocol = effective
                self.protocol_managed = settings["managed"]
                self.protocol_observed_at = time.time()
                self.protocol_warning = ""
                if self.protocol_preference != "auto" and effective != self.protocol_preference:
                    raise ValueError("客户端有效协议已改变；未把其他协议误报为所选协议")
        if (
            self.protocol != "MASQUE"
            or not self.client_pid
            or time.monotonic() - self.last_buffer_check < 5
        ):
            return
        self.last_buffer_check = time.monotonic()
        try:
            # Never target an unrelated process if the child has exited.
            if os.readlink("/proc/%d/exe" % self.client_pid) != str(ROOT / "usr/bin/warp-svc"):
                return
            tune(self.client_pid)
        except (OSError, ValueError):
            pass  # Older kernels may not provide pidfd_getfd; keep the tunnel usable.

    def connect(self, vnet, *, deadline=None, checkpoint=None, keep_selection=False, retry=None):
        def bounded_timeout(default):
            if checkpoint:
                checkpoint()
            if deadline is None:
                return default
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("线路连接测试超时")
            return min(default, remaining)

        def tunnel_cli(*args, **options):
            def invoke():
                if deadline is not None:
                    options["timeout"] = bounded_timeout(options.get("timeout", 5))
                elif checkpoint:
                    checkpoint()
                return cli(*args, **options)
            if args and args[0] == "connect":
                from line_executor import dispatch
                check = checkpoint or getattr(self, "connect_check", None)
                if check:
                    options.setdefault("timeout", 5)
                def connect_now():
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError("线路连接测试超时")
                        options["timeout"] = min(remaining, options.get("timeout", 5))
                    return cli(*args, **options)
                return dispatch(check, connect_now)
            return invoke()

        def request_connect():
            if retry is None:
                # Endpoint transactions and one-off comparisons own their deadlines.
                tunnel_cli("connect")
            elif not retry.disconnected(tunnel_cli):
                retry.state = TunnelStatus.DISCONNECTED.value
                raise TunnelPending(TunnelStatus.DISCONNECTED, connect_sent=bool(retry.attempts))

        current = tunnel_cli("vnet", "--no-paginate", check=False).stdout
        selected = parse_selected_network(current)
        if selected != vnet:
            if keep_selection:
                raise ValueError(EXIT_SELECTION_MISMATCH)
            try:
                directory = parse_directory(current)
            except InvalidDirectory:
                raise UnknownTunnelStatus() from None
            if vnet not in {item["id"] for item in directory.networks}:
                raise ValueError("所选出口已不在账户目录中；未切换到其他出口")
        state = read_status(tunnel_cli)
        if state is TunnelStatus.UNKNOWN and selected != vnet:
            raise UnknownTunnelStatus()
        from warp_control import (
            ProtocolMismatch,
            UnrecognizedProtocol,
            ensure_protocol,
            parse_settings,
        )
        from public_errors import ControlError

        try:
            effective = ensure_protocol(self.protocol_preference, tunnel_cli)
        except UnrecognizedProtocol:
            raise UnknownTunnelStatus() from None
        except (ControlError, OSError, RuntimeError, subprocess.TimeoutExpired):
            if state is TunnelStatus.UNKNOWN:
                raise UnknownTunnelStatus() from None
            raise
        self.protocol = effective["protocol"]
        self.protocol_managed = effective["managed"]
        self.protocol_observed_at = time.time()
        self.protocol_warning = ""
        self.protocol_checked = time.monotonic()
        if state is not TunnelStatus.UNKNOWN:
            if selected != vnet:
                tunnel_cli("vnet", vnet)
                state = read_status(tunnel_cli)
            if state is TunnelStatus.UNKNOWN:
                raise UnknownTunnelStatus()
            connect_sent = state is TunnelStatus.DISCONNECTED
            initial_state = None if state is TunnelStatus.CONNECTED else state
            if connect_sent:
                request_connect()
            for _ in range(20):
                state = read_status(tunnel_cli)
                if state is TunnelStatus.CONNECTED:
                    break
                if state is TunnelStatus.UNKNOWN:
                    raise UnknownTunnelStatus()
                if initial_state is None:
                    initial_state = state
                if state is TunnelStatus.DISCONNECTED and (
                    not connect_sent or (retry is not None and time.monotonic() >= retry.next_at)
                ):
                    request_connect()
                    connect_sent = True
                time.sleep(bounded_timeout(1))
            else:
                if retry is not None:
                    retry.state = state.value
                raise TunnelPending(initial_state, connect_sent=connect_sent)
            try:
                effective = parse_settings(tunnel_cli("settings").stdout)
                self.protocol = effective["protocol"]
                self.protocol_managed = effective["managed"]
            except UnrecognizedProtocol:
                raise UnknownTunnelStatus() from None
            if self.protocol_preference != "auto" and self.protocol != self.protocol_preference:
                raise ProtocolMismatch("有效协议与选择不一致，未应用新的设备分流")
        if deadline is None:
            self.optimize()
        options = {"timeout": bounded_timeout(3)} if deadline is not None else {}
        if "CloudflareWARP" not in net(["ip", "-o", "link", "show"], **options).stdout:
            if state is TunnelStatus.UNKNOWN:
                raise UnknownTunnelStatus()
            raise RuntimeError("隧道接口尚未就绪")
        # Host curl inside the namespace uses a tunnel-safe resolver while preserving explicit private fallbacks.
        self.sync_tunnel_resolv()
        return state

    def prepare_ipv6(self, *, gated=False):
        # Only a separately closed IPv6 guard permits local preparation
        # before the tunnel has a usable IPv6 address. probe_ipv6 rechecks it.
        if not gated and not warp_has_ipv6(net):
            raise RuntimeError("WARP 尚无可用 IPv6 隧道地址，IPv6 保持阻断")
        ensure_ipv6_namespace(command, net)
        self.ipv6_enabled = True

    def probe_ipv6(self, expected, *, timeout=5):
        if not self.ipv6_enabled or not warp_has_ipv6(net):
            raise RuntimeError("IPv6 隧道接口未就绪，未放行 IPv6")
        result = net([
            "curl", "-q", "--noproxy", "*", "--interface", "if!CloudflareWARP", "-6",
            "-fsS", "--connect-timeout", str(min(3, timeout)), "--max-time", str(timeout),
            "https://www.cloudflare.com/cdn-cgi/trace",
        ], timeout=timeout + 1)
        fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        observed = ipaddress.IPv6Address(fields.get("ip", ""))
        allowed = {str(ipaddress.IPv6Address(value)) for value in expected}
        if not observed.is_global or str(observed) not in allowed:
            raise ValueError("实际 IPv6 出口不属于所选服务器，IPv6 保持阻断")
        return str(observed)

    def check_ipv6(self, *, deadline=None):
        if not self.ipv6_enabled:
            raise RuntimeError("IPv6 专用转发尚未启用")
        verify_ipv6_namespace(net, deadline=deadline)

    def forward(self, devices):
        ipv6 = any(d.get("ipv6_mode") == "proxy" and d["mode"] != "direct" for d in devices)
        if ipv6 and not self.ipv6_enabled:
            self.prepare_ipv6()
        ips = [d["ip"] for d in devices if d["mode"] != "direct"]
        # Guard every forwarded phone/DNS packet against accidental plain-WAN fallback,
        # drop invalid conntrack packets that skip NAT (preventing Martian drops on TUN),
        # and reset mid-stream orphaned TCP packets so clients immediately reconnect cleanly.
        sources = ", ".join(ips + ["10.254.239.1"])
        text = """table inet routepilot_forward {
 chain guard { type filter hook forward priority -5; policy accept;
  ct state invalid drop
  iifname "rp-client" meta l4proto tcp ct state new tcp flags & (syn | rst) != syn reject with tcp reset
  iifname "rp-client" ip saddr { %s } oifname != "CloudflareWARP" reject
 }
 chain namespace_nat { type nat hook postrouting priority 99; policy accept;
  ip saddr { %s } oifname "CloudflareWARP" masquerade
 }
}
""" % (sources, sources)
        if ipv6:
            text = ipv6_namespace_rules(text)
        exists = (
            net(["nft", "list", "table", "inet", "routepilot_forward"], check=False).returncode == 0
        )
        net(
            ["nft", "-f", "-"],
            data=("delete table inet routepilot_forward\n" if exists else "") + text,
        )
        fw4_install(devices)

    def probe(self, *, strict=False, timeout=None):
        connect_timeout = min(5, timeout) if timeout is not None else 5
        args = [
            "curl",
            "-4",
            "-fsS",
            "--connect-timeout",
            str(connect_timeout),
            "--max-time",
            str(timeout if timeout is not None else 10),
        ]
        if strict:
            args[1:1] = ["-q", "--noproxy", "*", "--interface", "if!CloudflareWARP"]
        options = {"timeout": timeout} if timeout is not None else {}
        attempts = 1 if (strict or timeout is not None) else 2
        for attempt in range(attempts):
            try:
                result = net(
                    args + ["https://www.cloudflare.com/cdn-cgi/trace"],
                    check=False,
                    **options,
                )
            except (RuntimeError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
                if attempt + 1 >= attempts:
                    raise
            else:
                code = getattr(result, "returncode", 0)
                if code:
                    if strict and code == 6:
                        from probe_budget import Deferred
                        raise Deferred("出口核验域名解析失败，等待独立证据")
                    if code not in RETRYABLE_PROBE_CODES or attempt + 1 >= attempts:
                        raise RuntimeError("ip 检查失败；请查看本机管理员诊断")
                else:
                    fields = dict(
                        line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
                    )
                    ip = fields.get("ip", "")
                    if ip or attempt + 1 >= attempts:
                        return ip
            time.sleep(0.5)
        return ""

    def stop(self):
        if not self.owned and not (RUN / "masque-owner.json").exists():
            return
        for pid in command(["ip", "netns", "pids", NS], check=False).stdout.split():
            if pid.isdigit():
                try:
                    os.kill(int(pid), signal.SIGTERM)
                except ProcessLookupError:
                    pass
        time.sleep(1)
        for pid in command(["ip", "netns", "pids", NS], check=False).stdout.split():
            if pid.isdigit():
                try:
                    os.kill(int(pid), signal.SIGKILL)
                except ProcessLookupError:
                    pass
        if self.client_process is not None:
            # Also stop our child if it is no longer listed in the namespace.
            self.client_process.kill()
        fw4_remove()
        command(["nft", "delete", "table", "inet", "routepilot_control"], check=False)
        command(["ip", "link", "del", HOST], check=False)
        command(["ip", "netns", "del", NS], check=False)
        if os.path.ismount(ROOT / "proc"):
            command(["umount", str(ROOT / "proc")], check=False)
        NETNS_CONFIG.unlink(missing_ok=True)
        try:
            NETNS_CONFIG.parent.rmdir()
        except OSError:
            pass
        if self.client_process is not None:
            self.client_process.wait(timeout=2)
            self.client_process = None
            self.client_pid = None
        (RUN / "masque-owner.json").unlink(missing_ok=True)
        self.owned = False
        self.bootstrap_resolv_active = False
        self.ipv6_enabled = False
        release_plane(self)
