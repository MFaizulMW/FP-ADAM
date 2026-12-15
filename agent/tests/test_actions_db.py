"""Tes alat diagnosis + tindakan terhadap PostgreSQL sungguhan (sesi korban dibuat lewat role siakad).

    AGENT_TEST_DSN=postgresql://agent:agent@localhost:5432/siakad pytest tests/test_actions_db.py

Role agent_reader: AGENT_TEST_READER_DSN (bawaan: password agent_reader pada host yang sama).
Aman dijalankan: hanya menghentikan sesi buatan tes (application_name uji) dan membuat/menghapus tabel agent_test_lock.
Dilewati kecuali AGENT_TEST_DSN diisi. Password role siakad: AGENT_TEST_APP_PASSWORD (bawaan: siakad).
"""
import os
import threading
import time

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from siakad_agent import actions, tools
from siakad_agent.config import Settings

DSN = os.environ.get("AGENT_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="AGENT_TEST_DSN tidak diisi")


def _reader_dsn():
    d = conninfo_to_dict(DSN)
    d.update(user="agent_reader", password="agent_reader")
    return os.environ.get("AGENT_TEST_READER_DSN") or make_conninfo(**d)


def _lihat(*alat):
    """Panggil alat seperti yang dilakukan LLM; kembalikan sesi yang terlihat."""
    box = tools.Toolbox(_reader_dsn())
    try:
        for a in alat:
            teks, gagal = box.run(a, {})
            assert not gagal, teks
        return box.seen
    finally:
        box.close()


def _minta(kind, app, cfg, seen, pid=None):
    return tools.build_proposals([{"kind": kind, "pid": pid, "application_name": app, "reason": "uji"}], seen, cfg)


def _app_dsn():
    d = conninfo_to_dict(DSN)
    d.update(user="siakad", password=os.environ.get("AGENT_TEST_APP_PASSWORD", "siakad"))
    return make_conninfo(**d)


def _victim(app, autocommit=False):
    c = psycopg.connect(_app_dsn(), application_name=app, autocommit=autocommit)
    return c


def _alive(app):
    with psycopg.connect(DSN, autocommit=True) as c:
        return c.execute("SELECT count(*) FROM pg_stat_activity WHERE application_name = %s", (app,)).fetchone()[0] > 0


@pytest.fixture
def cfg(tmp_path):
    return Settings(db_dsn=DSN, data_dir=tmp_path, conn_idle_min_age_s=1, tx_max_age_s=1, lock_root_min_age_s=1)


def test_koneksi_bocor_hanya_sesi_yang_diizinkan_diputus(cfg):
    names = {"leaky": "siakad-api-leaky", "job": "siakad-job-rekonsiliasi-91", "api": "siakad-api", "chaos": "siakad-chaos-admin"}
    conns = {}
    for key, app in names.items():
        c = _victim(app)
        c.execute("SELECT 1")  # buka transaksi -> idle in transaction
        conns[key] = c
    try:
        time.sleep(1.6)
        seen = _lihat("sesi_aktif")
        usulan = [p for app in names.values() for p in _minta("terminate", app, cfg, seen)]
        boleh = {p["application_name"] for p in usulan if p["allowed"]}
        assert boleh == {names["leaky"], names["job"]}     # api normal dan alat simulasi tidak bisa diputus
        # dry-run: tidak ada yang berubah
        rs = actions.execute([p for p in usulan if p["allowed"]], True, cfg)
        assert rs and all(r["status"] == "dry_run" for r in rs)
        assert all(_alive(a) for a in names.values())

        # eksekusi nyata: hanya yang diizinkan hilang
        rs = actions.execute([p for p in usulan if p["allowed"]], False, cfg)
        assert all(r["status"] == "berhasil" for r in rs), rs
        assert not _alive(names["leaky"]) and not _alive(names["job"])
        assert _alive(names["api"]) and _alive(names["chaos"])
        assert (cfg.data_dir / "actions.jsonl").read_text().count("\n") >= 2 * len(rs)
    finally:
        for c in conns.values():
            try:
                c.close()
            except psycopg.Error:
                pass


def test_semua_sesi_bocor_masuk_usulan_walau_lebih_dari_daftar_sesi_aktif(cfg):
    """active_sessions dibatasi 30 baris; sisanya hanya muncul di idle_in_tx."""
    conns = [_victim("siakad-api-leaky") for _ in range(35)]
    try:
        for c in conns:
            c.execute("SELECT 1")
        time.sleep(1.6)
        usulan = _minta("terminate", "siakad-api-leaky", cfg, _lihat("sesi_aktif"))
        assert {c.info.backend_pid for c in conns} <= {p["pid"] for p in usulan if p["allowed"]}
    finally:
        for c in conns:
            c.close()


def test_semua_alat_jalan_dan_role_baca_tidak_bisa_menghentikan_sesi():
    box = tools.Toolbox(_reader_dsn())
    try:
        for t in tools.TOOLS:
            args = {"urut": "total_waktu"} if t["name"] == "query_teratas" else {"tabel": "nilai"} if t["name"] == "daftar_index" else {}
            if t["name"] != "explain_query":
                teks, gagal = box.run(t["name"], args)
                assert not gagal, teks
        app = psycopg.connect(_app_dsn(), application_name="siakad-api", autocommit=True)
        try:
            app.execute("SELECT count(*) FROM program_studi WHERE kode <> ''")
            (qid,) = app.execute("SELECT 1").fetchone()
            rows = box._rows("SELECT queryid::text FROM pg_stat_statements WHERE query LIKE 'SELECT count(*) FROM program_studi%' LIMIT 1")
            teks, gagal = box.run("explain_query", {"queryid": rows[0]["queryid"]})
            assert not gagal and "program_studi" in teks, teks
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                box._db().execute("SELECT pg_terminate_backend(%s)", (app.info.backend_pid,))
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                box._db().execute("SELECT * FROM chaos_event")
        finally:
            app.close()
    finally:
        box.close()


def test_pemegang_lock_macet_diputus_dan_antrean_bebas(cfg):
    with _victim("setup", autocommit=True) as c:
        c.execute("DROP TABLE IF EXISTS agent_test_lock; CREATE TABLE agent_test_lock(id int primary key, v int); INSERT INTO agent_test_lock VALUES (1, 0)")
    holder = _victim("siakad-job-rekonsiliasi-92")
    holder.execute("UPDATE agent_test_lock SET v = 99 WHERE id = 1")
    done = []

    def waiter(i):
        try:
            with _victim("siakad-api", autocommit=True) as w:
                w.execute("SET lock_timeout = '30s'")
                w.execute("UPDATE agent_test_lock SET v = %s WHERE id = 1", (i,))
            done.append(i)
        except psycopg.Error:
            pass

    threads = [threading.Thread(target=waiter, args=(i,)) for i in range(3)]
    [t.start() for t in threads]
    try:
        time.sleep(2.0)
        seen = _lihat("pohon_lock")
        (p,) = _minta("terminate", "siakad-job-rekonsiliasi-92", cfg, seen, pid=holder.info.backend_pid)
        assert p["kind"] == "terminate" and p["application_name"] == "siakad-job-rekonsiliasi-92" and p["allowed"]
        assert seen[holder.info.backend_pid]["blocked_sessions"] == 3  # seluruh antrean terhitung

        assert actions.execute([p], True, cfg)[0]["status"] == "dry_run" and _alive("siakad-job-rekonsiliasi-92")
        assert actions.execute([p], False, cfg)[0]["status"] == "berhasil"
        [t.join(timeout=10) for t in threads]
        assert sorted(done) == [0, 1, 2]                               # antrean lock bebas setelah pemegang diputus
    finally:
        try:
            holder.close()
        except psycopg.Error:
            pass
        with _victim("setup", autocommit=True) as c:
            c.execute("DROP TABLE IF EXISTS agent_test_lock")


def test_transaksi_panjang_job_rekonsiliasi(cfg):
    with _victim("setup", autocommit=True) as c:
        c.execute("DROP TABLE IF EXISTS agent_test_lock; CREATE TABLE agent_test_lock(id int primary key, v int); INSERT INTO agent_test_lock VALUES (1, 0)")
    job = _victim("siakad-job-rekonsiliasi-93")
    job.execute("SELECT id FROM agent_test_lock WHERE id = 1 FOR UPDATE")
    try:
        time.sleep(1.6)
        (p,) = _minta("terminate", "siakad-job-rekonsiliasi-93", cfg, _lihat("sesi_aktif"))
        assert p["kind"] == "terminate" and p["allowed"]
        assert actions.execute([p], False, cfg)[0]["status"] == "berhasil"
        assert not _alive("siakad-job-rekonsiliasi-93")
    finally:
        try:
            job.close()
        except psycopg.Error:
            pass
        with _victim("setup", autocommit=True) as c:
            c.execute("DROP TABLE IF EXISTS agent_test_lock")
