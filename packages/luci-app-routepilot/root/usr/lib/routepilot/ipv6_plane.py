"""Owned IPv6 forwarding and an independent fail-closed lease for proxy devices."""

import ipaddress
import json
import re
import time
from pathlib import Path

from runtime import RUN, atomic, command

NETWORK = ipaddress.IPv6Network("fd5a:72:7063::/126")
HOST_ADDRESS = "fd5a:72:7063::1"
PEER_ADDRESS = "fd5a:72:7063::2"
HOST = "rp-host"
PEER = "rp-client"
TUN = "CloudflareWARP"
TABLE = 51990
RETURN_TABLE = 51991
RETURN_PRIORITY = 1789
GUARD_TABLE = "routepilot_ipv6_guard"
LEASE_SECONDS = 12
MARK = 0x5A000000
MARK_MASK = 0xFF000000
OWNER = RUN / "ipv6-guard-owner.json"
PRIVATE = "{ ::/128, ::1/128, fc00::/7, fe80::/10, ff00::/8 }"
IFACE = re.compile(r"[A-Za-z0-9_.-]{1,15}")
MAC = re.compile(r"[0-9a-f]{2}(?::[0-9a-f]{2}){5}")


def proxy_selectors(cfg, *, partial=False):
    main = cfg["main"]
    if main.get("enabled") != "1":
        return ()
    scope = main.get("scope", "devices")
    default = main.get("ipv6_mode", "block")
    requested = default == "proxy" or any(
        policy.get("enabled") == "1" and policy.get("mode") != "direct" and policy.get("ipv6_mode") == "proxy"
        for policy in cfg.get("policies", ())
    )
    if not requested:
        return ()
    interfaces = main.get("lan_interfaces", [main.get("lan_interface", "br-lan")])
    interfaces = interfaces.split() if isinstance(interfaces, str) else interfaces
    valid = isinstance(interfaces, list) and 1 <= len(interfaces) <= 8 and all(
        isinstance(name, str) and IFACE.fullmatch(name) for name in interfaces
    )
    if not valid:
        raise ValueError("IPv6 代理的 LAN 接口无效")
    if scope == "lan" and main.get("lan_mode", "bypass_cn") == "direct":
        return ()
    if scope == "lan":
        return tuple(f'iifname "{name}"' for name in sorted(set(interfaces))) if default == "proxy" else ()
    if scope != "devices":
        raise ValueError("IPv6 代理接管范围无效")
    selectors, invalid = set(), False
    for policy in cfg.get("policies", ()):
        if policy.get("enabled") != "1" or policy.get("mode") == "direct":
            continue
        choice = policy.get("ipv6_mode", "inherit")
        effective = default if choice == "inherit" else choice
        if effective != "proxy":
            continue
        mac = str(policy.get("mac", "")).lower()
        if not MAC.fullmatch(mac) or int(mac[:2], 16) & 1:
            invalid = True
            continue
        # The same MAC may move between the explicitly selected LAN interfaces.
        for name in interfaces:
            selectors.add(f'iifname "{name}" ether saddr {mac}')
    if invalid and not partial:
        raise ValueError("IPv6 代理需要有效的设备 MAC 地址")
    return tuple(sorted(selectors))


def guard_rules(selectors):
    mark = f"meta mark & {MARK_MASK:#010x}"
    return "\n".join([
        f"table inet {GUARD_TABLE} {{",
        f" set ready {{ type mark; flags timeout; timeout {LEASE_SECONDS}s; }}",
        " chain reset_marks { type filter hook prerouting priority -91; policy accept;",
        *(f"  {selector} meta nfproto ipv6 {mark} == {MARK:#010x} meta mark set (meta mark & 0x00ffffff)" for selector in selectors),
        " }",
        " chain forward_guard { type filter hook forward priority -16; policy accept;",
        *(f"  {selector} meta nfproto ipv6 jump proxy_forward" for selector in selectors),
        " }",
        " chain proxy_forward {",
        "  fib daddr type local return",
        f"  ip6 daddr {PRIVATE} return",
        f'  {mark} == {MARK:#010x} {mark} @ready oifname "{HOST}" return',
        "  counter drop",
        " }",
        " chain input_guard { type filter hook input priority -16; policy accept;",
        *(f"  {selector} meta nfproto ipv6 meta l4proto {{ tcp, udp }} th dport {{ 53, 12100-12107 }} jump proxy_dns" for selector in selectors),
        " }",
        " chain proxy_dns {",
        f"  th dport 12100-12107 ct status dnat meta mark set (meta mark & 0x00ffffff) | {MARK:#010x} {mark} @ready return",
        "  counter drop",
        " }",
        "}", "",
    ])


