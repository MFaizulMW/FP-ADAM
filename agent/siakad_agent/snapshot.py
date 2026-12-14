"""Snapshot kondisi PostgreSQL saat alert: sesi, lock, query teratas, statistik DB & tabel.

Dibaca lewat role `agent` (pg_monitor). Tiap bagian dijalankan terpisah: satu bagian yang gagal
(mis. ekstensi tidak ada) tidak menggagalkan yang lain, dan koneksi yang gagal dicatat sebagai
`error` supaya insiden tetap tersimpan walau DB sedang penuh/mati.
"""
import re
import time
from collections import Counter
from datetime import datetime, timezone

import psycopg
from psycopg.rows import dict_row

from . import plans
from .config import settings

# Sesi milik agen & exporter dikecualikan dari statistik supaya tidak mengotori diagnosis.
_OWN_ROLES = "('agent', 'monitor')"

SECTIONS: dict[str, str] = {
    # ---- ringkasan database ----
    "database": """
        SELECT current_setting('max_connections')::int AS max_connections,
               (SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend') AS client_connections,
               d.numbackends, d.xact_commit, d.xact_rollback, d.blks_read, d.blks_hit,
               round(100.0 * d.blks_hit / nullif(d.blks_hit + d.blks_read, 0), 2) AS cache_hit_pct,
               d.deadlocks, d.temp_files, d.temp_bytes
        FROM pg_stat_database d WHERE d.datname = current_database()
    """,
    # ---- sesi: ringkasan per state/aplikasi, lalu daftar sesi yang tidak idle ----
    "connections_by_state": """
        SELECT coalesce(state, '(none)') AS state, application_name, usename, count(*) AS sessions,
               round(max(extract(epoch FROM now() - xact_start))::numeric, 1)   AS max_xact_age_s,
               round(max(extract(epoch FROM now() - state_change))::numeric, 1) AS max_state_age_s
        FROM pg_stat_activity
        WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()
        GROUP BY 1, 2, 3 ORDER BY sessions DESC LIMIT 30
    """,
    "active_sessions": """
        SELECT pid, usename, application_name, state, wait_event_type, wait_event, backend_start, xact_start,
               round(extract(epoch FROM now() - xact_start)::numeric, 1)   AS xact_age_s,
               round(extract(epoch FROM now() - state_change)::numeric, 1) AS state_age_s,
               round(extract(epoch FROM now() - query_start)::numeric, 1)  AS query_age_s,
               pg_blocking_pids(pid) AS blocked_by,
               left(query, 300) AS query
        FROM pg_stat_activity
        WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()
          AND state IS DISTINCT FROM 'idle'
        ORDER BY xact_start NULLS LAST LIMIT 30
    """,
    # ---- bahan diagnosis connection & transaction ----
    "idle_in_tx": """
        SELECT pid, usename, application_name, backend_start, xact_start,
               round(extract(epoch FROM now() - state_change)::numeric, 1) AS state_age_s,
               round(extract(epoch FROM now() - xact_start)::numeric, 1)   AS xact_age_s,
               left(query, 200) AS last_query
        FROM pg_stat_activity
        WHERE backend_type = 'client backend' AND pid <> pg_backend_pid() AND state = 'idle in transaction'
        ORDER BY state_change LIMIT 300
    """,
    "oldest_transactions": """
        SELECT a.pid, a.usename, a.application_name, a.state, a.backend_start, a.xact_start,
               round(extract(epoch FROM now() - a.xact_start)::numeric, 1)   AS xact_age_s,
               round(extract(epoch FROM now() - a.state_change)::numeric, 1) AS state_age_s,
               a.wait_event_type, a.wait_event,
               (SELECT array_agg(DISTINCT c.relname::text)
                  FROM pg_locks l JOIN pg_class c ON c.oid = l.relation
                 WHERE l.pid = a.pid AND l.granted AND l.locktype = 'relation'
                   AND c.relkind = 'r' AND c.relnamespace = 'public'::regnamespace) AS locked_tables,
               left(a.query, 300) AS query
        FROM pg_stat_activity a
        WHERE a.backend_type = 'client backend' AND a.pid <> pg_backend_pid() AND a.xact_start IS NOT NULL
        ORDER BY a.xact_start LIMIT 10
    """,
    # ---- lock: siapa menunggu, siapa pemegang utama (root blocker), dan isi pg_locks ----
    "lock_waits": """
        SELECT a.pid AS waiting_pid, a.usename, a.application_name, a.wait_event_type, a.wait_event,
               round(extract(epoch FROM now() - a.query_start)::numeric, 1) AS waiting_s,
               pg_blocking_pids(a.pid) AS blocked_by,
               left(a.query, 300) AS query
        FROM pg_stat_activity a
        WHERE cardinality(pg_blocking_pids(a.pid)) > 0
        ORDER BY a.query_start LIMIT 30
    """,
    "root_blockers": """
        WITH RECURSIVE edges AS (
            SELECT pid AS waiter, unnest(pg_blocking_pids(pid)) AS blocker
            FROM pg_stat_activity WHERE cardinality(pg_blocking_pids(pid)) > 0
        ), tree AS (
            -- akar = pemblokir yang sendiri tidak sedang menunggu; turunannya = seluruh antrean di belakangnya
            SELECT blocker AS root, waiter FROM edges WHERE blocker NOT IN (SELECT waiter FROM edges)
            UNION
            SELECT t.root, e.waiter FROM tree t JOIN edges e ON e.blocker = t.waiter
        ), roots AS (
            SELECT root AS pid, count(DISTINCT waiter) AS blocked_sessions FROM tree GROUP BY root
        )
        SELECT a.pid, a.usename, a.application_name, a.state, a.wait_event_type, a.wait_event,
               a.backend_start, a.xact_start,
               round(extract(epoch FROM now() - a.xact_start)::numeric, 1)   AS xact_age_s,
               round(extract(epoch FROM now() - a.state_change)::numeric, 1) AS state_age_s,
               r.blocked_sessions, left(a.query, 300) AS query
        FROM roots r JOIN pg_stat_activity a ON a.pid = r.pid
        ORDER BY r.blocked_sessions DESC LIMIT 10
    """,
    "locks_waiting": """
        SELECT l.pid, l.locktype, l.mode,
               CASE WHEN l.relation IS NOT NULL THEN l.relation::regclass::text END AS relation,
               l.transactionid::text AS transactionid
        FROM pg_locks l WHERE NOT l.granted ORDER BY l.pid LIMIT 50
    """,
    "locks_summary": """
        SELECT locktype, mode, granted, count(*) AS n
        FROM pg_locks GROUP BY 1, 2, 3 ORDER BY n DESC LIMIT 20
    """,
    # ---- query teratas dari pg_stat_statements ----
    "top_queries_total": f"""
        SELECT queryid::text, userid::regrole::text AS username, calls,
               round(total_exec_time::numeric, 1) AS total_ms,
               round(mean_exec_time::numeric, 1)  AS mean_ms,
               round(max_exec_time::numeric, 1)   AS max_ms,
               rows, shared_blks_read, temp_blks_written, left(query, 500) AS query
        FROM pg_stat_statements
        WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
          AND userid NOT IN (SELECT oid FROM pg_roles WHERE rolname IN {_OWN_ROLES})
        ORDER BY total_exec_time DESC LIMIT %(n)s
    """,
    "top_queries_mean": f"""
        SELECT queryid::text, userid::regrole::text AS username, calls,
               round(total_exec_time::numeric, 1) AS total_ms,
               round(mean_exec_time::numeric, 1)  AS mean_ms,
               round(max_exec_time::numeric, 1)   AS max_ms,
               rows, shared_blks_read, temp_blks_written, left(query, 500) AS query
        FROM pg_stat_statements
        WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
          AND userid NOT IN (SELECT oid FROM pg_roles WHERE rolname IN {_OWN_ROLES})
          AND calls >= 5
        ORDER BY mean_exec_time DESC LIMIT %(n)s
    """,
    # ---- tabel: dead tuple / vacuum ----
    "table_stats": """
        SELECT s.schemaname || '.' || s.relname AS table_name, s.n_live_tup, s.n_dead_tup,
               round(100.0 * s.n_dead_tup / nullif(s.n_live_tup + s.n_dead_tup, 0), 1) AS dead_pct,
               s.last_autovacuum, s.last_vacuum, s.last_autoanalyze,
               pg_total_relation_size(s.relid) AS total_bytes,
               c.reloptions
        FROM pg_stat_user_tables s JOIN pg_class c ON c.oid = s.relid
        ORDER BY s.n_dead_tup DESC LIMIT 10
    """,
    "settings": """
        SELECT name, setting, unit FROM pg_settings
        WHERE name IN ('max_connections', 'reserved_connections', 'superuser_reserved_connections', 'work_mem',
                       'shared_buffers', 'statement_timeout', 'idle_in_transaction_session_timeout',
                       'autovacuum', 'deadlock_timeout')
        ORDER BY name
    """,
}


