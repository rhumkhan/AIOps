"""Standalone loopback document search service for held-out diagnosis tests."""

import json
import sqlite3
import time
from collections import deque
from contextlib import closing, ExitStack
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread, Timer

CASES = ("healthy control", "code error", "SQLite delay", "rate limiting", "admission delay")
PORTS = range(9141, 9146)


class SearchHandler(BaseHTTPRequestHandler):
    timeout = 2

    def log_message(self, *args):
        pass

    def do_GET(self):
        app = self.server.app
        status, mime = 200, "application/json"
        if self.path == "/health":
            body = b'{"status":"healthy"}'
        elif self.path == "/metrics":
            mime, body = "text/plain", app.render()
        elif self.path == app.route:
            status, body = app.handle_request()
            if status == 200:
                mime = app.content_type
        else:
            status, body = 404, b"{}"
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class SearchWorkload:
    route = "/search?q=cloud"
    content_type = "application/json"
    ports, cases = PORTS, CASES
    allowed_status = (200, 429, 500)

    def __init__(self, port, fault, *, variable_load=False):
        if port not in self.ports or fault not in self.cases:
            raise ValueError("Invalid search lab target")
        self.port, self.fault, self.variable_load = port, fault, variable_load
        self.stop, self.active, self.lock = Event(), Event(), Lock()
        self.history = deque()
        self.violations = self.exceptions = self.injections = self.requests = 0
        self.stack = ExitStack()

    def __enter__(self):
        try:
            self.db = Path(self.stack.enter_context(TemporaryDirectory())) / "index.db"
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute("CREATE TABLE documents (title TEXT, metadata TEXT)")
                db.executemany("INSERT INTO documents VALUES (?, ?)",
                               [(f"cloud guide {i}", '{"section":"operations"}') for i in range(80)])
            server = ThreadingHTTPServer(("127.0.0.1", self.port), SearchHandler)
            server.app = self
            self.stack.callback(server.server_close)
            self.listener = Thread(target=server.serve_forever, args=(.1,), daemon=True)
            self.listener.start()
            self.stack.callback(self.listener.join)
            self.stack.callback(server.shutdown)
            self.worker = Thread(target=self.traffic, daemon=True)
            self.worker.start()
            self.stack.callback(self.worker.join)
            self.stack.callback(self.stop.set)
            return self
        except BaseException:
            self.stack.close()
            raise

    def __exit__(self, *exc):
        self.stack.close()

    def lookup(self, contention):
        # Hold a real exclusive writer lock on this fixture's private database.
        with ExitStack() as stack:
            if contention:
                writer = stack.enter_context(closing(sqlite3.connect(self.db, check_same_thread=False)))
                writer.execute("BEGIN EXCLUSIVE")
                release = Timer(.13, writer.rollback)
                release.start()
                stack.callback(release.join)
            start = time.perf_counter()
            reader = stack.enter_context(closing(sqlite3.connect(self.db, timeout=1)))
            records = reader.execute("SELECT title, metadata FROM documents WHERE title LIKE ? LIMIT 5",
                                     ("%cloud%",)).fetchall()
            return records, time.perf_counter() - start

    def search(self):
        start = time.perf_counter()
        self.requests += 1
        fault = self.fault if self.active.is_set() and self.requests % 5 == 0 else None
        if fault == "admission delay":
            time.sleep(.16)
        processing, cpu = time.perf_counter(), time.thread_time()
        query_time = 0.
        status = 200
        if fault == "rate limiting":
            status, body = 429, b'{"error":"too many requests"}'
        else:
            records, query_time = self.lookup(fault == "SQLite delay")
            if fault == "code error":
                records[0] = (records[0][0], "{")
            try:
                body = json.dumps([(title, json.loads(raw)) for title, raw in records]).encode()
            except json.JSONDecodeError:
                status, body = 500, b'{"error":"invalid document metadata"}'
        end = time.perf_counter()
        with self.lock:
            self.injections += int(fault is not None and fault != "healthy control")
            self.exceptions += int(status == 500)
            self.violations += int(status != 200 or end-start > .1)
            self.history.append((end, status, end-start, end-processing, time.thread_time()-cpu, query_time, len(body)))
        return status, body

    handle_request = search

    def traffic(self):
        rng = Random(self.port)
        origin = time.monotonic()
        while not self.stop.is_set():
            with closing(HTTPConnection("127.0.0.1", self.port, timeout=3)) as client:
                client.request("GET", self.route)
                response = client.getresponse()
                response.read()
                if response.status not in self.allowed_status:
                    raise RuntimeError("Unexpected search response")
            factor = (1., .75, 1.35)[int((time.monotonic()-origin)//35) % 3] if self.variable_load else 1.
            self.stop.wait(factor*rng.uniform(.34, .54))

    def render(self):
        with self.lock:
            while self.history and self.history[0][0] <= time.perf_counter()-60:
                self.history.popleft()
            rows = list(self.history)
            metrics = dict(request_violations_total=self.violations, handler_exceptions_total=self.exceptions)
        if rows:
            n = len(rows)
            _, status, elapsed, processing, cpu, db, sizes = zip(*rows)
            metrics.update(request_rate=n/60, response_rate=n/60, timeout_rate=0,
                           error_rate=1-status.count(200)/n, client_error_rate=status.count(429)/n,
                           server_error_rate=sum(500 <= code < 600 for code in status)/n, latency_seconds=sum(elapsed)/n,
                           max_latency_seconds=max(elapsed), processing_duration_seconds=sum(processing)/n,
                           handler_cpu_seconds=sum(cpu)/n, database_duration_seconds=sum(db)/n,
                           buffer_usage_ratio=max(sizes)/65536, storage_usage_ratio=self.db.stat().st_size/1048576,
                           dependency_duration_seconds=0, dependency_error_rate=0,
                           worker_restarts_total=0, storage_write_failures_total=0)
        return "".join(f"{k} {v}\n" for k, v in metrics.items()).encode()