class IPv6Guard:
    """Persist the closed gate independently of capture/TUN and IPv4 protection."""

    def __init__(self):
        self.selectors = ()
        self.state = "off"
        self.renewed_at = 0.0

    @property
    def active(self):
        return bool(self.selectors)

    def _present(self):
        result = command(["nft", "list", "table", "inet", GUARD_TABLE], check=False)
        return result.returncode == 0

    def configure(self, cfg):
        try:
            selected = proxy_selectors(cfg)
        except ValueError:
            selected = proxy_selectors(cfg, partial=True)
            if selected:
                self._install(selected)
            self.state = "blocking" if selected else "off"
            raise
        if not selected and not self.selectors and not OWNER.exists():
            return  # No new commands on legacy IPv4-only installations.
        if selected:
            if selected != self.selectors or not self._present():
                self._install(selected)
        else:
            if self._present():
                command(["nft", "delete", "table", "inet", GUARD_TABLE])
            OWNER.unlink(missing_ok=True)
            self.selectors, self.state = (), "off"

    def _install(self, selectors):
        exists = self._present()
        text = (f"delete table inet {GUARD_TABLE}\n" if exists else "") + guard_rules(selectors)
        self.block()
        command(["nft", "-c", "-f", "-"], data=text)
        atomic(OWNER, json.dumps({"selectors": list(selectors)}), 0o600)
        command(["nft", "-f", "-"], data=text)
        self.selectors, self.state = tuple(selectors), "blocking"

    def block(self):
        if self.active and self.state == "ready":
            command(["nft", "-f", "-"], data=f"flush set inet {GUARD_TABLE} ready\n")
            self.state = "blocking"

    def renewal_deadline(self):
        return self.renewed_at + LEASE_SECONDS - 0.5 if self.state == "ready" else float("inf")

    def allow(self, *, deadline=None):
        if not self.active:
            return
        def options():
            if deadline is None:
                return {}
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                raise TimeoutError("IPv6 防泄漏续期预算已用尽")
            return {"timeout": timeout}
        # Offloaded traffic can skip the forwarding gate, so never renew blindly.
        from egress_guard import BOOT_LINK, offload_active
        if not BOOT_LINK.is_symlink() or BOOT_LINK.resolve() != Path("/etc/init.d/routepilot-egress-guard"):
            self.block()
            raise ValueError("IPv6 代理的早期防泄漏入口未启用")
        if offload_active(**options()):
            self.block()
            raise ValueError("IPv6 代理需要关闭软、硬件流量卸载，防止绕过代理")
        started = time.monotonic()
        command(["nft", "-f", "-"], data=(
            f"flush set inet {GUARD_TABLE} ready\n"
            f"add element inet {GUARD_TABLE} ready {{ {MARK:#010x} }}\n"
        ), **options())
        self.renewed_at, self.state = started, "ready"


def ensure_namespace(host_command, net):
    """Add only owned ULA/link routes; the WARP outer transport remains IPv4."""
    routes = json.loads(host_command(["ip", "-j", "-6", "route", "show", "table", "main"]).stdout)
    for route in routes:
        dst = route.get("dst", "default")
        if dst == "default":
            continue
        network = ipaddress.ip_network(dst, strict=False)
        if network.prefixlen and network.overlaps(NETWORK) and route.get("dev") != HOST:
            raise ValueError("IPv6 专用隧道网段与现有路由重叠")
    addresses = json.loads(host_command(["ip", "-j", "-6", "addr", "show"]).stdout)
    for interface in addresses:
        for address in interface.get("addr_info", ()):
            if ipaddress.IPv6Address(address["local"]) in NETWORK and interface.get("ifname") != HOST:
                raise ValueError("IPv6 专用隧道地址已被其他接口使用")
    if host_command(["sysctl", "-n", "net.ipv6.conf.all.forwarding"]).stdout.strip() != "1":
        raise ValueError("路由器尚未启用 IPv6 转发，请先配置 LAN IPv6")
    host_command(["ip", "-6", "address", "replace", HOST_ADDRESS + "/126", "dev", HOST, "nodad"])
    net(["ip", "-6", "address", "replace", PEER_ADDRESS + "/126", "dev", PEER, "nodad"])
    net(["sysctl", "-w", "net.ipv6.conf.all.forwarding=1"])
    # Reverse-NAT client replies must return to the host, not follow WARP's default.
    listing = net(["ip", "-6", "rule", "show"]).stdout
    expected = f"from all iif {TUN} lookup {RETURN_TABLE}"
    at_priority = [line.partition(":")[2].strip() for line in listing.splitlines()
                   if line.partition(":")[0].strip() == str(RETURN_PRIORITY)]
    if at_priority and at_priority != [expected]:
        raise ValueError("IPv6 专用返回路由优先级被占用")
    table = net(["ip", "-6", "route", "show", "table", str(RETURN_TABLE)], check=False)
    existing = table.stdout.strip().splitlines()
    prefix = ["default", "via", HOST_ADDRESS, "dev", PEER]
    if existing and not all(line.split()[:len(prefix)] == prefix for line in existing):
        raise ValueError("IPv6 专用返回路由表被占用")
    net(["ip", "-6", "route", "replace", *prefix, "table", str(RETURN_TABLE)])
    if not at_priority:
        net(["ip", "-6", "rule", "add", "pref", str(RETURN_PRIORITY), "iif", TUN, "lookup", str(RETURN_TABLE)])


