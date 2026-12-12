"""Private, GET-only Cloudflare routing evidence for IPv6 exit discovery.

This proves an administrator's current routing configuration, not host NIC
inventory or cryptographic server identity. Never project the binding to LuCI.
"""

import hashlib
import ipaddress
import json
import math
import os
import re
import select
import subprocess
import time
import uuid
from urllib.parse import urlencode

from cloud_worker import load_settings
from public_errors import ControlError

API = "https://api.cloudflare.com/client/v4"
MAX_BODY = 2 * 1024 * 1024
PAGE_SIZE = 50
MAX_PAGES = 8
REQUEST_SECONDS = 8
READ_SCOPE = "自动读取 IPv6 需要本账户的 Cloudflare Tunnel Read 读取权限，请在账户配置中核对 API 令牌"
API_ERROR = "无法确认 Cloudflare 路由，请稍后重试；本次未登记 IPv6 出口"


def _remaining(deadline):
    if isinstance(deadline, bool) or not isinstance(deadline, (int, float)):
        raise ControlError("IPv6 出口读取时间预算无效")
    if not math.isfinite(deadline):
        raise ControlError("IPv6 出口读取时间预算无效")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ControlError("IPv6 出口读取超时，请稍后重试")
    return remaining


def _uuid(value):
    try:
        canonical = str(uuid.UUID(value)) if isinstance(value, str) else ""
    except (ValueError, TypeError, AttributeError):
        canonical = ""
    if not canonical or value.lower() != canonical:
        raise ControlError(API_ERROR)
    return canonical


