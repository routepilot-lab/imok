"""Bounded domestic DNS I/O. One selector, no network wait on completion workers."""

import collections
import errno
import selectors
import socket
import struct
import threading
import time


def exchange(query, server, mark, pool, valid):
    key = (server, mark)
    stream = pool is not None
    conn = pool.take(key) if stream else None
    while True:
        reused = conn is not None
        if not reused:
            conn = socket.socket(
                socket.AF_INET, socket.SOCK_STREAM if stream else socket.SOCK_DGRAM
            )
        try:
            conn.setblocking(False)
            if not reused:
                if mark:
                    conn.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_MARK", 36), mark)
                rc = conn.connect_ex((server, 53))
                if rc in (errno.EINPROGRESS, errno.EWOULDBLOCK):
                    yield conn, selectors.EVENT_WRITE
                    rc = conn.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if rc:
                    raise OSError(rc, "DNS connect")
            packet = memoryview(struct.pack("!H", len(query)) + query if stream else query)
            while packet:
                try:
                    n = conn.send(packet)
                except BlockingIOError:
                    yield conn, selectors.EVENT_WRITE
                    continue
                if not n or (not stream and n != len(packet)):
                    raise OSError("DNS write")
                packet = packet[n:]
            data = bytearray()
            need = 2 if stream else 65535
            while len(data) < need:
                yield conn, selectors.EVENT_READ
                try:
                    block = conn.recv(need - len(data))
                except BlockingIOError:
                    continue
                if not block:
                    raise OSError("DNS EOF")
                data.extend(block)
                if not stream:
                    break
                if len(data) == 2:
                    need = 2 + int.from_bytes(data, "big")
            reply = bytes(data[2:] if stream else data)
            if not valid(reply):
                raise ValueError("DNS mismatch")
            if stream:
                conn.setblocking(True)
                pool.release(key, conn)
                conn = None
            return reply, reused
        except (OSError, ValueError):
            if not reused:
                raise
        finally:
            if conn is not None:
                conn.close()
                conn = None


class Dispatcher:
    """Each policy has its own FIFO, rotated on admission. A permit spans delivery."""

    def __init__(self, stop, workers):
        self.stop, self.workers = stop, workers
        self.lock = threading.Lock()
        self.ready = collections.OrderedDict()
        self.reader, self.writer = socket.socketpair()
        self.reader.setblocking(False)
        self.writer.setblocking(False)
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def submit(self, policy, io, expiry, timeout, done):
        with self.lock:
            self.ready.setdefault(id(policy), collections.deque()).append(
                (io, expiry, timeout, done)
            )
        try:
            self.writer.send(b"x")
        except OSError:
            pass  # Already readable or shutting down.

    def take(self):
        with self.lock:
            if not self.ready:
                return None
            key, fifo = self.ready.popitem(last=False)
            task = fifo.popleft()
            if fifo:
                self.ready[key] = fifo
            return task

    def run(self):
        with self.reader, self.writer, selectors.DefaultSelector() as sel:
            sel.register(self.reader, selectors.EVENT_READ, None)

            def advance(io, end, done):
                try:
                    if time.monotonic() >= end:
                        raise TimeoutError
                    conn, mask = next(io)
                    sel.register(conn, mask, (io, end, done))
                except StopIteration as result:
                    self.workers.submit(done, result.value, False)
                except Exception:
                    io.close()
                    self.workers.submit(done, None, False)

            while not self.stop.is_set():
                while len(sel.get_map()) <= 24 and not self.stop.is_set():
                    task = self.take()
                    if task is None:
                        break
                    io, expiry, timeout, done = task
                    now = time.monotonic()
                    if now >= expiry:
                        self.workers.submit(done, None, True)
                    else:
                        advance(io, now + timeout, done)
                now = time.monotonic()
                wait = min([0.1] + [max(0, k.data[1] - now)
                                   for k in sel.get_map().values() if k.data])
                events = {k.fd for k, _ in sel.select(wait)}
                if self.reader.fileno() in events:
                    self.reader.recv(4096)
                now = time.monotonic()
                for k in list(sel.get_map().values()):
                    if k.data and (k.fd in events or k.data[1] <= now):
                        sel.unregister(k.fd)
                        advance(*k.data)
            for k in list(sel.get_map().values()):
                if k.data:
                    k.data[0].close()