def namespace_rules(ipv4_rules):
    """Extend the existing namespace table atomically, without rewriting IPv4."""
    ipv6 = f'''\n chain ipv6_guard {{ type filter hook forward priority -6; policy accept;
  iifname "{PEER}" meta nfproto ipv6 oifname != "{TUN}" reject with icmpv6 type admin-prohibited
  iifname "{TUN}" meta nfproto ipv6 oifname "{PEER}" ct state != {{ established, related }} drop
 }}
 chain ipv6_nat {{ type nat hook postrouting priority 99; policy accept;
  iifname "{PEER}" meta nfproto ipv6 oifname "{TUN}" masquerade
 }}\n'''
    end = ipv4_rules.rfind("}")
    return ipv4_rules[:end] + ipv6 + ipv4_rules[end:]


def _forwarding_rules_verified(data):
    """Compare nft semantics; its printer elides implied IPv6 match clauses."""
    records = data.get("nftables", ())
    table = "routepilot_forward"
    hooks = {"ipv6_guard": ("filter", "forward", -6), "ipv6_nat": ("nat", "postrouting", 99)}

    def signature(rule):
        expressions = rule.get("expr", ())
        if not expressions or not isinstance(expressions[-1], dict):
            return None
        matches = set()
        for expression in expressions[:-1]:
            if not isinstance(expression, dict) or set(expression) != {"match"}:
                return None
            match = expression["match"]
            left, right = match.get("left", {}), match.get("right")
            if not isinstance(left, dict) or len(left) != 1:
                return None
            source = next(iter(left))
            if source not in ("meta", "ct") or not isinstance(left[source], dict) or set(left[source]) != {"key"}:
                return None
            if isinstance(right, dict) and set(right) == {"set"}:
                values = right["set"]
                if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
                    return None
                right = tuple(sorted(values))
            if not isinstance(right, (str, tuple)):
                return None
            matches.add((source, left[source]["key"], match.get("op"), right))
        last = expressions[-1]
        if set(last) == {"reject"} and isinstance(last["reject"], dict):
            verdict = ("reject", last["reject"].get("type"), last["reject"].get("expr"))
        elif len(last) == 1 and next(iter(last)) in ("drop", "masquerade") and next(iter(last.values())) is None:
            verdict = (next(iter(last)),)
        else:
            return None
        return frozenset(matches), verdict

    ipv6 = ("meta", "nfproto", "==", "ipv6")
    outgoing = frozenset({("meta", "iifname", "==", PEER), ("meta", "oifname", "!=", TUN)})
    returning = frozenset({ipv6, ("meta", "iifname", "==", TUN), ("meta", "oifname", "==", PEER),
                           ("ct", "state", "!=", ("established", "related"))})
    nat = frozenset({ipv6, ("meta", "iifname", "==", PEER), ("meta", "oifname", "==", TUN)})
    expected = {
        "ipv6_guard": [
            {(outgoing, ("reject", "icmpv6", "admin-prohibited")),
             (outgoing | {ipv6}, ("reject", "icmpv6", "admin-prohibited"))},
            {(returning, ("drop",))},
        ],
        "ipv6_nat": [{(nat, ("masquerade",))}],
    }
    for name, (kind, hook, priority) in hooks.items():
        chains = [record["chain"] for record in records if "chain" in record and record["chain"].get("name") == name]
        if len(chains) != 1 or any(chains[0].get(key) != value for key, value in (
            ("family", "inet"), ("table", table), ("type", kind), ("hook", hook), ("prio", priority), ("policy", "accept")
        )):
            return False
        rules = [record["rule"] for record in records if "rule" in record and record["rule"].get("chain") == name]
        if len(rules) != len(expected[name]):
            return False
        for rule, allowed in zip(rules, expected[name]):
            if rule.get("family") != "inet" or rule.get("table") != table or signature(rule) not in allowed:
                return False
    return True


