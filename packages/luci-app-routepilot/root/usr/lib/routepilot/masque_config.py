"""Compile device-only native routing around one official MASQUE client."""

import ipaddress
import json
import re
import uuid
from compiler import read_rules, PRIVATE4, DOMAIN, MAC, ID
from egress_guard import DIRECT_MARK, PROXY_MARK, policy_protected
from rules_overrides import merge, normalize

MAX_DEVICE_POLICIES = 8
POLICY_LIMIT_MESSAGE = "最多同时启用 8 条设备策略，请先停用其他策略。"


def exceeds_device_limit(cfg):
    return cfg["main"].get("scope", "devices") == "devices" and sum(
        p.get("enabled") == "1" for p in cfg["policies"]
    ) > MAX_DEVICE_POLICIES


MARK = PROXY_MARK
TABLE = 51990
PRIORITY = 1790
LEGACY_PRIORITY = 11790
PRIVATE6 = ("::/128", "::1/128", "fc00::/7", "fe80::/10", "ff00::/8")


class EmptyChinaRules(ValueError):
    """The selected mode has no effective China IPv4 rules."""


SUBSCRIPTION_DOMAIN = re.compile(
    r"^(?=.{1,253}$)(?:_[a-z0-9-]{1,62}\.)*(?:[a-z0-9](?:[a-z0-9_-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"
)


def normalize_domains(text):
    if len(text.encode()) > 4 * 1024 * 1024:
        raise ValueError("域名名单超过 4 MB")
    result, ignored = [], 0
    for raw in text.splitlines():
        value = raw.split("#", 1)[0].strip().lower()
        if not value:
            continue
        if value.startswith(("regexp:", "keyword:", "include:")):
            # Never evaluate network-supplied regular expressions or substring wildcards.
            ignored += 1
            continue
        value = re.sub(r"(?::@!?[a-z0-9_-]+)+$", "", value).strip()
        prefix = "full:" if value.startswith("full:") else ""
        value = value.removeprefix("full:").removeprefix("domain:").rstrip(".")
        if not SUBSCRIPTION_DOMAIN.fullmatch(value):
            raise ValueError("域名规则格式错误：仅支持普通域名、domain: 与 full:")
        result.append(prefix + value)
        if len(result) > 200000:
            raise ValueError("域名规则超过 20 万条")
    if not result:
        raise ValueError("域名规则为空")
    return "\n".join(sorted(set(result))) + "\n", ignored


def domain_file(directory, name):
    from pathlib import Path

    path = Path(directory) / name
    if not path.exists():
        return []
    return normalize_domains(path.read_text())[0].splitlines()


def values(main, key, ip=False):
    raw = main.get(key, [])
    raw = re.split(r"[,\s]+", raw.strip()) if isinstance(raw, str) else raw
    if not isinstance(raw, list) or len(raw) > 2000:
        raise ValueError("自定义规则格式或数量不正确")
    result = []
    for value in raw:
        if not value:
            continue
        if ip:
            net = ipaddress.ip_network(value, strict=False)
            if net.version != 4:
                raise ValueError("当前仅支持 IPv4 规则")
            result.append(str(net))
        else:
            value = value.lower().rstrip(".")
            if not DOMAIN.fullmatch(value) or "." not in value:
                raise ValueError("请输入普通域名，不含网址前缀或通配符")
            result.append(value)
    return sorted(set(result))


