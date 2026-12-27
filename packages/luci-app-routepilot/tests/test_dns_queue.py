"""Exercise the real DNS listeners over loopback with a controlled upstream."""

from contextlib import contextmanager, ExitStack
from pathlib import Path
import errno
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "root/usr/lib/routepilot"))
import dns_diagnostics
import dns_runtime
import native


def query(ident):
    return struct.pack("!H", ident) + dns_diagnostics.make_query(f"probe-{ident}.example.com")[2:]


def serve(port, folder, latency, reserve=False):
    real_socket = socket.socket
    real_runtime = dns_runtime.DNSRuntime

    class LoopbackSocket(real_socket):
        def bind(self, address):
            if address == ("0.0.0.0", 12100):
                # Only for the application-queue stress cases. A Linux host
                # may discard datagrams before recvfrom() can see them. The
                # default socket is exercised separately with kernel counters.
                if reserve and self.type == socket.SOCK_DGRAM:
                    self.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 256 * 1024)
                address = ("127.0.0.1", port)
            return super().bind(address)

    def runtime(spec):
        return real_runtime(spec, folder / "control.sock", folder / "state.json")

    def upstream(packet, policy, tcp=False):
        time.sleep(max(latency, 0))
        ident, _, _, end = native.question(packet)
        return (
            packet[:2]
            + struct.pack("!5H", 0x8180, 1, 1, 0, 0)
            + packet[12:end]
            + b"\xc0\x0c"
            + struct.pack("!HHIH", 1, 1, 60, 4)
            + bytes((192, 0, 2, ident % 256))
        )

    def fetch(packet, policy, tcp):
        ident = native.question(packet)[0]
        if ident < 1000:
            time.sleep(-latency)
            raise TimeoutError
        marker = folder / str(ident)
        if marker.exists():
            raise AssertionError("warm lookup missed the cache")
        marker.touch()
        return upstream(packet, policy), time.monotonic(), set(), []

    if latency in (-1, -2):
        # Force a clear between the receiver's hit and the cache worker.
        native.UDP_MAX_PENDING = 1
        original = native.upstream

        def race(packet, policy, *args, **kwargs):
            if kwargs.get("cache_only"):
                if latency == -1:
                    raise ValueError("bad cache packet")
                with policy["_cache_lock"]:
                    policy["_cache"].clear()
                    policy["_cache_epoch"] += 1
            return original(packet, policy, *args, **kwargs)

        native.upstream = race

    def local_exchange(packet, *args):
        # No upstream sockets in this fixture, including the nonblocking domestic lane.
        yield from ()
        return fetch(packet, None, False)[0], False

    spec = {"policies": [{"port": 12100, "mark": 0}], "china_domains": ["probe-1001.example.com"]}
    with (
        patch.object(native.socket, "socket", LoopbackSocket),
        patch.object(native.dns_dispatch, "exchange", local_exchange),
        patch.object(dns_runtime, "DNSRuntime", runtime),
        patch.object(native, "upstream", upstream)
        if latency >= 0
        else patch.object(native, "fetch_response", fetch),
        patch.object(native, "populate_sets", lambda *args: None),
    ):
        native.run_dns(spec)


class CacheIsolationTests(unittest.TestCase):
    def test_failed_cache_hit_counted_once(self):
        import json

        with (
            listener(-1, include_state=True) as (addr, state),
            socket.socket(type=socket.SOCK_DGRAM) as sock,
        ):
            sock.settimeout(1)
            for expected in (0, 2):
                sock.sendto(query(1000), addr)
                self.assertEqual(sock.recv(4096)[3] & 15, expected)
            deadline = time.monotonic() + 3
            while True:
                stats = json.loads(state.read_text())["policies"][0]
                if stats["errors"] or time.monotonic() > deadline:
                    break
                time.sleep(0.05)
            self.assertEqual((stats["requests"], stats["errors"]), (2, 1))

    def test_cleared_hit_gets_servfail_when_fallback_full(self):
        with listener(-2) as addr, socket.socket(type=socket.SOCK_DGRAM) as sock:
            sock.settimeout(1)
            sock.sendto(query(1000), addr)
            self.assertEqual(sock.recv(4096)[3] & 15, 0)
            time.sleep(0.05)
            sock.sendto(query(1), addr)
            time.sleep(0.05)
            sock.sendto(query(1000), addr)
            packet = sock.recv(4096)
            self.assertEqual(packet[:2], query(1000)[:2])
            self.assertEqual(packet[3] & 15, 2)

    def test_hot_and_domestic_survive_stalled_proxy(self):
        with listener(-3.6) as addr, socket.socket(type=socket.SOCK_DGRAM) as sock:
            sock.settimeout(1)

            def check(ident):
                sock.sendto(query(ident), addr)
                packet = sock.recv(4096)
                self.assertEqual(packet[:2], query(ident)[:2])
                self.assertEqual(packet[3] & 15, 0)

            check(1000)
            for ident in range(native.UDP_WORKERS):
                sock.sendto(query(ident), addr)
            time.sleep(0.12)
            check(1000)
            check(1001)


