"""Loopback-only integration run with real UDP and TCP upstreams. Run as a script."""

from pathlib import Path
import asyncio
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

sys.path.insert(
    0,
    os.environ.get(
        "IMOK_BACKEND", str(Path(__file__).resolve().parents[1] / "root/usr/lib/routepilot")
    ),
)
import native
import dns_runtime
from dns_diagnostics import make_query

HOST = "127.0.0.1"


def serve(folder, port, backend, protocol):
    original = dns_runtime.DNSRuntime

    class Loopback(socket.socket):
        def bind(self, addr):
            if self.family == socket.AF_UNIX:
                return super().bind(addr)
            assert addr == ("0.0.0.0", 12100)
            return super().bind((HOST, port))

        def connect(self, addr):
            assert addr == (HOST, 53)
            return super().connect((HOST, backend))

        def connect_ex(self, addr):
            assert addr == (HOST, 53)
            return super().connect_ex((HOST, backend))

        def setsockopt(self, level, opt, value):
            if opt != getattr(socket, "SO_MARK", 36):
                super().setsockopt(level, opt, value)

    spec = dict(
        policies=[
            dict(
                port=12100,
                mark=88,
                mode="bypass_cn",
                direct_set="direct",
                proxy_set="proxy",
                mode_set="mode",
            )
        ],
        transport=protocol,
        dns_domestic=HOST,
        dns_foreign=HOST,
        china_domains=["local.test"],
        table_epoch="test",
        runtime_id="fixture",
    )
    with (
        patch.object(socket, "socket", Loopback),
        patch.object(
            dns_runtime, "DNSRuntime", lambda s: original(s, folder / "sock", folder / "state")
        ),
        patch.object(native, "write_sets", lambda *a, **k: None),
    ):
        native.run_dns(spec)


def reply(packet):
    ident, name, _, end = native.question(packet)
    delay = int(name.split(".")[0][1:]) / 1000
    data = (
        packet[:2]
        + struct.pack("!5H", 0x8180 if delay != 0.013 else 0x8182, 1, 1, 0, 0)
        + packet[12:end]
        + b"\xc0\x0c"
        + struct.pack("!HHIH", 1, 1, 60, 4)
        + bytes([192, 0, 2, ident % 256])
    )
    return delay, data


class UDP(asyncio.DatagramProtocol):
    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, packet, addr):
        delay, data = reply(packet)
        asyncio.get_running_loop().call_later(delay, self.transport.sendto, data, addr)


async def tcp(reader, writer):
    try:
        while True:
            size = int.from_bytes(await reader.readexactly(2), "big")
            delay, data = reply(await reader.readexactly(size))
            await asyncio.sleep(delay)
            writer.write(len(data).to_bytes(2, "big") + data)
            await writer.drain()
    except (asyncio.IncompleteReadError, OSError):
        pass
    finally:
        writer.close()


async def check(protocol, folder, baseline=False):
    loop = asyncio.get_running_loop()
    server = await asyncio.start_server(tcp, HOST, 0)
    peer = server.sockets[0].getsockname()[1]
    udp, _ = await loop.create_datagram_endpoint(UDP, local_addr=(HOST, peer))
    with socket.socket() as guard:
        guard.bind((HOST, 0))
        port = guard.getsockname()[1]
    proc = subprocess.Popen([sys.executable, __file__, str(folder), str(port), str(peer), protocol])
    seq = 0

    async def burst(group, delay, n, limit=9999, offset=0, warm=False, errors=0):
        nonlocal seq
        await asyncio.sleep(offset)
        with socket.socket(type=socket.SOCK_DGRAM) as client:
            client.connect((HOST, port))
            client.setblocking(False)
            client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 196608)
            sent = {}
            for i in range(n):
                seq += 1
                name = f"d{delay}.q{0 if warm else seq}.{group}.test"
                packet = struct.pack("!H", seq) + make_query(name)[2:]
                sent[seq] = (time.monotonic(), name)
                await loop.sock_sendall(client, packet)
            times = []
            bad = 0
            while sent:
                data = await asyncio.wait_for(loop.sock_recv(client, 4096), 8)
                ident = int.from_bytes(data[:2], "big")
                begin, name = sent.pop(ident)
                if data[3] & 15:
                    bad += 1
                else:
                    assert native.question(data, True)[1] == name
                    times.append((time.monotonic() - begin) * 1000)
            p95 = round(sorted(times)[int((len(times) - 1) * 0.95)], 2) if times else None
            print(
                protocol,
                group,
                delay,
                n,
                offset,
                "hot" if warm else "cold",
                "ok",
                len(times),
                "errors",
                bad,
                "p95",
                p95,
                flush=True,
            )
            if not baseline:
                assert (errors is None or bad == errors) and (p95 is None or p95 <= limit)

    try:
        for _ in range(400):
            if (folder / "state").exists():
                break
            assert proc.poll() is None
            await asyncio.sleep(0.01)
        if not baseline:
            await burst("local", 13, 20, errors=20)
            await asyncio.sleep(1.5)
            stats = json.loads((folder / "state").read_text())["policies"][0]
            assert stats["outcomes"]["domestic"] == dict(degraded=True, total=20, failed=20), stats
        for delay, limit in ((100, 550), (350, 1700)):
            for g in ("proxy", "local"):
                await burst(g, delay, 96, limit)
        if baseline:
            return
        for offset in (0, 0.05, 0.35):
            await asyncio.gather(
                burst("local", 350, 96, 2000), burst("proxy", 350, 96, 2000, offset)
            )
        await burst("local", 10, 1, warm=True)
        for slow, fast in [("local", "proxy"), ("proxy", "local")]:
            await asyncio.gather(
                burst(slow, 3000, 24),
                burst(fast, 100, 24, 250, 0.08),
                burst("local", 10, 5, 100, 0.12, True),
            )
        # Saturate both independent queues and explicitly account for all excess jobs.
        await asyncio.gather(
            burst("proxy", 6000, 24, errors=None), burst("local", 10, 5, 100, 0.12, True)
        )
        await asyncio.gather(burst("proxy", 210, 264, errors=8), burst("local", 210, 104, errors=8))
        await asyncio.sleep(1.5)
        print(json.loads((folder / "state").read_text())["policies"][0], flush=True)
    finally:
        proc.terminate()
        await asyncio.to_thread(proc.wait, 10)
        udp.close()
        server.close()
        await server.wait_closed()


if __name__ == "__main__":
    if len(sys.argv) > 1:
        serve(Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]), sys.argv[4])
    else:
        for proto in ("udp", "tcp"):
            with tempfile.TemporaryDirectory() as tmp:
                asyncio.run(check(proto, Path(tmp), bool(os.environ.get("REFERENCE"))))
