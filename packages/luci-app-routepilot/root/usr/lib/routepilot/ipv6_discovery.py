"""Observe an existing WARP exit without changing routing or saving approvals."""

import ipaddress
import json
import math
import subprocess
import time

from masque_config import selected_exit, ipv6_proxy_expected, resolve_exit
from mplane import cli, net
from public_errors import ControlError
from runtime import RUN, read_config
from warp_cli import TunnelStatus, parse_selected_network, read_status

CONTEXT = ("runtime_id", "generation", "applied_nonce", "exit", "backend", "endpoint_generation")
REMOTE_FIELD = "imok_probe_remote_ip="
PROBE_URL = "https://www.cloudflare.com/cdn-cgi/trace"
CHANGED = "检测期间线路或设置已变化，请稍后重新读取 IPv6。"
BINDING_FAILED = "尚不能核验当前服务器的 IPv6 路由；请核对 Cloudflare 只读权限后重试。"


class DiscoveryError(ControlError):
    """Only locally authored, non-sensitive messages may reach the UI."""


class Budget:
    def __init__(self):
        self.deadline = time.monotonic() + 20

    def remaining(self, maximum):
        value = min(maximum, self.deadline - time.monotonic())
        if value <= 0:
            raise DiscoveryError("IPv6 自动读取超时，请稍后重试；设置未更改。")
        return value


def _public_address(value, version):
    if not isinstance(value, str) or len(value) > 80 or "%" in value:
        raise ValueError("invalid address")
    address = ipaddress.ip_address(value)
    if address.version != version or not address.is_global or address.is_multicast or address.is_reserved or getattr(address, "ipv4_mapped", None):
        raise ValueError("invalid public address")
    return str(address)


def _status():
    text = (RUN / "status.json").read_text()
    if len(text.encode()) > 65536:
        raise DiscoveryError("当前线路状态无法核验，请等待线路就绪后重试。")
    status = json.loads(text)
    timestamp = status.get("time") if isinstance(status, dict) else None
    if (type(timestamp) not in (int, float) or not math.isfinite(timestamp)
            or not 0 <= time.time() - timestamp < 15
            or status.get("state") != "running" or status.get("backend") != "masque"
            or any(not isinstance(status.get(key), str) or len(status[key]) > 256 for key in CONTEXT)
            or any(not status[key] for key in ("runtime_id", "generation", "applied_nonce", "exit"))):
        raise DiscoveryError("请先确认所选 WARP 主线路正在运行，再自动读取 IPv6。")
    _public_address(status.get("exit_ip"), 4)
    return status


def _saved(budget):
    main = read_config(timeout=budget.remaining(3))["main"]
    if main.get("backend", "masque") != "masque" or main.get("enabled") != "1":
        raise DiscoveryError("自动读取 IPv6 仅支持当前正在使用的 WARP 主线路。")
    return dict(vnet=resolve_exit(main), nonce=main.get("apply_nonce", ""),
                selected=selected_exit(main), expected=ipv6_proxy_expected(main))


def _client(vnet, budget):
    def bounded_cli(*args, **kwargs):
        return cli(*args, timeout=budget.remaining(2), **kwargs)
    if read_status(bounded_cli) is not TunnelStatus.CONNECTED:
        raise DiscoveryError("WARP 连接状态尚未确认；未切换或重连任何出口。")
    selected = parse_selected_network(bounded_cli("vnet", "--no-paginate").stdout)
    if selected != vnet:
        raise DiscoveryError("WARP 当前出口与已保存出口不同；请先核对线路后重试。")


