"""Read-only Cloudflare One IPv4 reference. Web content never supplies a dial target."""

import ipaddress
import json
import re
import threading
import time

import endpoint_control as entry
import mplane

URL = (
    "https://developers.cloudflare.com/cloudflare-one/team-and-resources/"
    "devices/cloudflare-one-client/deployment/firewall/index.md"
)
INTERVAL = 6 * 3600
RETRY = 900
DEFAULT = dict(
    doh=["162.159.36.1", "162.159.46.1"], masque="162.159.197.0/24", wireguard="162.159.193.0/24"
)


def parse(text):
    if len(text.encode()) > 131072:
        raise ValueError("oversized reference")
    # Ignore optional profiles (for example FedRAMP) and any other sections.
    text = re.sub(r"<details>.*?</details>", "", text, flags=re.S)

    def field(heading, pattern):
        match = re.split(r"^" + re.escape(heading) + r"[ \t]*$", text, flags=re.M)
        if len(match) != 2:
            raise ValueError("ambiguous section")
        section = re.split(r"^#{1,6} ", match[1], maxsplit=1, flags=re.M)[0]
        rows = re.findall(pattern, section, re.M)
        if len(rows) != 1:
            raise ValueError("missing or duplicate field")
        return rows[0]

    raw = field("## DoH IP", r"^- IPv4 DoH addresses: (.+)$")
    if not re.fullmatch(r"`[0-9.]+`(?: and `[0-9.]+`){0,3}", raw):
        raise ValueError("invalid DNS list")
    dns = [ipaddress.IPv4Address(v) for v in re.findall(r"`([0-9.]+)`", raw)]
    networks = [
        ipaddress.IPv4Network(field("### " + name, r"^\| IPv4 address \| `([0-9./]+)` \|$"))
        for name in ("MASQUE", "WireGuard")
    ]
    if (
        len(set(dns)) != len(dns)
        or networks[0].overlaps(networks[1])
        or any(not n.is_global or n.is_multicast or n.prefixlen < 16 for n in networks)
        or any(not a.is_global or a.is_multicast or any(a in n for n in networks) for a in dns)
    ):
        raise ValueError("invalid or overlapping address roles")
    return dict(doh=list(map(str, dns)), masque=str(networks[0]), wireguard=str(networks[1]))


def current():
    state, _ = entry.optional(entry.RUN / "network-reference.json")
    try:
        if (
            not isinstance(state.get("doh"), list)
            or not 1 <= len(state["doh"]) <= 4
            or not all(str(ipaddress.IPv4Address(v)) == v for v in state["doh"])
            or any(
                str(ipaddress.IPv4Network(state[k])) != state[k] for k in ("masque", "wireguard")
            )
            or not isinstance(state.get("checked_at"), (int, float))
        ):
            return dict(DEFAULT)
    except (ValueError, KeyError, TypeError):
        return dict(DEFAULT)
    return state


def refresh():
    path = entry.RUN / "network-reference.json"
    try:
        response = mplane.net(
            [
                "curl",
                "-q",
                "--fail",
                "--silent",
                "--noproxy",
                "*",
                "--proto",
                "=https",
                "--max-filesize",
                "131072",
                "--max-time",
                "15",
                URL,
            ],
            timeout=17,
        )
        data = parse(response.stdout)
        data.update(updated_at=time.time(), failed=False)
    except Exception:
        data = current()
        data["failed"] = True
    data["checked_at"] = time.time()
    try:
        entry.atomic(path, json.dumps(data))
    except OSError:
        pass


class Monitor:
    def __init__(self):
        self.next_check = 0
        self.job = None

    def tick(self):
        now = time.monotonic()
        if now < self.next_check or self.job and self.job.is_alive():
            return
        self.next_check = now + 60
        ref = current()
        age = time.time() - ref.get("checked_at", 0)
        if 0 <= age < (RETRY if ref.get("failed") else INTERVAL):
            return
        self.job = threading.Thread(target=refresh, daemon=True)
        self.job.start()