def verify_namespace(net, *, deadline=None):
    """A TUN-local curl does not prove the forwarded client return/NAT path."""
    def read(args):
        timeout = 3 if deadline is None else min(3, deadline - time.monotonic())
        if timeout <= 0:
            raise TimeoutError("IPv6 专用转发检查预算已用尽")
        return net(args, timeout=timeout).stdout
    expected = f"from all iif {TUN} lookup {RETURN_TABLE}"
    listing = read(["ip", "-6", "rule", "show"])
    owned = [line.partition(":")[2].strip() for line in listing.splitlines()
             if line.partition(":")[0].strip() == str(RETURN_PRIORITY)]
    if owned != [expected]:
        raise RuntimeError("IPv6 专用返回规则尚未就绪")
    routes = read(["ip", "-6", "route", "show", "table", str(RETURN_TABLE)]).strip().splitlines()
    prefix = ["default", "via", HOST_ADDRESS, "dev", PEER]
    if len(routes) != 1 or routes[0].split()[:len(prefix)] != prefix:
        raise RuntimeError("IPv6 专用返回路由尚未就绪")
    try:
        verified = _forwarding_rules_verified(json.loads(read(["nft", "-j", "list", "table", "inet", "routepilot_forward"])))
    except (ValueError, TypeError, KeyError, AttributeError):
        verified = False
    if not verified:
        raise RuntimeError("IPv6 专用转发或地址转换尚未就绪")


def warp_has_ipv6(net):
    addresses = json.loads(net(["ip", "-j", "-6", "address", "show", "dev", TUN], timeout=3).stdout)
    return any(
        address.get("scope") == "global" and ipaddress.IPv6Address(address["local"]).is_global
        and not address.get("tentative") and not address.get("dadfailed")
        for interface in addresses for address in interface.get("addr_info", ())
    )


def usable_lan_address(address):
    if not isinstance(address, dict) or address.get("scope") != "global":
        return False
    try:
        ip = ipaddress.IPv6Address(address.get("local"))
    except (ValueError, TypeError):
        return False
    flags = address.get("flags", ())
    return isinstance(flags, (list, tuple)) and not (
        ip.is_link_local or ip.is_loopback or ip.is_unspecified or ip.is_multicast
        or any(address.get(flag) or flag in flags for flag in ("tentative", "dadfailed", "deprecated"))
    )


def require_lan_ipv6(main, execute=command):
    """Read-only prerequisite check. Never change WAN/LAN/RA/DHCP settings."""
    interfaces = main.get("lan_interfaces", [main.get("lan_interface", "br-lan")])
    interfaces = interfaces.split() if isinstance(interfaces, str) else interfaces
    for name in interfaces:
        if not isinstance(name, str) or not IFACE.fullmatch(name):
            raise ValueError("IPv6 代理的 LAN 接口无效")
        rows = json.loads(execute(["ip", "-j", "-6", "address", "show", "dev", name]).stdout)
        if not any(usable_lan_address(a) for row in rows for a in row.get("addr_info", ())):
            raise ValueError("LAN 接口 %s 尚无可用 IPv6 地址；请先核对现有 LAN IPv6，本插件未修改 WAN、LAN、RA 或 DHCP" % name)
    if execute(["sysctl", "-n", "net.ipv6.conf.all.forwarding"]).stdout.strip() != "1":
        raise ValueError("路由器尚未启用 IPv6 转发；本插件未修改 WAN/LAN 设置")


def clear_selected_conntrack(devices, execute, net):
    """Forget only observed IPv6 neighbors of selected devices; no global flush."""
    selected = [device for device in devices if device.get("ipv6_mode") == "proxy" and device.get("mode") != "direct"]
    if not selected:
        return
    rows = json.loads(execute(["ip", "-j", "-6", "neigh", "show"]).stdout)
    addresses = set()
    for row in rows:
        if not any(row.get("dev") == device["lan_interface"] and (device.get("scope") == "lan" or row.get("lladdr", "").lower() == device["mac"]) for device in selected):
            continue
        value = ipaddress.IPv6Address(row["dst"])
        if not value.is_multicast and not value.is_unspecified:
            addresses.add(str(value))
    for address in sorted(addresses):
        args = ["conntrack", "-D", "-f", "ipv6", "-s", address]
        execute(args, check=False)
        net(args, check=False)
