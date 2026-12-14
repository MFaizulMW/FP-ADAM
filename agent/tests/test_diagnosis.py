"""Tes diagnosis & kebijakan (fungsi murni, tanpa database)."""
from siakad_agent import diagnosis, policy
from siakad_agent.config import Settings

CFG = Settings(lock_root_min_age_s=30, conn_idle_min_age_s=20, tx_max_age_s=60)
T0 = "2026-12-14T03:00:00+00:00"


def waiter(i, secs=5.0, q="SELECT id FROM kelas WHERE id = $1 FOR UPDATE"):
    return {"waiting_pid": 100 + i, "application_name": "siakad-api", "waiting_s": secs, "blocked_by": [1], "query": q}


def root(pid=1, app="siakad-api", state="active", age=0.4, blocked=6, wait_event="PgSleep", q="SELECT pg_sleep($1)", state_age=None):
    return {"pid": pid, "usename": "siakad", "application_name": app, "state": state, "wait_event": wait_event,
            "backend_start": T0, "xact_start": T0, "xact_age_s": age, "state_age_s": age if state_age is None else state_age,
            "blocked_sessions": blocked, "query": q}


def idle_row(pid, app, age, usename="siakad"):
    return {"pid": pid, "usename": usename, "application_name": app, "backend_start": T0, "xact_start": T0,
            "state_age_s": age, "xact_age_s": age, "last_query": "SELECT 1"}


# ------------------------------------------------------------------ policy
def test_policy_dilindungi_dan_tidak_dikenal():
    assert not policy.check("siakad-chaos-admin", "siakad", "terminate")[0]
    assert not policy.check("siakad-panel-status", "siakad", "cancel")[0]
    assert not policy.check("psql", "siakad", "terminate")[0]            # tidak dikenal
    assert not policy.check("", "siakad", "cancel")[0]                   # tanpa nama
    assert not policy.check("siakad-api-leaky", "postgres", "terminate")[0]   # role dilindungi
    assert not policy.check("siakad-api-leaky", "monitor", "terminate")[0]


def test_policy_aturan_per_aplikasi():
    assert policy.check("siakad-api-leaky", "siakad", "terminate")[0]
    assert policy.check("siakad-job-rekonsiliasi-3", "siakad", "terminate")[0]
    assert policy.check("siakad-api", "siakad", "cancel")[0]
    assert not policy.check("siakad-api", "siakad", "terminate")[0]      # pool normal: tidak boleh diputus
    assert not policy.check("siakad-tukar-kelas-1", "siakad", "cancel")[0]
    assert not policy.check("siakad-job-update-nilai", "siakad", "terminate")[0]


# ------------------------------------------------------------------ lock
def test_lock_kontensi_tidak_ada_tindakan():
    snap = {"lock_waits": [waiter(i) for i in range(8)], "root_blockers": [root()]}
    d = diagnosis.diagnose("lock", snap, CFG)
    assert "Kontensi" in d["title"] and "kelas" in d["title"]
    assert d["proposed_actions"] == [] and d["confidence"] == "tinggi"
    assert any("PgSleep" in f for f in d["findings"])
    assert any("atomik" in r for r in d["recommendations"])


def test_lock_umur_transaksi_besar_karena_antre_bukan_macet():
    """Regresi: pemegang lock yang transaksinya 'tua' karena lama mengantre, padahal baru 0,3 dtk memegang lock."""
    snap = {"lock_waits": [waiter(i, 20) for i in range(8)], "root_blockers": [root(age=120, state_age=0.3)]}
    d = diagnosis.diagnose("lock", snap, CFG)
    assert d["title"].startswith("Kontensi") and d["proposed_actions"] == []
    assert "waktu antre" in d["cause"]


def test_lock_pemegang_macet_diusulkan_terminate():
    snap = {"lock_waits": [waiter(i, 60) for i in range(8)],
            "root_blockers": [root(7, "siakad-job-rekonsiliasi-1", "idle in transaction", 120, 8, None, "UPDATE pembayaran ...")]}
    d = diagnosis.diagnose("lock", snap, CFG)
    (p,) = d["proposed_actions"]
    assert d["title"].startswith("Sesi macet") and p["kind"] == "terminate" and p["pid"] == 7 and p["allowed"]
    assert p["expect_state"] == "idle in transaction" and p["age_field"] == "state_age_s"


def test_lock_pemegang_aktif_lama_diusulkan_cancel():
    snap = {"lock_waits": [waiter(1, 60)], "root_blockers": [root(9, "siakad-api", "active", 45, 1, None, "SELECT ...")]}
    (p,) = diagnosis.diagnose("lock", snap, CFG)["proposed_actions"]
    assert p["kind"] == "cancel" and p["allowed"]


def test_lock_api_idle_in_tx_diusulkan_tapi_tidak_diizinkan():
    snap = {"lock_waits": [waiter(1, 60)], "root_blockers": [root(9, "siakad-api", "idle in transaction", 90, 1, None, "SELECT ...")]}
    (p,) = diagnosis.diagnose("lock", snap, CFG)["proposed_actions"]
    assert p["kind"] == "terminate" and p["allowed"] is False and "cancel" in p["policy"]


def test_lock_tanpa_antrean_dan_tanpa_akar():
    assert diagnosis.diagnose("lock", {"lock_waits": []}, CFG)["confidence"] == "rendah"
    d = diagnosis.diagnose("lock", {"lock_waits": [waiter(1)], "root_blockers": []}, CFG)
    assert "deadlock" in d["cause"] and d["proposed_actions"] == []


