"""Bounded loopback workloads for collecting paired operational examples."""

import sqlite3
import time
from collections import deque
from random import Random
from queue import Queue
from threading import Thread

from .quote_target import QuoteWorkload, get, reply


FAULTS = ("handler CPU work", "buffer quota", "SQLite delay", "upstream HTTP failure",
          "code error", "simulated delivery delay", "SQLite storage quota", "worker restart")


class Inventory:
    path = "/inventory"

    def handle(self, value):
        return str(max(0, 120 - int(value))).encode()


class Shipping:
    path = "/shipping"

    def handle(self, value):
        return str(5 + int(value) * 2).encode()


class DiversityWorkload(QuoteWorkload):
    supported_faults = FAULTS

    def __init__(self, port, fault, *, variable_load=False, seed=812):
        if port not in range(9131, 9139):
            raise ValueError("Unknown diversity workload")
        super().__init__(port, fault, variable_load=variable_load)
        self.seed = seed
        self.app = Inventory() if port < 9135 else Shipping()
        self.samples = deque()
        self.current = None
        self.restarts = self.injections = 0
        self.write_failures = self.exceptions = 0
        self.worker_thread = None
        self.db = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
        self.stack.callback(self.db.close)
        self.db.execute("CREATE TABLE cache(data BLOB)")
        self.db.execute("PRAGMA max_page_count=16")
        self.db.create_function("wait_ms", 1, lambda ms: time.sleep(ms/1000))

    def price(self, env, start):
        if self.current == "upstream HTTP failure":
            start("503 Service Unavailable", [])
            return [b""]
        return reply(start, b"3")

    def render(self):
        cutoff = time.monotonic()-60
        while self.samples and self.samples[0][0] <= cutoff:
            self.samples.popleft()
        body = self.metrics.render() + f"worker_restarts_total {self.restarts}\n".encode()
        body += f"storage_write_failures_total {self.write_failures}\n".encode()
        body += f"handler_exceptions_total {self.exceptions}\n".encode()
        names = ("dependency_duration_seconds", "processing_duration_seconds",
                 "database_duration_seconds", "dependency_error_rate", "handler_cpu_seconds",
                 "buffer_usage_ratio", "storage_usage_ratio")
        if self.samples:
            for i, key in enumerate(names, 1):
                values = [row[i] for row in self.samples]
                value = max(values) if i >= 6 else sum(values)/len(values)
                body += f"{key} {value}\n".encode()
        return body

    def quote(self, env, start):
        path = env["PATH_INFO"]
        if path == "/health":
            return reply(start, b'{"status":"ok"}')
        if path == "/metrics":
            return reply(start, self.render(), "text/plain")
        if path != self.app.path:
            start("404 Not Found", [])
            return [b""]
        self.count += 1
        self.current = self.fault if self.active.is_set() and self.count % 4 == 0 else None
        begin = time.monotonic()
        status, value = get(self.price_port, "/value")
        received = time.monotonic()
        cpu = time.thread_time()
        db_start = time.monotonic()
        storage_full = False
        try:
            if self.current == "SQLite storage quota":
                self.db.execute("INSERT INTO cache VALUES(zeroblob(131072))")
                raise RuntimeError("SQLite quota did not trigger")
            self.db.execute("SELECT wait_ms(?)", (145 if self.current == "SQLite delay" else 2,)).fetchone()
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_FULL:
                raise
            storage_full = True
            self.write_failures += 1
        db_time = time.monotonic() - db_start
        buffer = bytearray(65536 if self.current == "buffer quota" else 1024)
        code, body = "200 OK", b""
        if storage_full:
            code = "507 Insufficient Storage"
        elif status != 200:
            code = "502 Bad Gateway"
        elif len(buffer) + len(value) > 65536:
            code = "503 Service Unavailable"
        elif self.current == "worker restart":
            self.restart_worker()
            code = "503 Service Unavailable"
        else:
            if self.current == "handler CPU work":
                until = time.monotonic() + .14
                while time.monotonic() < until:
                    sum(range(1000))
            try:
                payload = b"invalid" if self.current == "code error" else value
                if self.fault == "worker restart":
                    self.jobs.put(payload)
                    body = self.responses.get(timeout=1)
                else:
                    body = self.app.handle(payload)
            except ValueError:
                self.exceptions += 1
                code = "500 Internal Server Error"
        end = time.monotonic()
        used = self.db.execute("PRAGMA page_count").fetchone()[0] / 16
        self.samples.append((end, received-begin, end-received, db_time, float(status != 200),
                             time.thread_time()-cpu, len(buffer)/65536, used))
        if self.current and self.current != "simulated delivery delay":
            self.injections += 1
        start(code, [("Content-Length", str(len(body)))])
        return [body]

    def restart_worker(self):
        self.stop_worker()
        self.start_worker()
        self.restarts += 1

    def start_worker(self):
        self.jobs, self.responses = Queue(), Queue()
        self.worker_thread = Thread(target=self.process_jobs, daemon=True)
        self.worker_thread.start()

    def process_jobs(self):
        while (payload := self.jobs.get()) is not None:
            self.responses.put(self.app.handle(payload))

    def stop_worker(self):
        self.jobs.put(None)
        self.worker_thread.join(timeout=1)
        if self.worker_thread.is_alive():
            raise RuntimeError("Worker did not stop")

    def __enter__(self):
        if self.fault == "worker restart":
            self.start_worker()
            self.stack.callback(self.stop_worker)
        return super().__enter__()

    def traffic(self):
        rng = Random(self.seed + self.port)
        origin = time.monotonic()
        while not self.stop.is_set():
            begin = time.monotonic()
            status, _ = get(self.port, self.app.path)
            if self.current == "SQLite storage quota" and status != 507:
                raise RuntimeError("SQLite storage quota failed to trigger")
            if self.current == "simulated delivery delay":
                time.sleep(.145)
                self.injections += 1
            self.metrics.record(status, time.monotonic()-begin)
            factor = (1, 1.2, .85)[int((begin-origin)//45) % 3] if self.variable_load else 1
            self.stop.wait(max(0, rng.uniform(.55, .75)*factor - (time.monotonic()-begin)))
