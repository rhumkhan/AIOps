"""Loopback HTTP workload with rolling measurements from the caller's clock."""

import time
from collections import deque
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from random import Random
from threading import Event, Lock, Thread


class Measurements:
    def __init__(self):
        self.lock = Lock()
        self.recent = deque()
        self.violations = 0

    def record(self, status, duration):
        with self.lock:
            self.recent.append((time.monotonic(), status, duration))
            self.violations += int(status != 200 or duration > 0.100)

    def render(self):
        with self.lock:
            cutoff = time.monotonic() - 60
            while self.recent and self.recent[0][0] <= cutoff:
                self.recent.popleft()
            samples = list(self.recent)
            violations = self.violations
        lines = [f"request_violations_total {violations}"]
        n = len(samples)
        if n:
            durations = [duration for _, _, duration in samples]
            codes = [code for _, code, _ in samples]
            timeouts = codes.count(0)
            gauges = {
                "request_rate": n / 60,
                "latency_seconds": sum(durations) / n,
                "error_rate": (n - codes.count(200)) / n,
                "response_rate": (n - timeouts) / 60,
                "timeout_rate": timeouts / 60,
                "max_latency_seconds": max(durations),
                "client_error_rate": sum(400 <= code < 500 for code in codes) / n,
                "server_error_rate": sum(code >= 500 for code in codes) / n,
            }
            lines.extend(f"{name} {value}" for name, value in gauges.items())
        return ("\n".join(lines) + "\n").encode()


class Handler(BaseHTTPRequestHandler):
    # Bound the time an idle loopback connection can block a scrape.
    timeout = 1

    def do_GET(self):
        status, mime = 200, "text/plain"
        if self.path == "/health":
            body, mime = b'{"status":"ok"}', "application/json"
        elif self.path == "/metrics":
            body = self.server.measurements.render()
        elif self.path == "/work":
            time.sleep(0.012)
            try:
                if self.server.fail.is_set():
                    raise ValueError("Injected application error")
                body = b"ok"
            except ValueError:
                status, body = 500, b"application error"
        else:
            status, body = 404, b"missing"
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Workload:
    def __init__(self, port, fault, *, variable_load=False):
        # One sequential caller per target. The simulated delay is client-side,
        # so a single server thread can also handle health and metric polls.
        self.server = HTTPServer(("127.0.0.1", port), Handler)
        self.server.measurements = Measurements()
        self.server.fail = Event()
        self.fault = fault
        self.variable_load = variable_load
        self.active = Event()
        self.stop = Event()
        self.worker = Thread(target=self.traffic, daemon=True)

    def __enter__(self):
        self.listener = Thread(target=self.server.serve_forever, daemon=True)
        self.listener.start()
        self.worker.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.worker.join(timeout=3)
        self.server.shutdown()
        self.listener.join()
        self.server.server_close()

    def traffic(self):
        rng = Random(self.server.server_port + (1000 if self.variable_load else 0))
        origin = time.monotonic()
        index = 0
        while not self.stop.is_set():
            index += 1
            fault = self.fault if self.active.is_set() else None
            if fault == "code error" and index % 10 == 0:
                self.server.fail.set()
            start = time.monotonic()
            client = HTTPConnection(*self.server.server_address, timeout=1)
            try:
                client.request("GET", "/work")
                # Hold delivery on the caller side, outside application execution.
                if fault == "network delay" and index % 3 == 0:
                    time.sleep(rng.uniform(0.13, 0.21))
                response = client.getresponse()
                response.read()
                status = response.status
            except TimeoutError:
                status = 0
            finally:
                client.close()
                self.server.fail.clear()
            self.server.measurements.record(status, time.monotonic() - start)
            interval = rng.uniform(0.24, 0.36)
            if self.variable_load:
                # Vary offered load throughout the run, independently of fault state.
                period = int((start - origin) // 45) % 3
                interval *= (1.0, 1.5, 0.8)[period]
            self.stop.wait(max(0, interval - (time.monotonic() - start)))