# ------------------------------------------------------------------ connection
def conn_snap(n_leak=76, n_active=3, n_api_idle_tx=0):
    rows = [{"state": "idle in transaction", "application_name": "siakad-api-leaky", "usename": "siakad", "sessions": n_leak},
            {"state": "active", "application_name": "siakad-api", "usename": "siakad", "sessions": n_active}]
    idle = [idle_row(1000 + i, "siakad-api-leaky", 15 + i) for i in range(n_leak)]          # 15..90 dtk
    idle += [idle_row(2000 + i, "siakad-api", 300) for i in range(n_api_idle_tx)]
    if n_api_idle_tx:
        rows.append({"state": "idle in transaction", "application_name": "siakad-api", "usename": "siakad", "sessions": n_api_idle_tx})
    return {"database": [{"max_connections": 100, "client_connections": n_leak + n_active + n_api_idle_tx}],
            "connections_by_state": rows, "idle_in_tx": idle}


def test_connection_kebocoran_terminate_hanya_yang_melewati_ambang():
    d = diagnosis.diagnose("connection", conn_snap(), CFG)
    assert d["title"].startswith("Kebocoran koneksi") and d["confidence"] == "tinggi"
    assert "siakad-api-leaky" in d["cause"]
    ages = [p["age_s"] for p in d["proposed_actions"]]
    assert all(a >= 20 for a in ages) and len(ages) == 71          # 15..19 dtk (5 sesi) belum melewati ambang 20
    assert ages == sorted(ages, reverse=True)                      # yang terlama didahulukan
    assert all(p["kind"] == "terminate" and p["allowed"] for p in d["proposed_actions"])


def test_connection_api_idle_in_tx_tidak_diusulkan_tapi_dilaporkan():
    d = diagnosis.diagnose("connection", conn_snap(n_leak=10, n_api_idle_tx=4), CFG)
    assert all(p["application_name"] == "siakad-api-leaky" for p in d["proposed_actions"])
    assert any("siakad-api x4" in f for f in d["findings"])


def test_connection_dominan_active_dan_idle():
    active = {"database": [{"max_connections": 100, "client_connections": 90}],
              "connections_by_state": [{"state": "active", "application_name": "siakad-api", "usename": "siakad", "sessions": 80}],
              "top_queries_mean": [{"query": "SELECT * FROM krs", "mean_ms": 4000}]}
    d = diagnosis.diagnose("connection", active, CFG)
    assert "query aktif" in d["title"] and d["proposed_actions"] == []
    idle = {"database": [{"max_connections": 100, "client_connections": 90}],
            "connections_by_state": [{"state": "idle", "application_name": "x", "usename": "siakad", "sessions": 85}]}
    assert "idle" in diagnosis.diagnose("connection", idle, CFG)["title"]


# ------------------------------------------------------------------ transaction
def tx_row(pid=5, app="siakad-job-rekonsiliasi-1", state="idle in transaction", age=90, tables=("pembayaran",), state_age=None):
    return {"pid": pid, "usename": "siakad", "application_name": app, "state": state, "backend_start": T0, "xact_start": T0,
            "xact_age_s": age, "state_age_s": age if state_age is None else state_age, "locked_tables": list(tables),
            "query": "SELECT id FROM pembayaran FOR UPDATE"}


def test_transaction_panjang_job_diusulkan_terminate():
    snap = {"oldest_transactions": [tx_row()], "root_blockers": [root(5, blocked=3)]}
    d = diagnosis.diagnose("transaction", snap, CFG)
    (p,) = d["proposed_actions"]
    assert p["kind"] == "terminate" and p["allowed"] and "pembayaran" in d["cause"]
    assert any("menahan 3 sesi" in f for f in d["findings"])
    assert any("di luar transaksi" in r for r in d["recommendations"])


def test_transaction_panjang_tapi_aktif_atau_baru_diam_tidak_ditindak():
    snap = {"oldest_transactions": [tx_row(state="active", age=300, state_age=0.2),            # banyak query pendek
                                    tx_row(pid=6, state="idle in transaction", age=300, state_age=3)]}   # baru diam 3 dtk
    d = diagnosis.diagnose("transaction", snap, CFG)
    assert d["proposed_actions"] == [] and any("tidak ada tindakan otomatis" in f for f in d["findings"])


def test_transaction_query_aktif_sangat_lama_dibatalkan():
    snap = {"oldest_transactions": [tx_row(app="siakad-job-rekonsiliasi-2", state="active", age=200, state_age=150)]}
    (p,) = diagnosis.diagnose("transaction", snap, CFG)["proposed_actions"]
    assert p["kind"] == "cancel" and p["age_field"] == "state_age_s" and p["allowed"]


def test_transaction_di_bawah_ambang_dan_aplikasi_tak_dikenal():
    d = diagnosis.diagnose("transaction", {"oldest_transactions": [tx_row(age=20)]}, CFG)
    assert d["confidence"] == "rendah" and d["proposed_actions"] == []
    d = diagnosis.diagnose("transaction", {"oldest_transactions": [tx_row(app="dbeaver")]}, CFG)
    (p,) = d["proposed_actions"]
    assert p["allowed"] is False and "tidak dikenal" in p["policy"]


# ------------------------------------------------------------------ umum
def test_snapshot_gagal_dan_kategori_belum_didukung():
    d = diagnosis.diagnose("lock", {"error": "tidak bisa konek ke database: too many clients"}, CFG)
    assert "gagal" in d["title"] and d["proposed_actions"] == []
    d = diagnosis.diagnose("kategori-fiktif", {}, CFG)
    assert "Belum ada modul" in d["title"] and d["proposed_actions"] == []
    assert diagnosis.render(d)[0].startswith("DIAGNOSIS [kategori-fiktif]")
