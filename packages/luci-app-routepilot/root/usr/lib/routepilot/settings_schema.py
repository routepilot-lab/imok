"""Offline checks shared by migration, operator preview and saved configuration."""

import ipaddress
import re
from public_errors import ControlError

MODES = ["direct", "bypass_cn", "global", "whitelist", "gfw"]
BOOL = ["0", "1"]
ENUMS = {
    "main": {
        "scope": ["lan", "devices"],
        "ipv6_mode": ["block", "direct", "proxy"],
        "lan_mode": MODES,
        "dns_transport": ["tcp", "udp"],
        "backend": ["masque", "worker"],
        **{
            k: BOOL
            for k in (
                "enabled",
                "preparing",
                "warp_memory_recovery",
                "warp_daily_rebuild",
                "bypass_clients",
                "dns_cache",
            )
        },
    },
    "policy": {
        "mode": MODES,
        "enabled": BOOL,
        "egress_guard": ["inherit", "0", "1"],
        "ipv6_mode": ["inherit", "block", "direct", "proxy"],
    },
}
LISTS = (
    "custom_direct_domains",
    "custom_proxy_domains",
    "custom_direct_ips",
    "custom_proxy_ips",
    "lan_interfaces",
    "warp_dns_custom",
)


def validate_row(kind, row):
    from masque_config import selected_lans, values, normalize_ipv6_proxy_exits
    from warp_control import preference
    from warp_bootstrap_dns import preferences
    from egress_guard import valid_mac

    for key, value in row.items():
        choices = ENUMS[kind].get(key)
        if choices and value not in choices:
            raise ControlError("设置选项无效，请核对 " + key)
        if not isinstance(value, str) and key not in LISTS:
            raise ControlError("设置字段类型无效，请核对 " + key)
    if kind == "policy":
        if row.get("mac") and not valid_mac(row["mac"].lower()):
            raise ControlError("设备 MAC 地址无效")
        if row.get("ip"):
            try:
                ip = ipaddress.IPv4Address(row["ip"])
            except ValueError:
                raise ControlError("设备 IPv4 地址无效") from None
            if not any(
                ip in ipaddress.ip_network(n)
                for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
            ):
                raise ControlError("设备必须使用局域网 IPv4 地址")
        return
    preference(row.get("warp_protocol", "auto"))
    preferences(row)
    selected_lans(row)
    if row.get("ipv6_proxy_exits"):
        normalize_ipv6_proxy_exits(row["ipv6_proxy_exits"])
    for key in LISTS[:4]:
        values(row, key, key.endswith("_ips"))
    for key in ("dns_domestic", "dns_foreign"):
        if key in row and not ipaddress.IPv4Address(row[key]).is_global:
            raise ControlError("DNS 必须是公网 IPv4 地址，避免解析循环")
    hours = row.get("update_hours", "168")
    if not re.fullmatch(r"[0-9]{1,3}", hours) or not 1 <= int(hours) <= 720:
        raise ControlError("规则更新间隔应为 1 至 720 小时")


def validate_devices(main, policies, *, activating=False, previous_count=0):
    """Check the final set under the writer lock, without probing the network.

    Offline setup can be incomplete. Allow an over-limit legacy list to shrink
    progressively, but never activate it or introduce duplicate active selectors.
    """
    from masque_config import MAX_DEVICE_POLICIES, POLICY_LIMIT_MESSAGE
    from compiler import ID

    if main.get("scope", "devices") == "lan":
        return
    active = [p for p in policies if p.get("enabled") == "1"]
    running = activating or main.get("enabled") == "1"
    if len(active) > MAX_DEVICE_POLICIES and (running or len(active) >= previous_count):
        raise ControlError(POLICY_LIMIT_MESSAGE)
    if running and not any(p.get("mode") != "direct" for p in active):
        raise ControlError("请在「设备」启用至少一条代理策略")
    ips, macs = set(), set()
    for row in active:
        ident = row.get("id", "")
        validate_row(
            "policy", {k: row[k] for k in ENUMS["policy"].keys() | {"ip", "mac"} if k in row}
        )
        ip = row.get("ip", "")
        mac = row.get("mac", "").lower()
        if running and (not ip or not mac or not ID.fullmatch(ident) or len(ident) > 32):
            raise ControlError("启用的设备策略需包含有效的设备标识、MAC 和 IPv4 地址")
        if (ip and ip in ips) or (mac and mac in macs):
            raise ControlError("同一设备只能启用一条策略，请核对 MAC 和 IPv4 地址")
        ips.add(ip)
        macs.add(mac)


def validate_live_scope(main, policies, discover):
    """Validate the final, active configuration against local interface state."""
    from masque_config import device_lan, live_lan_networks, resolve_lan_networks, selected_lans

    try:
        interfaces = discover()
    except Exception:
        raise ControlError("暂时无法读取 LAN 网段，请检查接口后重试") from None
    try:
        selected = selected_lans(main)
        networks = resolve_lan_networks(selected, live_lan_networks(selected, interfaces))
        if main.get("scope", "devices") == "devices":
            for row in policies:
                if row.get("enabled") == "1":
                    device_lan(row.get("ip", ""), networks)
    except ValueError as error:
        raise ControlError(str(error)) from None


def conflicts(main):
    """Explain overlapping direct/proxy domain policies without using a resolver."""
    from masque_config import values

    direct = set(values(main, "custom_direct_domains"))
    proxy = set(values(main, "custom_proxy_domains"))
    result = set()
    for name in direct | proxy:
        parts = name.split(".")
        other = proxy if name in direct else direct
        if any(".".join(parts[i:]) in other for i in range(len(parts))):
            result.add(name)
    return sorted(result)
