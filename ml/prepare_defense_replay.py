"""Seed the empty defense database from synthetic lab results, leaving live data alone."""

from contextlib import closing
from io import StringIO

import psycopg2
from psycopg2.extensions import make_dsn

from api.run_local import local_database_url


def main():
    local = local_database_url()
    names = [f"{kind}-lab-{i}" for kind, size in
             (("search", 5), ("export", 6))
             for i in range(1, size+1)]
    with closing(psycopg2.connect(make_dsn(local, port=55434))) as src, \
            closing(psycopg2.connect(make_dsn(local, port=55435))) as dst:
        src.set_session(readonly=True, isolation_level="REPEATABLE READ")
        with src, dst, src.cursor() as cur, dst.cursor() as out:
            out.execute("SELECT count(*) FROM services")
            if out.fetchone()[0]:
                raise SystemExit("Replay already populated. Nothing changed.")
            cur.execute("SELECT id FROM services WHERE name=ANY(%s)", (names,))
            ids = [r[0] for r in cur.fetchall()]
            if len(ids) != len(names):
                raise ValueError("Required lab services are missing")
            for table in ("services", "metrics", "incidents", "fault_labels"):
                field = "id" if table == "services" else "service_id"
                for batch in ([ids] if table != "metrics" else [[i] for i in ids]):
                    query = cur.mogrify(f"SELECT * FROM {table} WHERE {field}=ANY(%s)", (batch,))
                    buf = StringIO()
                    cur.copy_expert(b"COPY (" + query + b") TO STDOUT WITH CSV", buf)
                    buf.seek(0)
                    out.copy_expert(f"COPY {table} FROM STDIN WITH CSV", buf)
                out.execute(f"SELECT count(*), max(id) FROM {table}")
                count, latest = out.fetchone()
                if latest is not None:
                    out.execute("SELECT setval(pg_get_serial_sequence(%s,'id'),%s)", (table, latest))
                print(table, count)


if __name__ == "__main__":
    main()
