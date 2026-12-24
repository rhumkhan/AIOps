"""Isolated WSGI quote service calling a separate local price endpoint."""

import json
import time
from collections import deque
from contextlib import ExitStack
from http.client import HTTPConnection
from random import Random
from threading import Event, Thread
from wsgiref.simple_server import WSGIRequestHandler, make_server

from .request_target import Measurements


class QuietHandler(WSGIRequestHandler):
    timeout = 2

    def log_message(self, *args):
        pass


def get(port, path):
    client = HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        client.request("GET", path)
        response = client.getresponse()
        return response.status, response.read()
    finally:
        client.close()


def reply(start, body, mime="application/json"):
    start("200 OK", [("Content-Type", mime), ("Content-Length", str(len(body)))])
    return [body]


class QuoteWorkload:
    supported_faults = ("processing delay", "dependency delay")

    def __init__(self, port, fault, *, variable_load=False):
        if fault not in self.supported_faults:
            raise ValueError("Unknown quote experiment")
        self.port, self.fault = port, fault
        self.variable_load = variable_load
        self.active, self.stop = Event(), Event()
        self.metrics = Measurements()
        self.timings = deque()
        self.count = 0
        self.delayed = False
        self.stack = ExitStack()

    def serve(self, port, app):
        server = make_server("127.0.0.1", port, app, handler_class=QuietHandler)
        self.stack.callback(server.server_close)
        thread = Thread(target=server.serve_forever, args=(.1,), daemon=True)
        thread.start()
        self.stack.callback(thread.join)
        self.stack.callback(server.shutdown)
        return server.server_port, thread

    def __enter__(self):
        try:
            self.price_port, self.upstream = self.serve(0, self.price)
            self.port, self.listener = self.serve(self.port, self.quote)
            self.worker = Thread(target=self.traffic, daemon=True)
            self.worker.start()
            return self
        except BaseException:
            self.stack.close()
            raise

    def __exit__(self, *exc):
        self.stop.set()
        self.worker.join(timeout=3)
        self.stack.close()

    def price(self, env, start):
        time.sleep(.006 + (.16 if self.delayed and self.fault == "dependency delay" else 0))
        return reply(start, b'{"unit_price":12}')

    def quote(self, env, start):
        path = env["PATH_INFO"]
        if path == "/health":
            return reply(start, b'{"status":"ok"}')
        if path == "/metrics":
            body = self.metrics.render()
            cutoff = time.monotonic() - 60
            while self.timings and self.timings[0][0] <= cutoff:
                self.timings.popleft()
            if self.timings:
                for i, name in enumerate(("dependency_duration_seconds", "processing_duration_seconds"), 1):
                    mean = sum(row[i] for row in self.timings) / len(self.timings)
                    body += f"{name} {mean}\n".encode()
            return reply(start, body, "text/plain")
        if path != "/quote":
            start("404 Not Found", [])
            return [b""]
        self.count += 1
        self.delayed = self.active.is_set() and self.count % 3 == 0
        begin = time.monotonic()
        status, data = get(self.price_port, "/price")
        received = time.monotonic()
        if status != 200:
            start("502 Bad Gateway", [])
            return [b""]
        time.sleep(.006 + (.16 if self.delayed and self.fault == "processing delay" else 0))
        body = json.dumps({"total": 3 * json.loads(data)["unit_price"]}).encode()
        end = time.monotonic()
        self.timings.append((end, received - begin, end - received))
        return reply(start, body)

    def traffic(self):
        rng = Random(741)
        origin = time.monotonic()
        while not self.stop.is_set():
            begin = time.monotonic()
            status, _ = get(self.port, "/quote")
            self.metrics.record(status, time.monotonic() - begin)
            factor = (1, 1.3, .9)[int((begin-origin)//45) % 3] if self.variable_load else 1
            self.stop.wait(max(0, rng.uniform(.31, .42) * factor - (time.monotonic() - begin)))