@contextmanager
def listener(latency, *, include_state=False, reserve=False):
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        # The child needs the same port for TCP and UDP. TCP availability
        # alone says nothing about concurrent UDP clients on this host.
        for attempt in range(16):
            with socket.socket() as guard, socket.socket(type=socket.SOCK_DGRAM) as udp:
                guard.bind(("127.0.0.1", 0))
                port = guard.getsockname()[1]
                try:
                    udp.bind(("127.0.0.1", port))
                except OSError as exc:
                    if exc.errno != errno.EADDRINUSE or attempt == 15:
                        raise
                    continue
                break
        proc = subprocess.Popen(
            [
                sys.executable, "-B", __file__, "--serve", str(port), tmp, str(latency),
                "buffered" if reserve else "default",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 4
            while not (folder / "state.json").exists():
                if proc.poll() is not None:
                    raise RuntimeError(proc.stderr.read().decode())
                if time.monotonic() > deadline:
                    raise TimeoutError("DNS fixture did not start")
                time.sleep(0.01)
            address = ("127.0.0.1", port)
            yield (address, folder / "state.json") if include_state else address
        finally:
            proc.terminate()
            try:
                proc.communicate(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()


def exchange_burst(address, packets, timeout=2.5):
    replies = {}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
        client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 256 * 1024)
        client.connect(address)
        for packet in packets.values():
            client.send(packet)
        deadline = time.monotonic() + timeout
        while len(replies) < len(packets) and time.monotonic() < deadline:
            client.settimeout(max(0.001, deadline - time.monotonic()))
            try:
                response = client.recv(2048)
            except socket.timeout:
                break
            ident, flags = struct.unpack_from("!HH", response)
            assert native.question(response, True)[:3] == native.question(packets[ident])[:3]
            replies[ident] = flags & 15
    return replies


def burst(address, total, timeout=2.5):
    return exchange_burst(address, {ident: query(ident) for ident in range(total)}, timeout)


class DNSQueueTests(unittest.TestCase):
    def test_idle_tcp_connections_do_not_starve_udp(self):
        with listener(0.001) as address, ExitStack() as sockets:
            for ident in range(16):
                client = sockets.enter_context(socket.create_connection(address, timeout=2))
                packet = query(ident)
                client.sendall(struct.pack("!H", len(packet)) + packet)
                (size,) = struct.unpack("!H", native._recv_exact(client, 2))
                response = native._recv_exact(client, size)
                self.assertEqual(struct.unpack_from("!H", response)[0], ident)
            self.assertEqual(burst(address, 1, timeout=0.6), {0: 0})

    def test_ordinary_burst_completes_with_slow_upstream(self):
        with listener(0.35) as address:
            self.assertEqual(burst(address, 96), dict.fromkeys(range(96), 0))

    def test_default_udp_listener_accounts_for_every_burst_datagram(self):
        # No extra capacity here. Compare the actual listener's kernel drop
        # counter with missing replies. Never excuse a lost userspace reply.
        def dropped(port):
            if not sys.platform.startswith("linux"):
                return 0
            endpoint = f"0100007F:{port:04X}"
            rows = [line.split() for line in Path("/proc/net/udp").read_text().splitlines()[1:]]
            counts = [int(row[-1]) for row in rows if row[1] == endpoint]
            self.assertEqual(len(counts), 1, "expected one loopback DNS listener")
            return counts[0]

        total = native.UDP_MAX_PENDING + 52
        with listener(0.2) as address:
            before = dropped(address[1])
            results = burst(address, total)
            losses = dropped(address[1]) - before
            print(f"DNS default socket: sent={total} replies={len(results)} kernel_drops={losses}",
                  file=sys.stderr)
            self.assertGreaterEqual(len(results), 96)
            self.assertTrue(set(results.values()) <= {0, 2})
            self.assertEqual(len(results) + losses, total)

    def test_full_udp_queue_returns_servfail_instead_of_silence(self):
        with listener(0.2, reserve=True) as address:
            total = native.UDP_MAX_PENDING + 52
            results = burst(address, total)
            self.assertEqual(set(results), set(range(total)), "all valid requests get a response")
            self.assertEqual(set(results.values()), {0, 2})

    def test_stale_udp_queue_entries_fail_without_reaching_upstream(self):
        with listener(0.75, reserve=True) as address:
            # The entire burst fits the admission limit. The last wave waits
            # past the queue deadline and must fail instead of starting work.
            results = burst(address, native.UDP_MAX_PENDING, timeout=5)
            self.assertEqual(set(results), set(range(native.UDP_MAX_PENDING)))
            self.assertEqual(set(results.values()), {0, 2})

    def test_repeated_udp_questions_share_upstream_work_and_keep_client_ids(self):
        # Independently enqueuing every copy would exhaust the UDP queue.
        packets = {ident: struct.pack("!H", ident) + query(ident % 12)[2:] for ident in range(288)}
        with listener(0.3, reserve=True) as address:
            self.assertEqual(exchange_burst(address, packets), dict.fromkeys(packets, 0))

    def test_identical_edns_options_do_not_share_an_inflight_request(self):
        packet = query(1)
        cookie = struct.pack("!HH", 10, 8) + b"testcook"
        opt = b"\x00" + struct.pack("!HHIH", 41, 1232, 0, len(cookie)) + cookie
        question_with_opt = b"\x00\x01" + packet[12:] + opt
        with listener(0.3) as address, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            client.settimeout(2)
            client.connect(address)
            for ident in (1, 2):
                client.send(struct.pack("!H", ident) + packet[2:10] + question_with_opt)
            replies = {}
            for _ in range(2):
                response = client.recv(2048)
                replies[struct.unpack_from("!H", response)[0]] = response[-1]
            self.assertEqual(replies, {1: 1, 2: 2})

    def test_blocked_aaaa_gets_a_local_reply_while_upstream_is_busy(self):
        packets = {ident: query(ident) for ident in range(native.UDP_MAX_PENDING)}
        ident = len(packets)
        aaaa = query(ident)[:-4] + struct.pack("!HH", 28, 1)
        packets[ident] = aaaa
        with listener(1.0, reserve=True) as address:
            replies = exchange_burst(address, packets, timeout=0.7)
        self.assertEqual(
            replies.get(ident), 0, "local AAAA handling must not wait for a UDP worker"
        )

    def test_tcp_reuses_connections_by_route_and_reopens_a_stale_socket(self):
        class Connection:
            def __init__(self):
                self.readable = bytearray()
                self.closed = False
                self.stale = False
                self.mark = None

            def settimeout(self, value):
                pass

            def setsockopt(self, _, __, mark):
                self.mark = mark

            def connect(self, address):
                self.address = address

            def sendall(self, frame):
                if self.stale:
                    return
                packet = frame[2:]
                response = packet[:2] + struct.pack("!5H", 0x8180, 1, 0, 0, 0) + packet[12:]
                self.readable += struct.pack("!H", len(response)) + response

            def recv(self, size):
                part = bytes(self.readable[:size])
                del self.readable[:size]
                return part

            def close(self):
                self.closed = True

        pool = native.UpstreamTCP()
        sockets = []

        def open_socket(*_):
            connection = Connection()
            sockets.append(connection)
            return connection

        def lookup(ident, mark):
            packet = query(ident)
            response, reused = pool.exchange(
                packet, native.question(packet)[:3], "192.0.2.53", mark
            )
            self.assertEqual(native.question(response, True)[0], ident)
            return reused

        with patch.object(native.socket, "socket", side_effect=open_socket):
            self.assertFalse(lookup(1, 0))
            self.assertTrue(lookup(2, 0))
            self.assertFalse(lookup(3, native_mark := 0x5A000000))
            self.assertEqual([conn.mark for conn in sockets], [0, native_mark])
            sockets[0].stale = True
            self.assertFalse(lookup(4, 0))
            self.assertTrue(sockets[0].closed)
            self.assertTrue(lookup(5, native_mark))
            self.assertEqual(len(sockets), 3)
        pool.close()
        self.assertTrue(all(conn.closed for conn in sockets))


if __name__ == "__main__":
    if len(sys.argv) in (5, 6) and sys.argv[1] == "--serve":
        serve(int(sys.argv[2]), Path(sys.argv[3]), float(sys.argv[4]), sys.argv[-1] == "buffered")
    else:
        unittest.main()