_SELECT_RE = re.compile(r"^\s*(select|with)\b", re.I)
_EXPLAIN_MAX = 4  # jumlah query yang di-EXPLAIN per snapshot


def _explain_section(conn, snap: dict):
    """EXPLAIN (GENERIC_PLAN) untuk query terlambat/berat: tidak menjalankan query, hanya SELECT, transaksi read-only.

    Mengisi snap["explain"] (rencana + Seq Scan besar + node berat) dan snap["scanned_tables"] (jumlah baris & index tabel yang di-Seq Scan).
    """
    seen, cands = set(), []
    for key in ("top_queries_mean", "top_queries_total"):
        for r in snap.get(key) or []:
            if r["queryid"] not in seen:
                seen.add(r["queryid"])
                cands.append(r)
    out = []
    for r in cands[:_EXPLAIN_MAX]:
        item = {"queryid": r["queryid"], "mean_ms": r["mean_ms"], "calls": r["calls"], "temp_blks_written": r["temp_blks_written"], "query": r["query"]}
        row = conn.execute(
            "SELECT query FROM pg_stat_statements WHERE queryid = %s::bigint "
            "AND dbid = (SELECT oid FROM pg_database WHERE datname = current_database()) LIMIT 1",
            (r["queryid"],),
        ).fetchone()
        full = (row or {}).get("query") or ""
        body = full.strip().rstrip(";")
        if not _SELECT_RE.match(body) or ";" in body:
            item["error"] = "dilewati: bukan satu pernyataan SELECT"
            out.append(item)
            continue
        try:
            with conn.transaction():
                conn.execute("SET LOCAL statement_timeout = '3s'")
                conn.execute("SET LOCAL transaction_read_only = on")
                lines = [list(x.values())[0] for x in conn.execute("EXPLAIN (GENERIC_PLAN) " + body).fetchall()]
            item["plan"] = "\n".join(lines)[:3000]
            item.update(plans.parse_plan(lines))
        except psycopg.Error as e:
            item["error"] = str(e).strip().splitlines()[0]
        out.append(item)
    snap["explain"] = out

    tables = sorted({sc["table"].split(".")[-1] for it in out for sc in it.get("seq_scans", [])})
    scanned = {}
    if tables:
        for r in conn.execute("SELECT relname, n_live_tup FROM pg_stat_user_tables WHERE relname = ANY(%s)", (tables,)).fetchall():
            scanned[r["relname"]] = {"n_live_tup": r["n_live_tup"], "indexes": []}
        for r in conn.execute("SELECT tablename, indexdef FROM pg_indexes WHERE schemaname = 'public' AND tablename = ANY(%s)", (tables,)).fetchall():
            scanned.setdefault(r["tablename"], {"n_live_tup": None, "indexes": []})["indexes"].append(r["indexdef"])
    snap["scanned_tables"] = scanned


