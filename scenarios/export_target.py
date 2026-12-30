"""CSV export experiment using the search lab's HTTP and telemetry harness."""

import csv
import io
import time
from threading import Lock

from .search_target import SearchWorkload


def encode(records):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(("document", "characters"))
    for title, metadata in records:
        writer.writerow((title, len(metadata)))
    return output.getvalue().encode("utf8")


class ExportWorkload(SearchWorkload):
    route = "/export.csv"
    content_type = "text/csv"
    ports = range(9151, 9157)
    cases = ("healthy control", "code error", "SQLite delay", "handler CPU work",
             "capacity rejection", "encoder lock wait")
    allowed_status = (200, 500, 503)

    def handle_request(self):
        start = time.perf_counter()
        self.requests += 1
        fault = self.fault if self.active.is_set() and self.requests % 5 == 0 else None
        # All requests wait for the same fixed batching interval before processing.
        time.sleep(.036)
        processing, cpu = time.perf_counter(), time.thread_time()
        db_time, status = 0., 200
        if fault == "capacity rejection":
            status, body = 503, b'{"error":"export queue full"}'
        else:
            records, db_time = self.lookup(fault == "SQLite delay")
            if fault == "code error":
                records.append(("bad row", None))
            if fault == "encoder lock wait":
                # A private lock with a bounded wait, released on every request.
                encoder = Lock()
                with encoder:
                    encoder.acquire(timeout=.14)
            try:
                body = encode(records)
                if fault == "handler CPU work":
                    deadline = time.perf_counter() + .125
                    while time.perf_counter() < deadline:
                        body = encode(records)
            except TypeError:
                status, body = 500, b'{"error":"invalid row"}'
        end = time.perf_counter()
        cpu_used = time.thread_time()-cpu
        with self.lock:
            self.injections += int(fault is not None and fault != "healthy control")
            self.exceptions += int(status == 500)
            self.violations += int(status != 200 or end-start > .1)
            self.history.append((end, status, end-start, end-processing, cpu_used, db_time, len(body)))
        return status, body
