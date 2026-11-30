"""A private, controllable HTTP target for AIOps availability evaluation."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = "0.0.0.0"
PORT = 9105
_lock = threading.Lock()
_health_failed = False


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/ready":
            self._send(200, b"ready\n", "text/plain; charset=utf-8")
            return

        if self.path == "/health":
            with _lock:
                failed = _health_failed
            status = "unhealthy" if failed else "ok"
            body = json.dumps({
                "status": status,
                "service": "fault-lab-target",
                "checks": {"controlled_health": {"ok": not failed}},
            }).encode("utf-8")
            self._send(200, body, "application/json")
            return

        if self.path == "/metrics":
            with _lock:
                healthy = 0 if _health_failed else 1
            body = (
                "# HELP scenario_health_ok Whether the controlled target health check is healthy.\n"
                "# TYPE scenario_health_ok gauge\n"
                f"scenario_health_ok {healthy}\n"
            ).encode("utf-8")
            self._send(200, body, "text/plain; version=0.0.4; charset=utf-8")
            return

        self._send(404, b"not found\n", "text/plain; charset=utf-8")

    def do_POST(self) -> None:
        global _health_failed
        if self.path != "/__scenario__/availability":
            self._send(404, b"not found\n", "text/plain; charset=utf-8")
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 1 or length > 1024:
                raise ValueError("request body must be between 1 and 1024 bytes")
            request = json.loads(self.rfile.read(length).decode("utf-8"))
            action = request.get("action")
            if action not in {"fail", "recover"}:
                raise ValueError("action must be 'fail' or 'recover'")
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            body = json.dumps({"error": str(exc)}).encode("utf-8")
            self._send(400, body, "application/json")
            return

        with _lock:
            _health_failed = action == "fail"
            failed = _health_failed
        body = json.dumps({
            "action": action,
            "health_status": "unhealthy" if failed else "ok",
            "changed_at": _utc_now(),
        }).encode("utf-8")
        self._send(200, body, "application/json")

    def log_message(self, format: str, *args: object) -> None:
        print(f"{self.log_date_time_string()} {format % args}", flush=True)


if __name__ == "__main__":
    print(f"AIOps fault-lab target listening internally on {HOST}:{PORT}", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
