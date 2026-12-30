"""Run the API on the host against the Compose database."""

import os
import socket
from contextlib import ExitStack
from pathlib import Path

import uvicorn
from dotenv import dotenv_values
from psycopg2.extensions import make_dsn, parse_dsn


def local_database_url():
    config = dotenv_values(Path(__file__).resolve().parents[1] / ".env")
    url = config.get("DATABASE_URL")
    if not url or parse_dsn(url).get("host") not in {"db", "localhost", "127.0.0.1"}:
        raise SystemExit("Set DATABASE_URL in .env to the local Compose database.")
    port = os.getenv("AIOPS_DB_PORT") or config.get("AIOPS_DB_PORT") or "5432"
    return make_dsn(url, host="127.0.0.1", port=port, connect_timeout=5)


def main():
    os.environ["DATABASE_URL"] = local_database_url()
    config = dotenv_values(Path(__file__).resolve().parents[1] / ".env")
    os.environ.setdefault("AIOPS_HYBRID_SHADOW", config.get("AIOPS_HYBRID_SHADOW") or "false")
    with ExitStack() as stack:
        sockets = []
        for port in (8000, 4318):
            listener = stack.enter_context(socket.socket())
            listener.bind(("127.0.0.1", port))
            sockets.append(listener)
        server = uvicorn.Server(uvicorn.Config("api.main:app"))
        server.run(sockets=sockets)


if __name__ == "__main__":
    main()
