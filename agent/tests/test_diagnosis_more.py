"""Tes diagnosis kategori slow_query, temp_file/resource, bloat, deadlock, cache, availability (tanpa database)."""
from siakad_agent import diagnosis, plans
from siakad_agent.config import Settings

CFG = Settings(tx_max_age_s=60)

PLAN_NIM = """Seq Scan on mahasiswa  (cost=0.00..1450.00 rows=1 width=60)
  Filter: ((nim)::text = ($1)::text)""".splitlines()
PLAN_ILIKE = """Limit  (cost=1500.0..1500.1 rows=20 width=60)
  ->  Sort  (cost=1500.0..1500.2 rows=130 width=60)
        ->  Seq Scan on mahasiswa m  (cost=0.00..1450.00 rows=130 width=60)
              Filter: ((nama)::text ~~* ('%'::text || ($1)::text))""".splitlines()


def q(qid, query, mean=900.0, calls=50, total=45000.0, temp=0, read=0):
    return {"queryid": qid, "username": "siakad", "calls": calls, "total_ms": total, "mean_ms": mean, "max_ms": mean * 3,
            "rows": 1, "shared_blks_read": read, "temp_blks_written": temp, "query": query}


def explained(qid, lines, query="SELECT ..."):
    return {"queryid": qid, "mean_ms": 900.0, "calls": 50, "temp_blks_written": 0, "query": query, "plan": "\n".join(lines), **plans.parse_plan(lines)}


# ------------------------------------------------------------------ slow_query
def test_slow_query_index_hilang_disarankan_create_index():
    snap = {"top_queries_mean": [q("1", "SELECT * FROM mahasiswa WHERE nim = $1")],
            "explain": [explained("1", PLAN_NIM)],
            "scanned_tables": {"mahasiswa": {"n_live_tup": 50000, "indexes": ["CREATE UNIQUE INDEX mahasiswa_pkey ON public.mahasiswa USING btree (id)"]}}}
    d = diagnosis.diagnose("slow_query", snap, CFG)
    assert d["title"] == "Query lambat akibat Seq Scan pada mahasiswa" and d["confidence"] == "tinggi"
    assert any("tidak ada index" in f and "nim" in f for f in d["findings"])
    assert any("CREATE INDEX CONCURRENTLY idx_mahasiswa_nim ON mahasiswa (nim);" in r for r in d["recommendations"])
    assert d["proposed_actions"] == []


def test_slow_query_ilike_disarankan_trigram_dan_index_yang_ada_dikenali():
    snap = {"top_queries_mean": [q("2", "SELECT * FROM mahasiswa WHERE nama ILIKE $1")], "explain": [explained("2", PLAN_ILIKE)],
            "scanned_tables": {"mahasiswa": {"n_live_tup": 50000, "indexes": []}}}
    d = diagnosis.diagnose("slow_query", snap, CFG)
    assert any("USING gin (nama gin_trgm_ops)" in r for r in d["recommendations"])
    snap["scanned_tables"]["mahasiswa"]["indexes"] = ["CREATE INDEX idx_nama ON public.mahasiswa USING gin (nama gin_trgm_ops)"]
    d = diagnosis.diagnose("slow_query", snap, CFG)
    assert d["confidence"] == "sedang" and any("sudah ada index" in f for f in d["findings"])


def test_slow_query_tanpa_seq_scan_atau_tanpa_explain():
    d = diagnosis.diagnose("slow_query", {"top_queries_mean": [q("3", "SELECT 1")], "explain": [{"queryid": "3", "error": "dilewati: bukan satu pernyataan SELECT"}]}, CFG)
    assert d["confidence"] == "rendah" and any("EXPLAIN tidak tersedia" in f for f in d["findings"])
    assert diagnosis.diagnose("slow_query", {}, CFG)["confidence"] == "rendah"


# ------------------------------------------------------------------ temp_file / resource
def test_temp_file_query_berat_terdeteksi():
    heavy = q("9", "SELECT prodi, avg(ipk) FROM krs JOIN nilai ... GROUP BY 1", mean=11000.0, calls=5, total=55000.0, temp=230000)   # ~1,8 GB
    snap = {"database": [{"temp_files": 12, "temp_bytes": 1.8e9}], "top_queries_total": [heavy],
            "settings": [{"name": "work_mem", "setting": "4096", "unit": "kB"}],
            "explain": [explained("9", ["HashAggregate  (cost=1.0..9.0 rows=88000 width=8)", "  ->  Seq Scan on nilai  (cost=0.00..42000.00 rows=2000000 width=8)"])]}
    for cat in ("temp_file", "resource"):
        d = diagnosis.diagnose(cat, snap, CFG)
        assert d["confidence"] == "tinggi" and "work_mem" in d["cause"] and any("HashAggregate" in f for f in d["findings"])
        assert any("materialized view" in r for r in d["recommendations"]) and d["proposed_actions"] == []
    assert diagnosis.diagnose("temp_file", snap, CFG)["title"].startswith("Query berat")
    assert diagnosis.diagnose("resource", snap, CFG)["title"].startswith("CPU tinggi")