def _credentials():
    try:
        cfg = load_settings()
    except (OSError, ValueError, TypeError, KeyError):
        raise ControlError("请先在账户配置中私密保存 Cloudflare API 令牌和账户 ID") from None
    if (
        not isinstance(cfg, dict)
        or not isinstance(cfg.get("token"), str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{20,256}", cfg["token"])
        or not isinstance(cfg.get("account_id"), str)
        or not re.fullmatch(r"[a-fA-F0-9]{32}", cfg["account_id"])
    ):
        raise ControlError("请先在账户配置中私密保存 Cloudflare API 令牌和账户 ID")
    return {"token": cfg["token"], "account_id": cfg["account_id"].lower()}


def _curl(url, token, *, deadline):
    """Bound time and streamed bytes independently of curl/HTTP length headers."""
    timeout = min(REQUEST_SECONDS, _remaining(deadline))
    request_deadline = min(deadline, time.monotonic() + timeout)
    args = [
        "curl", "-q", "--silent", "--show-error", "--noproxy", "*", "--proxy", "",
        "--proto", "=https", "--proto-redir", "=https", "--max-redirs", "0",
        "--request", "GET", "--header", "@-", "--connect-timeout", str(min(3, timeout)),
        "--max-time", str(timeout), "--max-filesize", str(MAX_BODY),
        "--write-out", "\n%{http_code}", "--url", url,
    ]
    proc = None
    try:
        proc = subprocess.Popen(
            args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )
        proc.stdin.write(("Authorization: Bearer " + token + "\nAccept: application/json\n").encode())
        proc.stdin.close()
        chunks, size = [], 0
        while True:
            remaining = _remaining(request_deadline)
            if not select.select([proc.stdout], [], [], min(remaining, 0.25))[0]:
                continue
            chunk = os.read(proc.stdout.fileno(), min(65536, MAX_BODY + 5 - size))
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_BODY + 4:
                raise ControlError("Cloudflare 路由响应过大，本次未登记 IPv6 出口")
            chunks.append(chunk)
        if proc.wait(timeout=_remaining(request_deadline)):
            raise ControlError(API_ERROR)
        body, separator, status = b"".join(chunks).rpartition(b"\n")
        if not separator or len(body) > MAX_BODY or not re.fullmatch(rb"[0-9]{3}", status):
            raise ControlError(API_ERROR)
        return int(status), body
    except ControlError:
        raise
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise ControlError(API_ERROR) from None
    finally:
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    pass
            for stream in (proc.stdin, proc.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass


def _get(cfg, suffix, query=None, *, deadline):
    account = cfg["account_id"]
    if not re.fullmatch(
        r"(?:teamnet/routes|cfd_tunnel/[a-f0-9-]{36}(?:/connections)?)", suffix
    ):
        raise ControlError(API_ERROR)
    url = API + "/accounts/" + account + "/" + suffix
    if query:
        url += "?" + urlencode(query)
    status, body = _curl(url, cfg["token"], deadline=deadline)
    if status in (401, 403):
        raise ControlError(READ_SCOPE)
    if status != 200:
        raise ControlError(API_ERROR)
    try:
        result = json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ControlError(API_ERROR) from None
    if not isinstance(result, dict) or result.get("success") is not True:
        raise ControlError(API_ERROR)
    return result


def _integer(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _routes(cfg, vnet, *, deadline):
    rows, total = [], None
    for page in range(1, MAX_PAGES + 1):
        response = _get(
            cfg, "teamnet/routes",
            {"virtual_network_id": vnet, "is_deleted": "false", "page": page, "per_page": PAGE_SIZE},
            deadline=deadline,
        )
        batch, info = response.get("result"), response.get("result_info")
        if not isinstance(batch, list) or not isinstance(info, dict):
            raise ControlError(API_ERROR)
        if any(not _integer(info.get(key)) for key in ("page", "per_page", "count", "total_count")):
            raise ControlError(API_ERROR)
        if total is None:
            total = info["total_count"]
        expected = min(PAGE_SIZE, max(0, total - (page - 1) * PAGE_SIZE))
        if (
            total > MAX_PAGES * PAGE_SIZE or info["total_count"] != total
            or info["page"] != page or info["per_page"] != PAGE_SIZE
            or info["count"] != len(batch) or len(batch) != expected
        ):
            raise ControlError("Cloudflare 路由分页未能完整确认，本次未登记 IPv6 出口")
        rows.extend(batch)
        if len(rows) == total:
            return _canonical_routes(rows, vnet)
    raise ControlError(API_ERROR)


def _canonical_routes(rows, vnet):
    result, ids, networks = [], set(), set()
    for row in rows:
        if not isinstance(row, dict) or _uuid(row.get("virtual_network_id")) != vnet:
            raise ControlError(API_ERROR)
        deleted = row.get("deleted_at")
        if deleted not in (None, ""):
            if not isinstance(deleted, str):
                raise ControlError(API_ERROR)
            continue
        ident, tunnel = _uuid(row.get("id")), _uuid(row.get("tunnel_id"))
        try:
            if not isinstance(row["network"], str):
                raise ValueError("invalid network")
            network = str(ipaddress.ip_network(row["network"], strict=True))
        except (ValueError, TypeError, KeyError):
            raise ControlError(API_ERROR) from None
        kind = row.get("tun_type")
        if not isinstance(kind, str) or kind not in ("cfd_tunnel", "warp_connector", "warp", "magic", "ip_sec", "gre", "cni"):
            raise ControlError(API_ERROR)
        if ident in ids or network in networks:
            raise ControlError("Cloudflare 出口路由存在重复或歧义，本次未登记 IPv6 出口")
        ids.add(ident)
        networks.add(network)
        result.append({"id": ident, "network": network, "tunnel_id": tunnel, "tun_type": kind})
    return sorted(result, key=lambda row: (row["network"], row["id"]))


def _default_tunnel(routes):
    defaults = [row for row in routes if row["network"] in ("0.0.0.0/0", "::/0")]
    if len(defaults) != 2 or {row["network"] for row in defaults} != {"0.0.0.0/0", "::/0"}:
        raise ControlError("当前出口尚未同时配置 IPv4 和 IPv6 默认路由，未把 Cloudflare 原生出口登记为服务器")
    tunnels = {row["tunnel_id"] for row in defaults}
    if len(tunnels) != 1 or any(row["tun_type"] != "cfd_tunnel" for row in defaults):
        raise ControlError("IPv4 与 IPv6 默认路由未指向同一个服务器隧道")
    return next(iter(tunnels))


def _connector(response):
    rows = response.get("result")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise ControlError("服务器隧道包含多个或未知连接器，本次无法自动确认同一台服务器")
    info = response.get("result_info")
    if info is not None and (
        not isinstance(info, dict) or info.get("page", 1) != 1
        or info.get("count", len(rows)) != len(rows)
        or info.get("total_count", len(rows)) != len(rows)
    ):
        raise ControlError(API_ERROR)
    client = _uuid(rows[0].get("id"))
    conns = rows[0].get("conns")
    if not isinstance(conns, list) or not 1 <= len(conns) <= 64:
        raise ControlError("服务器连接尚未确认，未登记 IPv6 出口")
    origins = set()
    for conn in conns:
        if not isinstance(conn, dict) or _uuid(conn.get("client_id")) != client:
            raise ControlError("服务器隧道连接器身份不一致，未登记 IPv6 出口")
        try:
            value = conn["origin_ip"]
            address = ipaddress.ip_address(value) if isinstance(value, str) and "%" not in value else None
        except (ValueError, KeyError):
            address = None
        if address is None or not address.is_global or address.is_multicast:
            raise ControlError("服务器连接来源不是可核对的公网地址，未登记 IPv6 出口")
        origins.add(str(address))
    ipv4 = sorted(value for value in origins if ipaddress.ip_address(value).version == 4)
    if len(ipv4) > 1:
        raise ControlError("服务器连接未提供唯一公网 IPv4 来源，未登记 IPv6 出口")
    return client, ipv4[0] if ipv4 else None, sorted(origins)


def read_binding(vnet, *, deadline):
    """Read a bounded private snapshot; never write config or modify Cloudflare."""
    _remaining(deadline)
    vnet, cfg = _uuid(vnet), _credentials()
    routes = _routes(cfg, vnet, deadline=deadline)
    tunnel = _default_tunnel(routes)
    response = _get(cfg, "cfd_tunnel/" + tunnel, deadline=deadline).get("result")
    if (
        not isinstance(response, dict) or _uuid(response.get("id")) != tunnel
        or response.get("deleted_at") not in (None, "")
        or response.get("status") != "healthy" or response.get("tun_type") != "cfd_tunnel"
    ):
        raise ControlError("服务器隧道尚未处于已确认的健康状态，未登记 IPv6 出口")
    client, origin, origins = _connector(_get(cfg, "cfd_tunnel/" + tunnel + "/connections", deadline=deadline))
    _remaining(deadline)
    return {
        "vnet": vnet, "routes": routes, "tunnel_id": tunnel, "client_id": client,
        "origin4": origin, "origins": origins,
        "account": hashlib.sha256(cfg["account_id"].encode()).hexdigest(),
        "credential": hashlib.sha256((cfg["account_id"] + "\0" + cfg["token"]).encode()).hexdigest(),
    }


def validate_binding(binding, ipv4, targets, *, ipv6=None):
    """Match observed egress to the connector, and verify both probe destinations."""
    try:
        vnet, tunnel = _uuid(binding["vnet"]), _uuid(binding["tunnel_id"])
        routes = _canonical_routes(
            [{**row, "virtual_network_id": vnet} for row in binding["routes"]], vnet
        )
        if _default_tunnel(routes) != tunnel:
            raise ControlError(API_ERROR)
        observed = ipaddress.IPv4Address(ipv4)
        origin4 = binding["origin4"]
        if not observed.is_global or observed.is_multicast or (origin4 is not None and str(observed) != origin4):
            raise ControlError("实际 IPv4 出口与服务器连接来源不一致，未登记 IPv6 出口")
        if origin4 is None:
            # cloudflared can open every edge connection over IPv6 on a dual-stack host.
            source = ipaddress.IPv6Address(ipv6) if isinstance(ipv6, str) else None
            if (source is None or not source.is_global or source.is_multicast
                    or source.is_reserved or source.ipv4_mapped or str(source) not in binding["origins"]):
                raise ControlError("实际 IPv6 出口与当前服务器连接器报告的 IPv6 来源不一致，未登记出口")
        if not isinstance(targets, (list, tuple)) or not 2 <= len(targets) <= 16:
            raise ControlError("出口探测目标未完整确认，未登记 IPv6 出口")
        families = set()
        for value in targets:
            address = ipaddress.ip_address(value) if isinstance(value, str) and "%" not in value else None
            if address is None or not address.is_global or address.is_multicast:
                raise ControlError("出口探测目标不是已确认的公网地址")
            families.add(address.version)
            matching = [
                row for row in routes
                if (network := ipaddress.ip_network(row["network"])).version == address.version
                and address in network
            ]
            chosen = max(matching, key=lambda row: ipaddress.ip_network(row["network"]).prefixlen)
            if chosen["tunnel_id"] != tunnel or chosen["tun_type"] != "cfd_tunnel":
                raise ControlError("探测目标被其他更具体的路由接管，未登记 IPv6 出口")
        if families != {4, 6}:
            raise ControlError("IPv4 和 IPv6 探测目标未同时确认")
    except ControlError:
        raise
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ControlError(API_ERROR) from None
