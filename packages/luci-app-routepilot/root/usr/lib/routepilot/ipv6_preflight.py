"""Bounded read-only checks; never enables IPv6 or edits network settings."""

from ipv6_plane import usable_lan_address
import json
from pathlib import Path

from runtime import command, read_config


def inspect_environment():
    checks = []

    def check(identifier, label, action, success, failure):
        try:
            passed = bool(action())
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            passed = False
        checks.append(dict(id=identifier, label=label, ok=passed,
                           message=success if passed else failure))

    try:
        cfg = read_config(timeout=3)
        main = cfg["main"]
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        return dict(ok=False, state="unavailable", message="无法读取 imOK 设置；本次未更改任何配置。", checks=[])

    from masque_config import ipv6_proxy_expected
    from egress_guard import offload_active

    check("exit", "当前出口 IPv6", lambda: main.get("backend", "masque") == "masque"
          and bool(ipv6_proxy_expected(main)),
          "已填写当前出口允许的公网 IPv6，实际出口仍需连接后核验。",
          "请在 imOK 中选择双栈出口并填写该服务器的公网 IPv6。")
    check("forwarding", "系统 IPv6 转发", lambda: Path(
        "/proc/sys/net/ipv6/conf/all/forwarding").read_text().strip() == "1",
        "系统 IPv6 转发已启用。", "系统 IPv6 转发未启用；检查操作不会修改系统设置。")

    def lan_ready():
        interfaces = main.get("lan_interfaces", [main.get("lan_interface", "br-lan")])
        if isinstance(interfaces, str):
            interfaces = interfaces.split()
        if not isinstance(interfaces, list) or not 1 <= len(interfaces) <= 8:
            return False
        result = json.loads(command(["ip", "-j", "-6", "address", "show"], timeout=3).stdout)
        ready = {row.get("ifname") for row in result if any(
            usable_lan_address(item)
            for item in row.get("addr_info", ())
        )}
        return all(name in ready for name in interfaces)

    check("lan", "所选 LAN 的 IPv6", lan_ready,
          "所选 LAN 已有非链路本地 IPv6；还需在实际设备上验证地址和默认路由。",
          "所选 LAN 尚无可用 IPv6 地址，设备暂时无法发起公网 IPv6；imOK 未更改 LAN 设置。")

    def no_offload():
        raw = command(["uci", "-q", "show", "firewall.@defaults[0]"], timeout=3).stdout
        options = {key.rsplit(".", 1)[-1]: value.strip("'\"").lower()
                   for key, value in (line.split("=", 1) for line in raw.splitlines() if "=" in line)}
        return any(line.endswith("=defaults") for line in raw.splitlines()) and not any(
            options.get(key) in ("1", "true", "on", "yes", "enabled")
            for key in ("flow_offloading", "flow_offloading_hw")
        ) and not offload_active(timeout=3)

    check("offload", "流量卸载", no_offload,
          "未发现会绕过代理保护的流量卸载。", "无法确认流量卸载已关闭，IPv6 代理将保持阻断。")
    rules = ('table inet routepilot_ipv6_preflight { chain check_nat { '
             'type nat hook postrouting priority 99; policy accept; '
             'meta nfproto ipv6 oifname "rp-host" masquerade; } }\n')
    check("nat66", "IPv6 转发能力", lambda: command(
        ["nft", "-c", "-f", "-"], data=rules, check=False, timeout=3).returncode == 0,
        "内核接受 IPv6 NAT 规则；此检查没有安装规则。",
        "内核未通过 IPv6 NAT 规则检查，暂不能启用 IPv6 代理。")
    ok = all(row["ok"] for row in checks)
    return dict(ok=ok, state="ready" if ok else "needs_setup", checks=checks,
                message=("IPv6 基础检查通过；保存启用后仍须验证 Cloudflare 路由和实际设备出口。"
                         if ok else "IPv6 基础检查尚未通过。" + " ".join(
                             row["message"] for row in checks if not row["ok"])))


def main(argv):
    if argv:
        raise SystemExit("只支持无参数的 IPv6 环境检查")
    # Return one bounded, non-sensitive response; never expose raw command errors.
    try:
        proof = inspect_environment()
    except Exception:
        proof = dict(ok=False, state="unavailable", message="IPv6 环境检查暂不可用；本次未更改任何配置。", checks=[])
    print(json.dumps(proof, ensure_ascii=False))