def test_resource_tanpa_temp_file_besar():
    d = diagnosis.diagnose("resource", {"top_queries_total": [q("5", "SELECT 1", temp=0)]}, CFG)
    assert d["confidence"] == "rendah" and any("total waktu terbesar" in f for f in d["findings"])


# ------------------------------------------------------------------ bloat
def bloat_row(name="public.nilai", dead=33.0, opts=None):
    return {"table_name": name, "n_live_tup": 1_900_000, "n_dead_tup": 940_000, "dead_pct": dead, "last_autovacuum": None,
            "total_bytes": 401_000_000, "reloptions": opts}


def test_bloat_autovacuum_dimatikan():
    snap = {"table_stats": [bloat_row(opts=["autovacuum_enabled=false"])], "connections_by_state": [{"application_name": "siakad-job-update-nilai", "state": "active", "sessions": 1}]}
    d = diagnosis.diagnose("bloat", snap, CFG)
    assert d["title"] == "Table bloat pada nilai" and d["confidence"] == "tinggi" and "dimatikan" in d["cause"]
    assert any("RESET (autovacuum_enabled)" in r for r in d["recommendations"])
    assert any("VACUUM (ANALYZE) nilai" in r for r in d["recommendations"]) and d["proposed_actions"] == []
    assert any("siakad-job-update-nilai" in f for f in d["findings"])


def test_bloat_ditahan_transaksi_lama_dan_tidak_ada_bloat():
    snap = {"table_stats": [bloat_row()], "oldest_transactions": [{"xact_age_s": 200}]}
    d = diagnosis.diagnose("bloat", snap, CFG)
    assert d["confidence"] == "sedang" and "xmin" in d["cause"]
    snap = {"table_stats": [bloat_row(dead=3.0)]}
    assert diagnosis.diagnose("bloat", snap, CFG)["confidence"] == "rendah"


# ------------------------------------------------------------------ deadlock, cache, availability
def test_deadlock_dengan_dan_tanpa_bukti_query():
    snap = {"database": [{"deadlocks": 14}], "top_queries_total": [q("7", "SELECT id FROM kelas WHERE id = ANY($1) FOR UPDATE")],
            "connections_by_state": [{"application_name": "siakad-tukar-kelas-2", "state": "active", "sessions": 2}]}
    d = diagnosis.diagnose("deadlock", snap, CFG)
    assert d["confidence"] == "sedang" and "urutan berlawanan" in d["cause"] and any("ORDER BY id" in r for r in d["recommendations"])
    assert diagnosis.diagnose("deadlock", {"database": [{"deadlocks": 1}]}, CFG)["confidence"] == "rendah"


def test_cache_rendah_karena_seq_scan():
    snap = {"database": [{"cache_hit_pct": 82.0}], "top_queries_total": [q("1", "SELECT ...", read=900000)],
            "explain": [explained("1", PLAN_NIM)]}
    d = diagnosis.diagnose("cache", snap, CFG)
    assert d["confidence"] == "sedang" and any("Seq Scan pada mahasiswa" in f for f in d["findings"])


def test_availability_dari_pesan_error_snapshot():
    d = diagnosis.diagnose("availability", {"error": "tidak bisa konek ke database: FATAL: remaining connection slots are reserved for roles with privileges of the pg_use_reserved_connections role"}, CFG)
    assert "slot koneksi habis" in d["title"] and d["confidence"] == "tinggi"
    d = diagnosis.diagnose("availability", {"error": "tidak bisa konek ke database: connection refused"}, CFG)
    assert d["title"] == "Database tidak dapat dijangkau"
    d = diagnosis.diagnose("availability", {"database": [{"client_connections": 20, "max_connections": 100}]}, CFG)
    assert "jalur pemantauan" in d["title"]


def test_semua_kategori_alert_tim_b_punya_diagnoser():
    for cat in ("slow_query", "lock", "connection", "availability", "transaction", "deadlock", "temp_file", "resource", "bloat", "cache"):
        assert cat in diagnosis.DIAGNOSERS, cat
