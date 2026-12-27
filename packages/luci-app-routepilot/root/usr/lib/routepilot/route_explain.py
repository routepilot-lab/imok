"""Read-only prediction from saved policy. No DNS request and no live packet claim."""

import ipaddress
import time
from compiler import DOMAIN, PRIVATE4, read_rules
from egress_guard import policy_protected
from masque_config import selected_exit, compile_config, live_lan_networks, selected_lans, values
from native import matching_sets, dns_route
from public_errors import ControlError
from request_input import claim_request
from rules_overrides import load, merge
from runtime import RUN, read_config
from settings_schema import conflicts


def evaluate(cfg, directory, source, target, protocol, status=None):
    if protocol not in ("TCP", "UDP") or not isinstance(target, str) or not isinstance(source, str):
        raise ControlError("请选择设备、协议及目标")
    origin = ipaddress.IPv4Address(source)
    target = target.strip().lower().rstrip(".")
    if not target or len(target) > 253:
        raise ControlError("请输入域名或 IP 地址")
    try:
        address = ipaddress.ip_address(target)
    except ValueError:
        if not DOMAIN.fullmatch(target) or "." not in target or target.replace(".", "").isdigit():
            raise ControlError("请输入域名或 IP 地址")
        address = None
    main = cfg["main"]
    lan = main.get("scope") == "lan"
    matched = next(
        (p for p in cfg["policies"] if p.get("ip") == source and p.get("enabled") == "1"), None
    )
    protected = bool(not lan and matched and policy_protected(matched))
    from service import routing_digest

    status = status or {}
    backend = main.get("backend", "masque")
    expected_exit = "worker" if backend == "worker" else selected_exit(main)
    expected_mode = (
        main.get("lan_mode", "bypass_cn") if lan else (matched or {}).get("mode", "bypass_cn")
    )
    current = (
        status.get("state") == "running"
        and status.get("scope") == main.get("scope", "devices")
        and main.get("enabled") == "1"
        and status.get("rejected_nonce") is None
        and not status.get("recovering")
        and status.get("tunnel_status") not in ("pending", "unknown")
        and bool(status.get("runtime_id") and status.get("table_epoch"))
        and status.get("backend") == backend
        and status.get("exit") == expected_exit
        and status.get("config_digest") == routing_digest(cfg, directory)
        and status.get("applied_nonce") == main.get("apply_nonce", "")
        and isinstance(status.get("time"), (int, float))
        and -5 <= time.time() - status["time"] <= 15
    )
    observed = False
    if current:
        for device in status.get("devices") or []:
            if not isinstance(device, dict):
                continue
            try:
                if origin not in ipaddress.ip_network(device["ip"]):
                    continue
                identity = lan or (
                    matched
                    and matched.get("id") == device.get("id")
                    and matched.get("mac", "").lower() == device.get("mac", "").lower()
                )
                if not identity or device.get("mode") != expected_mode:
                    current = observed = False
                    break
                observed = expected_mode != "direct"
            except (KeyError, ValueError, TypeError):
                continue
    output = dict(
        captured=observed,
        path="unmanaged",
        reasons=[],
        dns="",
        expected=True,
        protected=protected,
        enabled=main.get("enabled") == "1",
        current=current,
        guard=status.get("egress_guard") if observed else None,
        exit=expected_exit,
        backend=backend,
    )
    if not lan and (not matched or matched.get("mode") == "direct"):
        return output
    compiled = compile_config(cfg, directory)
    policy = next(
        (p for p in compiled["dns"]["policies"] if origin in ipaddress.ip_network(p["ip"])), None
    )
    if not policy:
        return output
    reasons = output["reasons"]
    mode = policy["mode"]
    output.update(
        mode=mode,
        ipv6="proxy" if policy["ipv6_proxy"] else "block" if policy["block_aaaa"] else "direct",
    )
    if address is not None and address.version == 6:
        if not address.is_global or address.is_multicast:
            return dict(output, path="unknown", reasons=["local6"])
        return dict(output, path=output["ipv6"], reasons=["ipv6"])
    path = None
    if address is None:
        dns = compiled["dns"]
        output["dns"] = dns_route(
            target, dict(policy, dns_domestic=dns["dns_domestic"], dns_foreign=dns["dns_foreign"])
        )[2]
        hits = matching_sets(policy, {target})
        for key, result in (
            ("direct_set", "direct"),
            ("proxy_set", "proxy"),
            ("mode_set", "proxy" if mode == "gfw" else "direct"),
        ):
            if policy[key] in hits:
                reasons.append(key)
                path = path or result
        output["conflicts"] = len(conflicts(main))
        if not path and mode == "bypass_cn":
            return dict(output, path="unknown", reasons=["needs_ip"])
    else:
        if any(address in ipaddress.ip_network(n) for n in PRIVATE4):
            return dict(output, path="direct", reasons=["private"])
        if lan and main.get("bypass_clients", "1") == "1":
            if any(
                address in ipaddress.ip_network(n)
                for n in ("162.159.192.0/24", "162.159.193.0/24", "162.159.197.0/24")
            ):
                return dict(output, path="direct", reasons=["client"])
            if protocol == "TCP" and target in ("162.159.137.105", "162.159.138.105"):
                return dict(output, path="unknown", reasons=["port"])
        for key, result in (("custom_direct_ips", "direct"), ("custom_proxy_ips", "proxy")):
            if any(address in ipaddress.ip_network(n) for n in values(main, key, True)):
                reasons.append(key)
                path = path or result
        if not path and mode == "bypass_cn":
            china = read_rules(directory, "china.txt", "cidr")
            if "rule_overrides" in cfg:
                china = merge(china, "china", cfg["rule_overrides"])
            if any(address in ipaddress.ip_network(n) for n in china):
                reasons.append("china")
                path = "direct"
    if not path:
        path = "direct" if mode == "gfw" else "proxy"
        reasons.append(mode)
    if path == "proxy" and output["backend"] == "worker" and protocol == "UDP":
        path = "block"
        reasons.append("udp")
    return dict(output, path=path)


def explain(request_id):
    from rules_update import rule_snapshot
    from lan_discovery import lan_interfaces
    from endpoint_control import optional

    with claim_request(RUN / "rules-input", request_id, 4096) as payload:
        if not isinstance(payload, dict) or set(payload) != {"source", "target", "protocol"}:
            raise ControlError("分流检查参数无效")
        cfg = read_config()
        main = cfg["main"]
        main["lan_networks"] = live_lan_networks(selected_lans(main), lan_interfaces())
        with rule_snapshot() as directory:
            cfg["rule_overrides"] = load()
            from service import dns_state_ready

            state = optional(RUN / "status.json")[0]
            if not dns_state_ready(RUN, state.get("runtime_id"), state.get("table_epoch")):
                state = {}
            result = evaluate(cfg, directory, **payload, status=state)
        return dict(result, request_id=request_id.split(":")[0])
