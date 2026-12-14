"""Tes EXPLAIN & bloat terhadap PostgreSQL sungguhan.

    AGENT_TEST_DSN=postgresql://agent:agent@localhost:5432/siakad AGENT_TEST_RESET_STATS=1 pytest tests/test_diagnosis_db.py

PERHATIAN: tes slow query memanggil pg_stat_statements_reset() (agar query uji menjadi yang teratas), sehingga hanya jalan bila
AGENT_TEST_RESET_STATS=1. Tes membuat dan menghapus tabel agent_test_big / agent_test_bloat.
"""
import os
import time

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from siakad_agent import diagnosis, snapshot
from siakad_agent.config import Settings

DSN = os.environ.get("AGENT_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="AGENT_TEST_DSN tidak diisi")


def _app(autocommit=True):
    d = conninfo_to_dict(DSN)
    d.update(user="siakad", password=os.environ.get("AGENT_TEST_APP_PASSWORD", "siakad"))
    return psycopg.connect(make_conninfo(**d), autocommit=autocommit, application_name="siakad-api")


@pytest.mark.skipif(os.environ.get("AGENT_TEST_RESET_STATS") != "1", reason="mereset pg_stat_statements; set AGENT_TEST_RESET_STATS=1")
def test_explain_menemukan_seq_scan_dan_index_hilang():
    with _app() as c:
        c.execute("DROP TABLE IF EXISTS agent_test_big")
        c.execute("CREATE TABLE agent_test_big (id serial PRIMARY KEY, nim text, nama text)")
        c.execute("INSERT INTO agent_test_big (nim, nama) SELECT '2023' || lpad(g::text, 6, '0'), 'Nama ' || g FROM generate_series(1, 60000) g")
        c.execute("SELECT pg_stat_statements_reset()")
        for i in range(8):
            c.execute("SELECT id FROM agent_test_big WHERE nim = %s", (f"2023{i:06d}",)).fetchall()
        c.execute("SELECT id FROM agent_test_big WHERE nama ILIKE %s", ("%999%",)).fetchall()
    time.sleep(1.5)  # beri waktu statistik n_live_tup dikirim
    try:
        snap = snapshot.take_snapshot(DSN)
        assert snap["error"] is None and snap["section_errors"] == {}, snap["section_errors"]
        ex = [e for e in snap["explain"] if "agent_test_big" in (e.get("query") or "")]
        assert ex and any(s["table"] == "agent_test_big" for e in ex for s in e["seq_scans"])
        assert snap["scanned_tables"]["agent_test_big"]["n_live_tup"] >= 50000
        d = diagnosis.diagnose("slow_query", snap, Settings())
        assert "agent_test_big" in d["title"], d["title"]
        recs = "\n".join(d["recommendations"])
        assert "CREATE INDEX CONCURRENTLY idx_agent_test_big_nim ON agent_test_big (nim);" in recs or "gin_trgm_ops" in recs, recs
        assert d["proposed_actions"] == []
    finally:
        with _app() as c:
            c.execute("DROP TABLE IF EXISTS agent_test_big")


def test_bloat_autovacuum_dimatikan_terdeteksi():
    with _app() as c:
        c.execute("DROP TABLE IF EXISTS agent_test_bloat")
        c.execute("CREATE TABLE agent_test_bloat (id int PRIMARY KEY, v int) WITH (autovacuum_enabled = false)")
        c.execute("INSERT INTO agent_test_bloat SELECT g, 0 FROM generate_series(1, 30000) g")
        c.execute("UPDATE agent_test_bloat SET v = v + 1")
        c.execute("UPDATE agent_test_bloat SET v = v + 1")
    time.sleep(2.0)
    try:
        snap = snapshot.take_snapshot(DSN)
        rows = [t for t in snap["table_stats"] if t["table_name"].endswith("agent_test_bloat")]
        assert rows and rows[0]["dead_pct"] >= 20 and "autovacuum_enabled=false" in rows[0]["reloptions"]
        snap["table_stats"] = rows  # fokus pada tabel uji (di DB nyata tabel lain bisa lebih besar)
        d = diagnosis.diagnose("bloat", snap, Settings())
        assert d["title"] == "Table bloat pada agent_test_bloat" and d["confidence"] == "tinggi" and "dimatikan" in d["cause"]
    finally:
        with _app() as c:
            c.execute("DROP TABLE IF EXISTS agent_test_bloat")
