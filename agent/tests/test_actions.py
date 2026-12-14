"""Tes logika tindakan memakai koneksi palsu (tanpa database)."""
import datetime as dt

import pytest

from siakad_agent import actions, diagnosis
from siakad_agent.config import Settings

T0 = dt.datetime(2026, 12, 14, 3, 0, 0, tzinfo=dt.timezone.utc)


class FakeConn:
    """Meniru bagian psycopg yang dipakai actions: execute(sql, params).fetchone()."""

    def __init__(self, sessions):
        self.sessions = {s["pid"]: dict(s) for s in sessions}
        self.signals = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        conn = self

        class Cur:
            def fetchone(self_inner):
                if "pg_stat_activity" in sql:
                    return conn.sessions.get(params[0])
                kind = "terminate" if "terminate" in sql else "cancel"
                conn.signals.append((kind, params[0]))
                if kind == "terminate":
                    conn.sessions.pop(params[0], None)
                return {"ok": True}

        return Cur()


def sess(pid, app="siakad-api-leaky", state="idle in transaction", state_age=90.0, xact_age=90.0, **kw):
    return {"pid": pid, "usename": "siakad", "application_name": app, "state": state, "backend_type": "client backend",
            "backend_start": T0, "xact_start": T0, "state_age_s": state_age, "xact_age_s": xact_age, **kw}


def proposal(pid=1, app="siakad-api-leaky", kind="terminate", state="idle in transaction", min_age=20):
    return {"kind": kind, "pid": pid, "application_name": app, "usename": "siakad", "backend_start": T0.isoformat(),
            "xact_start": T0.isoformat(), "expect_state": state, "age_field": "state_age_s", "min_age_s": min_age,
            "age_s": 90.0, "reason": "uji", "allowed": True, "policy": "ok"}


@pytest.fixture
def cfg(tmp_path):
    return Settings(data_dir=tmp_path, max_actions=3)


def run(conn, proposals, cfg, dry_run):
    return actions.execute(proposals, dry_run, cfg, connect=lambda c: conn)


def test_dry_run_tidak_mengirim_sinyal(cfg):
    conn = FakeConn([sess(1)])
    (r,) = run(conn, [proposal()], cfg, True)
    assert r["status"] == "dry_run" and r["detail"].startswith("AKAN terminate pid 1") and conn.signals == []


def test_eksekusi_terminate_berhasil_dan_tercatat_di_audit(cfg):
    conn = FakeConn([sess(1)])
    (r,) = run(conn, [proposal()], cfg, False)
    assert r["status"] == "berhasil" and conn.signals == [("terminate", 1)]
    assert "terminate" in (cfg.data_dir / "actions.jsonl").read_text()


@pytest.mark.parametrize("change, alasan", [
    ({"backend_start": T0 + dt.timedelta(seconds=5)}, "backend_start berubah"),
    ({"xact_start": T0 + dt.timedelta(seconds=5)}, "transaksi sudah berganti"),
    ({"application_name": "psql"}, "application_name berubah"),
    ({"state": "active"}, "state sudah berubah"),
    ({"state_age_s": 3.0}, "di bawah ambang"),
    ({"backend_type": "autovacuum worker"}, "bukan client backend"),
])
def test_verifikasi_ulang_menolak_sesi_yang_sudah_berbeda(cfg, change, alasan):
    conn = FakeConn([sess(1, **change)])
    (r,) = run(conn, [proposal()], cfg, False)
    assert r["status"] == "dilewati" and alasan in r["detail"] and conn.signals == []


def test_sesi_sudah_hilang(cfg):
    (r,) = run(FakeConn([]), [proposal()], cfg, False)
    assert r["status"] == "dilewati" and "sudah tidak ada" in r["detail"]


def test_kebijakan_menolak_meski_usulan_mengaku_allowed(cfg):
    conn = FakeConn([sess(1, app="siakad-chaos-admin")])
    (r,) = run(conn, [proposal(app="siakad-chaos-admin")], cfg, False)
    assert r["status"] == "dilewati" and "dilindungi" in r["detail"] and conn.signals == []


def test_usulan_tidak_diizinkan_dicatat_sebagai_dilewati_tanpa_konek(cfg):
    p = proposal(app="siakad-api") | {"allowed": False, "policy": "pool normal"}
    (r,) = actions.execute([p], False, cfg, connect=lambda c: pytest.fail("tidak boleh konek"))  # tetap konek? lihat bawah
    assert r["status"] == "dilewati"


def test_batas_maks_tindakan_dan_pid_ganda(cfg):
    conn = FakeConn([sess(i) for i in range(1, 8)])
    rs = run(conn, [proposal(pid=i) for i in range(1, 6)], cfg, False)   # max_actions=3
    assert [r["status"] for r in rs] == ["berhasil"] * 3 + ["dilewati"] * 2 and len(conn.signals) == 3
    acted = {1}
    rs = actions.execute([proposal(pid=1)], False, cfg, acted=acted, connect=lambda c: FakeConn([sess(1)]))
    assert rs[0]["status"] == "dilewati" and "sudah ditangani" in rs[0]["detail"]


def test_dry_run_bawaan_aman(monkeypatch):
    monkeypatch.delenv("AGENT_DRY_RUN", raising=False)
    assert Settings().dry_run is True
    for v, expected in (("false", False), ("0", False), ("no", False), ("true", True), ("yes", True), ("apa-saja", True)):
        monkeypatch.setenv("AGENT_DRY_RUN", v)
        assert Settings().dry_run is expected, v


def test_diagnosis_ke_eksekusi_end_to_end_dengan_koneksi_palsu(cfg):
    snap = {"database": [{"max_connections": 100, "client_connections": 4}],
            "connections_by_state": [{"state": "idle in transaction", "application_name": "siakad-api-leaky", "usename": "siakad", "sessions": 4}],
            "idle_in_tx": [{"pid": i, "usename": "siakad", "application_name": "siakad-api-leaky", "backend_start": T0.isoformat(),
                            "xact_start": T0.isoformat(), "state_age_s": 90.0, "xact_age_s": 90.0} for i in (1, 2)]
            + [{"pid": 3, "usename": "siakad", "application_name": "siakad-chaos-admin", "backend_start": T0.isoformat(),
                "xact_start": T0.isoformat(), "state_age_s": 99.0, "xact_age_s": 99.0}]}
    d = diagnosis.diagnose("connection", snap, Settings(data_dir=cfg.data_dir, conn_idle_min_age_s=20))
    conn = FakeConn([sess(1), sess(2), sess(3, app="siakad-chaos-admin")])
    rs = run(conn, d["proposed_actions"], cfg, False)
    assert [r["pid"] for r in rs] == [1, 2] and {s for _, s in conn.signals} == {1, 2}
    assert 3 in conn.sessions            # sesi kontrol/panel tidak tersentuh


def test_waktu_sesi_boleh_datetime_atau_teks_iso(cfg):
    """Alur nyata: snapshot langsung dari DB berisi datetime, insiden yang dimuat ulang berisi teks ISO."""
    for bs in (T0, T0.isoformat()):
        conn = FakeConn([sess(1)])
        (r,) = run(conn, [proposal() | {"backend_start": bs, "xact_start": bs}], cfg, False)
        assert r["status"] == "berhasil", (type(bs), r)