def _probe(version, budget):
    timeout = budget.remaining(5)
    limit = max(0.001, timeout - 0.1)
    args = [
        "curl", "-q", "--noproxy", "*", "--interface", "if!CloudflareWARP", "-" + str(version),
        "-fsS", "--proto", "=https", "--connect-timeout", str(min(2.5, limit)),
        "--max-time", str(limit), "--max-filesize", "4096", "--write-out",
        "\n" + REMOTE_FIELD + "%{remote_ip}\n", PROBE_URL,
    ]
    try:
        result = net(args, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise DiscoveryError(f"当前 WARP 隧道的 IPv{version} 出口探测超时，请稍后重试。") from None
    if result.returncode or len(result.stdout.encode()) > 4352:
        raise DiscoveryError(f"当前 WARP 隧道的 IPv{version} 出口探测失败，未取得可核验的公网地址。")
    fields = {}
    for line in result.stdout.splitlines():
        if not line:
            continue
        key, separator, value = line.partition("=")
        if not separator or key in fields:
            raise DiscoveryError("出口检测结果无法核验，请稍后重试。")
        fields[key] = value
    try:
        address = _public_address(fields.get("ip"), version)
        remote = _public_address(fields.get(REMOTE_FIELD[:-1]), version)
    except ValueError:
        raise DiscoveryError("出口检测未返回匹配地址族的公网地址，请稍后重试。") from None
    return dict(ip=address, target=remote, warp=fields.get("warp", ""))


def discover():
    """No LAN requirement, capture preparation, reconnect, or persistent writes."""
    import ipv6_route_proof

    budget = Budget()
    before = _status()
    saved = _saved(budget)
    if before["applied_nonce"] != saved["nonce"] or before["exit"] != saved["selected"]:
        raise DiscoveryError(CHANGED)
    _client(saved["vnet"], budget)
    binding = None
    if not saved["expected"]:
        try:
            binding = ipv6_route_proof.read_binding(saved["vnet"], deadline=budget.deadline)
        except ControlError as error:
            raise DiscoveryError(str(error)) from None
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
            raise DiscoveryError(BINDING_FAILED) from None
    ipv4 = _probe(4, budget)
    if ipv4["ip"] != _public_address(before["exit_ip"], 4):
        raise DiscoveryError("实际 IPv4 出口与当前线路不同；未采用本次 IPv6 检测结果。")
    ipv6 = _probe(6, budget)
    verification = "known_address" if ipv6["ip"] in saved["expected"] else "cloudflare_route"
    if verification == "cloudflare_route":
        # The trace flag supplements account route and connector identity proof.
        if ipv6["warp"] != "off":
            raise DiscoveryError(BINDING_FAILED)
        try:
            if binding is None:
                # Approved addresses avoid API latency. A newly observed address
                # must instead repeat BOTH probes inside its proof bracket.
                binding = ipv6_route_proof.read_binding(saved["vnet"], deadline=budget.deadline)
                repeated4, repeated6 = _probe(4, budget), _probe(6, budget)
                if repeated4["ip"] != ipv4["ip"] or repeated6["ip"] != ipv6["ip"] or repeated6["warp"] != "off":
                    raise DiscoveryError(CHANGED)
                ipv4, ipv6 = repeated4, repeated6
            targets = [ipv4["target"], ipv6["target"]]
            ipv6_route_proof.validate_binding(binding, ipv4["ip"], targets, ipv6=ipv6["ip"])
            after_binding = ipv6_route_proof.read_binding(saved["vnet"], deadline=budget.deadline)
            ipv6_route_proof.validate_binding(after_binding, ipv4["ip"], targets, ipv6=ipv6["ip"])
        except ControlError as error:
            raise DiscoveryError(str(error)) from None
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
            raise DiscoveryError(BINDING_FAILED) from None
        if after_binding != binding:
            raise DiscoveryError(CHANGED)
    _client(saved["vnet"], budget)
    after_saved = _saved(budget)
    after = _status()
    budget.remaining(1)
    if (after_saved != saved or any(before[key] != after[key] for key in CONTEXT)
            or after["exit_ip"] != before["exit_ip"]):
        raise DiscoveryError(CHANGED)
    return dict(ok=True, state="verified", vnet=saved["vnet"], ip=ipv6["ip"], ipv4=ipv4["ip"],
                verification=verification, time=time.time(),
                message="已自动读取并核验当前服务器的公网 IPv6；仅填入草稿，尚未保存或启用。",
                **{key: after[key] for key in CONTEXT if key != "exit"})


def main(argv):
    try:
        if argv:
            raise DiscoveryError("IPv6 自动读取不接受参数；设置未更改。")
        value = discover()
    except DiscoveryError as error:
        value = dict(ok=False, state="unverified", message=str(error))
    except Exception:
        value = dict(ok=False, state="unverified", message="IPv6 自动读取暂不可用，请稍后重试；设置未更改。")
    print(json.dumps(value, ensure_ascii=False))