def selected_lans(main):
    raw = main.get("lan_interfaces", [main.get("lan_interface", "br-lan")])
    if isinstance(raw, str):
        raw = raw.split()
    if not isinstance(raw, list) or not 1 <= len(raw) <= 8 or len(set(raw)) != len(raw):
        raise ValueError("请选择 1–8 个不同 LAN 接口")
    if any(not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", v) for v in raw):
        raise ValueError("LAN 接口名称无效")
    return raw


def live_lan_networks(selected, interfaces):
    choices = {item["name"]: item for item in interfaces if item["up"]}
    if any(name not in choices for name in selected):
        raise ValueError("所选 LAN 接口缺失、未启用或无唯一有效私网网段，请重新选择")
    return [{"interface": name, "network": choices[name]["network"]} for name in selected]


def resolve_lan_networks(interfaces, networks):
    """Use the same subnet and overlap rules before saving and during compilation."""
    resolved = []
    if not isinstance(networks, list) or len(networks) != len(interfaces):
        raise ValueError("所选 LAN 接口尚未全部检测到网段")
    for index, item in enumerate(networks):
        if item.get("interface") != interfaces[index]:
            raise ValueError("LAN 接口与网段不匹配")
        try:
            network = ipaddress.IPv4Network(item.get("network", ""), strict=True)
        except ValueError:
            raise ValueError("尚未检测到 LAN 网段") from None
        if (
            not 16 <= network.prefixlen <= 30
            or not any(
                network.subnet_of(ipaddress.ip_network(n))
                for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
            )
            or network.overlaps(ipaddress.ip_network("10.254.239.0/30"))
        ):
            raise ValueError("LAN 网段不受支持或与隧道网段重叠")
        if any(network.overlaps(n) for _, n in resolved):
            raise ValueError("所选 LAN 网段重叠，未应用新策略")
        resolved.append((item["interface"], network))
    return resolved


def device_lan(ip, networks):
    try:
        address = ipaddress.IPv4Address(ip)
    except ValueError:
        raise ValueError("设备 IPv4 无效，请在「设备」重新选择在线设备或填写正确地址") from None
    matches = [iface for iface, subnet in networks if address in subnet]
    if len(matches) != 1:
        raise ValueError("设备 IPv4 不属于所选 LAN 网段，请在「设备」重新选择在线设备")
    return matches[0]


def selected_exit(main):
    """Old installations can omit exit. An explicit empty selection stays invalid."""
    return main.get("exit", "seoul")


def expected_exit(main):
    selected = selected_exit(main)
    return main.get("expected_" + selected, "") if selected else ""


def resolve_exit(main):
    """Preserve all legacy mappings; new selections store the actual UUID."""
    selected = selected_exit(main)
    raw = main.get("vnet_" + selected, "") if selected in ("default", "seoul", "usa") else selected
    try:
        return str(uuid.UUID(raw))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("出口网络 ID 无效，请读取账户出口并明确选择；未回退到默认出口") from None


def normalize_ipv6_proxy_exits(raw):
    """Validate explicit administrator approvals, never infer them from names."""

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("IPv6 出口配置包含重复网络")
            result[key] = value
        return result

    if isinstance(raw, str):
        if len(raw.encode()) > 16384:
            raise ValueError("IPv6 出口配置过大")
        try:
            raw = json.loads(raw, object_pairs_hook=unique_object)
        except (ValueError, TypeError):
            raise ValueError("IPv6 出口配置必须是有效 JSON 对象") from None
    if not isinstance(raw, dict) or len(raw) > 8:
        raise ValueError("IPv6 出口配置最多支持 8 个网络")
    result, count = {}, 0
    for key, values in raw.items():
        try:
            canonical = str(uuid.UUID(key)) if isinstance(key, str) else ""
        except (ValueError, TypeError, AttributeError):
            raise ValueError("IPv6 出口网络 ID 无效") from None
        if not canonical or key.lower() != canonical or canonical in result:
            raise ValueError("IPv6 出口网络 ID 必须是唯一的标准 UUID")
        if not isinstance(values, list) or not values:
            raise ValueError("IPv6 出口必须配置预期公网 IPv6 地址")
        addresses = []
        for value in values:
            try:
                address = (
                    ipaddress.IPv6Address(value)
                    if isinstance(value, str) and "%" not in value
                    else None
                )
            except (ValueError, TypeError, AttributeError):
                address = None
            if (
                address is None
                or not address.is_global
                or address.is_multicast
                or address.is_reserved
                or address.ipv4_mapped
            ):
                raise ValueError("IPv6 出口预期地址必须是公网 IPv6 地址")
            canonical_address = str(address)
            if canonical_address in addresses:
                raise ValueError("IPv6 出口预期地址不能重复")
            addresses.append(canonical_address)
            count += 1
            if count > 32:
                raise ValueError("IPv6 出口配置最多支持 32 个地址")
        result[canonical] = addresses
    return result


def ipv6_proxy_expected(main, vnet=None):
    approved = normalize_ipv6_proxy_exits(main.get("ipv6_proxy_exits", {}))
    if main.get("backend", "masque") != "masque":
        return []
    selected = resolve_exit(main) if vnet is None else vnet
    return list(approved.get(selected, []))


def mss_clamp(ruleset, backend, mss):
    if "  chain tunnel_mss {" in ruleset:
        return ruleset
    interface = "rp-backup" if backend == "worker" else "rp-host"
    rewrite = (
        f"tcp flags & syn == syn tcp option maxseg size > {mss} tcp option maxseg size set {mss}"
    )
    ipv6 = ""
    if backend == "masque" and "  chain device_route6 {" in ruleset:
        mss6 = max(536, mss - 20)
        rewrite6 = (
            f"tcp flags & syn == syn tcp option maxseg size > {mss6} "
            f"tcp option maxseg size set {mss6}"
        )
        ipv6 = (
            f'    meta nfproto ipv6 meta mark & 0xff000000 == 0x5a000000 oifname "{interface}" {rewrite6}\n'
            f'    meta nfproto ipv6 iifname "{interface}" {rewrite6}\n'
        )
    chain = (
        "  chain tunnel_mss { type filter hook forward priority -10; policy accept;\n"
        f'    meta nfproto ipv4 meta mark & 0xff000000 == 0x5a000000 oifname "{interface}" {rewrite}\n'
        f'    meta nfproto ipv4 iifname "{interface}" {rewrite}\n'
        + ipv6
        + "  }\n"
    )
    return ruleset.replace("table inet routepilot {\n", "table inet routepilot {\n" + chain, 1)


def compile_config(cfg, directory, waiting=()):
    main = cfg["main"]
    from warp_control import preference

    preference(main.get("warp_protocol", "auto"))
    backend = main.get("backend", "masque")
    if backend not in ("masque", "worker"):
        raise ValueError("线路类型无效")
    exit_name = "worker" if backend == "worker" else selected_exit(main)
    vnet = "" if backend == "worker" else resolve_exit(main)
    ipv6_expected = ipv6_proxy_expected(main, vnet)
    ipv6_proxy_warning = ""
    interfaces = selected_lans(main)
    lan = interfaces[0]
    dns = {}
    for key, default in (("dns_foreign", "1.1.1.1"), ("dns_domestic", "223.5.5.5")):
        address = ipaddress.IPv4Address(main.get(key, default))
        if not address.is_global:
            raise ValueError("DNS 必须是公网 IPv4 地址，避免解析循环")
        dns[key] = str(address)
    transport = main.get("dns_transport", "tcp")
    if transport not in ("tcp", "udp"):
        raise ValueError("DNS 传输方式无效")
    custom = {
        key: values(main, key, key.endswith("_ips"))
        for key in (
            "custom_direct_domains",
            "custom_proxy_domains",
            "custom_direct_ips",
            "custom_proxy_ips",
        )
    }
    scope = main.get("scope", "devices")
    if scope not in ("devices", "lan"):
        raise ValueError("接管范围无效")
    default_ipv6 = main.get("ipv6_mode", "block")
    if default_ipv6 not in ("block", "direct", "proxy"):
        raise ValueError("IPv6 处理方式无效")
    policies = [p for p in cfg["policies"] if p.get("enabled") == "1"]
    networks = main.get("lan_networks")
    resolved = []
    if scope == "lan" or networks is not None:
        if networks is None:
            networks = [{"interface": lan, "network": main.get("lan_network", "")}]
        resolved = resolve_lan_networks(interfaces, networks)
    if scope == "lan":
        policies = [
            dict(
                id="lan" if i == 0 else "lan" + str(i),
                enabled="1",
                ip=str(network),
                lan_interface=iface,
                mode=main.get("lan_mode", "bypass_cn"),
                scope="lan",
            )
            for i, (iface, network) in enumerate(resolved)
        ]
    if scope == "devices" and len(policies) > MAX_DEVICE_POLICIES:
        raise ValueError(POLICY_LIMIT_MESSAGE)
    if not policies:
        raise ValueError("请启用 1–8 台设备的策略")
    china = read_rules(directory, "china.txt", "cidr")
    china_domains = domain_file(directory, "china_domains.txt")
    personal = None
    if "rule_overrides" in cfg:
        personal = normalize(cfg["rule_overrides"])
        china = merge(china, "china", personal)
        china_domains = merge(china_domains, "china_domains", personal)
    domain_rules = {}
    devices, dns_policies, sets, capture, ipv6, ipv6_dns, redirect = (
        [],
        [],
        [],
        [],
        [],
        [],
        [],
    )
    ips, macs = set(), set()
    capture6 = []
    private = "{ " + ", ".join(PRIVATE4) + " }"

    def rule(match, condition, proxy, protected):
        target = MARK if proxy else DIRECT_MARK if protected else None
        verdict = (
            f"counter meta mark set (meta mark & 0x00ffffff) | {target:#010x} return"
            if target
            else "return"
        )
        return "    " + match + " " + condition + " " + verdict

    for index, policy in enumerate(policies):
        ident = str(policy.get("id", ""))
        mac = str(policy.get("mac", "")).lower()
        whole_lan = policy.get("scope") == "lan"
        protected = not whole_lan and policy_protected(policy)
        ip = (
            str(ipaddress.IPv4Network(policy["ip"]))
            if whole_lan
            else str(ipaddress.IPv4Address(policy.get("ip", "")))
        )
        if (
            not ID.fullmatch(ident)
            or len(ident) > 32
            or (not whole_lan and (not MAC.fullmatch(mac) or int(mac[:2], 16) & 1))
        ):
            raise ValueError("设备标识或 MAC 不正确")
        if not whole_lan and not any(
            ipaddress.ip_address(ip) in ipaddress.ip_network(n)
            for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
        ):
            raise ValueError("设备必须使用局域网 IPv4 地址")
        if ip in ips or (not whole_lan and mac in macs):
            raise ValueError("同一设备只能启用一条策略")
        ips.add(ip)
        macs.add(mac)
        mode = policy.get("mode", "bypass_cn")
        if mode not in ("direct", "global", "bypass_cn", "gfw", "whitelist"):
            raise ValueError("分流模式无效")
        if whole_lan:
            lan = policy["lan_interface"]
        elif resolved:
            lan = device_lan(ip, resolved)
        ipv6_choice = policy.get("ipv6_mode", "inherit")
        if ipv6_choice not in ("inherit", "block", "direct", "proxy"):
            raise ValueError("设备 IPv6 处理方式无效")
        requested_ipv6 = default_ipv6 if ipv6_choice == "inherit" else ipv6_choice
        effective_ipv6 = "block" if protected and requested_ipv6 != "proxy" else requested_ipv6
        if effective_ipv6 == "proxy" and not ipv6_expected:
            effective_ipv6 = "block"
            if mode != "direct":
                ipv6_proxy_warning = (
                    "当前备用线路不支持 IPv6 代理，已安全阻断 IPv6。"
                    if backend == "worker"
                    else "当前出口未配置经过验证的 IPv6 出口地址，已安全阻断 IPv6。"
                )
        if not whole_lan and ident in waiting:
            continue  # Preserve validation of saved rows without installing a route for an unverified address.
        port = 12100 + index
        devices.append(
            {
                "id": ident,
                "mac": mac,
                "ip": ip,
                "mode": mode,
                "scope": "lan" if whole_lan else "device",
                "lan_interface": lan,
                "ipv6_mode": effective_ipv6 if mode != "direct" else "unmanaged",
                "dns_port": port,
            }
        )
        if mode == "direct":
            continue
        if mode == "bypass_cn" and not china:
            raise EmptyChinaRules("国内直连模式需要有效的中国 IP 规则")
        if mode in ("gfw", "whitelist") and mode not in domain_rules:
            entries = domain_file(directory, mode + ".txt")
            if personal is not None:
                entries = merge(entries, mode, personal)
            if not entries:
                raise ValueError("所选域名分流模式需要先更新相应规则")
            domain_rules[mode] = entries
        direct_set, proxy_set, mode_set = ("rpd_" + ident, "rpp_" + ident, "rpg_" + ident)
        for name in (direct_set, proxy_set, mode_set):
            sets.append("  set %s { type ipv4_addr; flags timeout; timeout 1h; }" % name)
        match = (
            ('iifname "%s" ip saddr %s' % (lan, ip))
            if whole_lan
            else ('iifname "%s" ether saddr %s ip saddr %s' % (lan, mac, ip))
        )
        redirect.append(
            "    %s meta l4proto { tcp, udp } th dport 53 counter redirect to :%d" % (match, port)
        )
        match6 = (
            'iifname "%s" meta nfproto ipv6' % lan
            if whole_lan
            else 'iifname "%s" ether saddr %s meta nfproto ipv6' % (lan, mac)
        )
        if effective_ipv6 == "proxy":
            redirect.append(
                "    %s meta l4proto { tcp, udp } th dport 53 counter redirect to :%d" % (match6, port)
            )
            capture6.extend(
                [
                    "    " + match6 + " fib daddr type local return",
                    "    " + match6 + " ip6 daddr { " + ", ".join(PRIVATE6) + " } return",
                    rule(match6, "", True, protected),
                ]
            )
        else:
            ipv6_dns.append("    %s meta l4proto { tcp, udp } th dport 53 reject" % match6)
        capture.append(rule(match, "ip daddr " + private, False, protected))
        if whole_lan and main.get("bypass_clients", "1") == "1":
            # The desktop client lists and selects virtual networks outside its tunnel.
            capture.append(rule(
                match, "ip daddr { 162.159.137.105, 162.159.138.105 } tcp dport 443", False, False
            ))
            capture.append(
                rule(
                    match,
                    "ip daddr { 162.159.192.0/24, 162.159.193.0/24, 162.159.197.0/24 }",
                    False,
                    False,
                )
            )
        for field, condition in (
            ("custom_direct_ips", "ip daddr"),
            ("custom_proxy_ips", "ip daddr"),
        ):
            if custom[field]:
                capture.append(
                    rule(
                        match,
                        condition + " { " + ", ".join(custom[field]) + " }",
                        "proxy" in field,
                        protected,
                    )
                )
        capture.append(rule(match, "ip daddr @" + direct_set, False, protected))
        capture.append(rule(match, "ip daddr @" + proxy_set, True, protected))
        if mode == "bypass_cn":
            capture.append(rule(match, "ip daddr @china4", False, protected))
        elif mode in ("gfw", "whitelist"):
            capture.append(rule(match, "ip daddr @" + mode_set, mode == "gfw", protected))
        capture.append(rule(match, "", mode != "gfw", protected))
        if effective_ipv6 == "block":
            ipv6.append(
                (
                    '    iifname "%s" meta nfproto ipv6 reject with icmpv6 type admin-prohibited'
                    % lan
                )
                if whole_lan
                else (
                    '    iifname "%s" ether saddr %s meta nfproto ipv6 reject with icmpv6 type admin-prohibited'
                    % (lan, mac)
                )
            )
        dns_policies.append(
            dict(
                port=port,
                label=lan if whole_lan else str(policy.get("name") or ident)[:64],
                mark=MARK,
                mode=mode,
                ip=ip,
                mac=mac,
                block_aaaa=effective_ipv6 == "block",
                ipv6_proxy=effective_ipv6 == "proxy",
                guarded_global=protected and mode == "global",
                proxy_set=proxy_set,
                direct_set=direct_set,
                mode_set=mode_set,
                mode_domains=domain_rules.get(mode, []),
                china_domains=china_domains,
                custom_direct_domains=custom["custom_direct_domains"],
                custom_proxy_domains=custom["custom_proxy_domains"],
            )
        )
    china_set = "  set china4 { type ipv4_addr; flags interval; auto-merge;"
    if china:
        china_set += " elements = { " + ", ".join(china) + " };"
    china_set += " }"
    nft = "\n".join(
        [
            "table inet routepilot {",
            china_set,
            *sets,
            "  chain dns_redirect { type nat hook prerouting priority -110; policy accept;",
            *redirect,
            "  }",
            "  chain device_route { type filter hook prerouting priority -90; policy accept;",
            *capture,
            "  }",
            *(
                [
                    "  chain device_route6 { type filter hook prerouting priority -90; policy accept;",
                    *capture6,
                    "  }",
                ]
                if capture6
                else []
            ),
            "  chain ipv6_guard { type filter hook forward priority -10; policy accept;",
            *ipv6,
            "  }",
            "  chain dns_guard { type filter hook input priority -10; policy accept;",
            '    iifname "lo" accept',
            *ipv6_dns,
            "    meta l4proto { tcp, udp } th dport 12100-12107 ct status dnat accept",
            "    meta l4proto { tcp, udp } th dport 12100-12107 reject",
            "  }",
            "}",
            "",
        ]
    )
    return dict(
        nft=nft,
        devices=devices,
        vnet=vnet,
        exit=exit_name,
        scope=scope,
        ipv6_proxy=bool(capture6),
        ipv6_proxy_expected=list(ipv6_expected) if capture6 else [],
        ipv6_proxy_warning=ipv6_proxy_warning,
        dns=dict(
            **dns,
            transport=transport,
            cache=main.get("dns_cache", "1") == "1",
            block_aaaa=True,
            china_domains=china_domains,
            custom_direct_domains=custom["custom_direct_domains"],
            custom_proxy_domains=custom["custom_proxy_domains"],
            domain_rules=domain_rules,
            policies=dns_policies,
        ),
    )