def take_snapshot(dsn: str | None = None) -> dict:
    """Ambil snapshot (fungsi sinkron; dipanggil lewat asyncio.to_thread)."""
    t0 = time.monotonic()
    snap: dict = {"taken_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "ok": False, "error": None, "section_errors": {}}
    try:
        conn = psycopg.connect(
            dsn or settings.db_dsn,
            connect_timeout=settings.connect_timeout_s,
            autocommit=True,
            row_factory=dict_row,
            application_name="siakad-agent",
            client_encoding="UTF8",
            options=f"-c statement_timeout={settings.statement_timeout_ms} -c lock_timeout=2000 -c idle_in_transaction_session_timeout=10000",
        )
    except psycopg.Error as e:
        snap["error"] = f"tidak bisa konek ke database: {str(e).strip()}"
        snap["duration_s"] = round(time.monotonic() - t0, 2)
        return snap

    with conn:
        for name, sql in SECTIONS.items():
            try:
                snap[name] = conn.execute(sql, {"n": settings.top_n}).fetchall()
            except psycopg.Error as e:
                snap["section_errors"][name] = str(e).strip().splitlines()[0]
                snap[name] = []
        try:
            _explain_section(conn, snap)
        except psycopg.Error as e:
            snap["section_errors"]["explain"] = str(e).strip().splitlines()[0]
            snap.setdefault("explain", [])
            snap.setdefault("scanned_tables", {})
    snap["ok"] = not snap["section_errors"]
    snap["duration_s"] = round(time.monotonic() - t0, 2)
    return snap


def ping(dsn: str | None = None) -> dict:
    """Cek cepat: bisa login sebagai role agent dan melihat pg_stat_activity?"""
    try:
        with psycopg.connect(dsn or settings.db_dsn, connect_timeout=settings.connect_timeout_s, autocommit=True, row_factory=dict_row) as c:
            row = c.execute(
                "SELECT current_user AS usr, "
                "pg_has_role(current_user, 'pg_monitor', 'member') AS pg_monitor, "
                "pg_has_role(current_user, 'pg_signal_backend', 'member') AS pg_signal_backend, "
                "pg_has_role(current_user, 'pg_use_reserved_connections', 'member') AS pg_use_reserved_connections"
            ).fetchone()
            return {"ok": True, **row}
    except psycopg.Error as e:
        return {"ok": False, "error": str(e).strip()}


def summarize(snap: dict) -> list[str]:
    """Ringkasan beberapa baris untuk log agen."""
    if snap.get("error"):
        return [f"snapshot GAGAL: {snap['error']}"]
    lines = []
    db = (snap.get("database") or [{}])[0]
    lines.append(
        f"koneksi {db.get('client_connections')}/{db.get('max_connections')} | deadlock {db.get('deadlocks')} | "
        f"temp {db.get('temp_files')} file / {(db.get('temp_bytes') or 0) / 1e6:.0f} MB | cache hit {db.get('cache_hit_pct')}%"
    )
    states = Counter()
    for r in snap.get("connections_by_state", []):
        states[r["state"]] += r["sessions"]
    if states:
        lines.append("sesi per state: " + ", ".join(f"{k}={v}" for k, v in states.most_common()))
    lines.append(f"sesi menunggu lock: {len(snap.get('lock_waits', []))}")
    for b in snap.get("root_blockers", [])[:3]:
        q = (b["query"] or "").replace("\n", " ")[:80]
        lines.append(
            f"  root blocker pid={b['pid']} app={b['application_name']} state={b['state']} "
            f"xact={b['xact_age_s']}s memblokir {b['blocked_sessions']} sesi | {q}"
        )
    for q in snap.get("top_queries_total", [])[:3]:
        lines.append(f"  top query total={q['total_ms']}ms mean={q['mean_ms']}ms calls={q['calls']} | {(q['query'] or '').replace(chr(10), ' ')[:80]}")
    dead = [t for t in snap.get("table_stats", []) if (t.get("dead_pct") or 0) > 5
            and (t.get("n_live_tup") or 0) + (t.get("n_dead_tup") or 0) >= 10_000]  # abaikan tabel kecil
    for t in dead[:2]:
        lines.append(f"  dead tuple {t['table_name']}: {t['dead_pct']}% ({t['n_dead_tup']} baris)")
    if snap.get("section_errors"):
        lines.append("bagian gagal: " + "; ".join(f"{k}: {v}" for k, v in snap["section_errors"].items()))
    lines.append(f"snapshot selesai dalam {snap.get('duration_s')} dtk")
    return lines
