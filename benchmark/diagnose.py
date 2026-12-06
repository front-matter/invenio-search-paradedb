"""Where the time of an InvenioRDM search goes, on a running instance.

Run inside a web or worker container of the instance (it uses the instance's
configuration and database)::

    docker exec -i <web-container> python - joss "" newest < diagnose.py

Arguments: community slug (``-`` for all records), query, sort. It runs the
search as an anonymous user, times every SQL statement it sends, then prints
``EXPLAIN (ANALYZE, BUFFERS)`` of the search statements, the server settings
that matter and the size and segments of the search indexes. Read-only, but
the search runs a few more times (``EXPLAIN ANALYZE`` executes it).
"""

import json
import sys
import time
from typing import Any

from flask_principal import AnonymousIdentity
from invenio_access.permissions import any_user
from invenio_app.factory import create_api
from sqlalchemy import event, text

SETTINGS = (
    "server_version",
    "shared_buffers",
    "work_mem",
    "maintenance_work_mem",
    "effective_cache_size",
    "max_connections",
    "max_parallel_workers_per_gather",
    "max_parallel_workers",
    "max_worker_processes",
    "statement_timeout",
    "jit",
)


def main(slug: str, query: str, sort: str) -> None:
    """Run the search, time its statements and explain the search statements."""
    app = create_api()
    with app.app_context():
        from invenio_communities.proxies import current_communities
        from invenio_db import db
        from invenio_rdm_records.proxies import (
            current_community_records_service,
            current_rdm_records_service,
        )

        identity = AnonymousIdentity()
        identity.provides.add(any_user)
        params = {"q": query, "sort": sort, "size": 10, "page": 1}
        engine = db.engine
        statements: list[dict[str, Any]] = []
        bodies: list[dict[str, Any]] = []

        from invenio_search.proxies import current_search_client

        client = current_search_client._get_current_object()
        search_client = client.search

        def recording_search(*args: Any, **kwargs: Any) -> Any:
            bodies.append(kwargs.get("body") or {})
            return search_client(*args, **kwargs)

        client.search = recording_search

        def before(conn, cursor, statement, parameters, context, many) -> None:
            conn.info["t0"] = time.perf_counter()

        def after(conn, cursor, statement, parameters, context, many) -> None:
            ms = (time.perf_counter() - conn.info.pop("t0")) * 1000
            sql = cursor.mogrify(statement, parameters)
            sql = sql.decode() if isinstance(sql, bytes) else sql
            statements.append({"ms": ms, "sql": sql, "rows": cursor.rowcount})

        community_id = None
        if slug != "-":
            pid = current_communities.service.record_cls.pid
            community_id = str(pid.resolve(slug).id)

        def run() -> Any:
            if community_id is None:
                return current_rdm_records_service.search(identity, params=params)
            return current_community_records_service.search(
                identity, community_id=community_id, params=params
            )

        for label in ("cold", "warm"):
            statements.clear()
            event.listen(engine, "before_cursor_execute", before)
            event.listen(engine, "after_cursor_execute", after)
            start = time.perf_counter()
            try:
                result = run()
                total = result.total
                result.to_dict()  # serialise, as the API does
            finally:
                event.remove(engine, "before_cursor_execute", before)
                event.remove(engine, "after_cursor_execute", after)
                db.session.rollback()
            ms = (time.perf_counter() - start) * 1000
            sql_ms = sum(s["ms"] for s in statements)
            print(
                f"\n== {label}: {ms:.0f} ms total, {len(statements)} statements"
                f" {sql_ms:.0f} ms in SQL, {ms - sql_ms:.0f} ms in Python;"
                f" {total} hits"
            )
            for s in statements:
                one_line = " ".join(s["sql"].split())
                print(f"{s['ms']:8.1f} ms  {one_line[:150]}")

        print("\n== search request body")
        print(json.dumps(bodies[-1] if bodies else None, indent=1, default=str))

        search = [
            s["sql"] for s in statements if "@@@" in s["sql"] or "pdb.agg(" in s["sql"]
        ]
        with engine.connect() as conn:
            for sql in search:
                if sql.startswith("SAVEPOINT"):
                    sql = sql.split("; ", 1)[1]
                print("\n== EXPLAIN (ANALYZE, BUFFERS)")
                print(" ".join(sql.split())[:2000])
                try:
                    rows = conn.execute(text("EXPLAIN (ANALYZE, BUFFERS) " + sql))
                    print("\n".join(r[0] for r in rows))
                except Exception as exc:  # report and go on with the next
                    print(f"failed: {exc}")
                conn.rollback()

            print("\n== settings")
            for name in SETTINGS:
                value = conn.execute(text(f"SHOW {name}")).scalar()
                print(f"{name:34} {value}")
            print(
                "pg_search",
                conn.execute(
                    text(
                        "SELECT extversion FROM pg_extension"
                        " WHERE extname = 'pg_search'"
                    )
                ).scalar(),
            )

            print("\n== search indexes (largest first)")
            rows = conn.execute(text("""
                    SELECT i.indexrelid::regclass AS index,
                           pg_size_pretty(pg_relation_size(i.indexrelid)) AS size,
                           pg_size_pretty(pg_relation_size(i.indrelid)) AS table,
                           c.reltuples::bigint AS rows,
                           (SELECT count(*) FROM pdb.index_segments(i.indexrelid))
                             AS segments
                    FROM pg_index i
                    JOIN pg_class c ON c.oid = i.indrelid
                    JOIN pg_class x ON x.oid = i.indexrelid
                    JOIN pg_am a ON a.oid = x.relam AND a.amname = 'bm25'
                    ORDER BY pg_relation_size(i.indexrelid) DESC
                    LIMIT 15
                    """))
            for r in rows:
                print(
                    f"{r.index}: index {r.size}, table {r.table}, "
                    f"{r.rows} rows, {r.segments} segments"
                )

            print("\n== slowest statements (pg_stat_statements)")
            try:
                rows = conn.execute(text("""
                        SELECT calls, round(mean_exec_time) AS mean_ms,
                               round(max_exec_time) AS max_ms,
                               left(regexp_replace(query, '\\s+', ' ', 'g'), 150) AS q
                        FROM pg_stat_statements
                        ORDER BY total_exec_time DESC LIMIT 15
                        """))
                for r in rows:
                    print(
                        f"{r.calls:7} calls {r.mean_ms:7} ms mean "
                        f"{r.max_ms:7} ms max  {r.q}"
                    )
            except Exception as exc:  # the extension is optional
                print(f"not available: {exc.__class__.__name__}")


if __name__ == "__main__":
    args = sys.argv[1:] + ["joss", "", "newest"][len(sys.argv) - 1 :]
    main(*args[:3])
