"""Tes diagnosis + tindakan terhadap PostgreSQL sungguhan (sesi korban dibuat lewat role siakad).

    AGENT_TEST_DSN=postgresql://agent:agent@localhost:5432/siakad pytest tests/test_actions_db.py

Aman dijalankan: hanya menghentikan sesi buatan tes (application_name uji) dan membuat/menghapus tabel agent_test_lock.
Dilewati kecuali AGENT_TEST_DSN diisi. Password role siakad: AGENT_TEST_APP_PASSWORD (bawaan: siakad).
"""
import os
import threading
import time

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from siakad_agent import actions, diagnosis, snapshot
from siakad_agent.config import Settings

DSN = os.environ.get("AGENT_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="AGENT_TEST_DSN tidak diisi")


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
        snap = snapshot.take_snapshot(DSN)
        assert snap["error"] is None and snap["section_errors"] == {}
        d = diagnosis.diagnose("connection", snap, cfg)
        proposed = {p["application_name"] for p in d["proposed_actions"]}
        assert {names["leaky"], names["job"]} <= proposed
        assert names["chaos"] not in proposed        # dilindungi: tidak pernah diusulkan
        assert any("siakad-api x1" in f for f in d["findings"])   # api normal dilaporkan, tidak diputus

        # dry-run: tidak ada yang berubah
        rs = actions.execute(d["proposed_actions"], True, cfg)
        assert rs and all(r["status"] == "dry_run" for r in rs)
        assert all(_alive(a) for a in names.values())

        # eksekusi nyata: hanya yang diizinkan hilang
        rs = actions.execute(d["proposed_actions"], False, cfg)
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


def test_kontensi_lock_nyata_tidak_ditindak(cfg):
    """Delapan sesi bergantian memegang lock 0,3 dtk: antrean panjang tapi tidak ada sesi macet (mirip skenario war KRS)."""
    with _victim("setup", autocommit=True) as c:
        c.execute("DROP TABLE IF EXISTS agent_test_lock; CREATE TABLE agent_test_lock(id int primary key, v int); INSERT INTO agent_test_lock VALUES (1, 0)")
    stop = threading.Event()

    def churn():
        c = _victim("siakad-api")
        while not stop.is_set():
            try:
                c.execute("SELECT id FROM agent_test_lock WHERE id = 1 FOR UPDATE")
                c.execute("SELECT pg_sleep(0.3)")
                c.commit()
            except psycopg.Error:
                c.rollback()
        c.close()

    threads = [threading.Thread(target=churn) for _ in range(8)]
    [t.start() for t in threads]
    try:
        time.sleep(2.5)
        d = diagnosis.diagnose("lock", snapshot.take_snapshot(DSN), cfg)   # ambang macet 1 dtk; umur transaksi pemegang > 2 dtk karena antre
    finally:
        stop.set()
        [t.join() for t in threads]
        with _victim("setup", autocommit=True) as c:
            c.execute("DROP TABLE IF EXISTS agent_test_lock")
    assert d["title"].startswith("Kontensi"), d["title"]
    assert d["proposed_actions"] == []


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
        snap = snapshot.take_snapshot(DSN)
        d = diagnosis.diagnose("lock", snap, cfg)
        assert d["title"].startswith("Sesi macet") and "agent_test_lock" in d["title"], d["title"]
        (p,) = d["proposed_actions"]
        assert p["kind"] == "terminate" and p["application_name"] == "siakad-job-rekonsiliasi-92" and p["allowed"]
        assert any("menahan 3 sesi" in f for f in d["findings"])      # seluruh antrean terhitung, bukan hanya yang langsung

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
        d = diagnosis.diagnose("transaction", snapshot.take_snapshot(DSN), cfg)
        p = next(p for p in d["proposed_actions"] if p["application_name"] == "siakad-job-rekonsiliasi-93")
        assert p["kind"] == "terminate" and p["allowed"]
        assert "agent_test_lock" in d["cause"] or any("agent_test_lock" in f for f in d["findings"])   # tabel yang dikunci terdeteksi
        assert actions.execute([p], False, cfg)[0]["status"] == "berhasil"
        assert not _alive("siakad-job-rekonsiliasi-93")
    finally:
        try:
            job.close()
        except psycopg.Error:
            pass
        with _victim("setup", autocommit=True) as c:
            c.execute("DROP TABLE IF EXISTS agent_test_lock")
