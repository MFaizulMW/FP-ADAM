"""Tes tahap 4: resume report (isi teks, file Markdown, pengiriman Telegram) tanpa database dan tanpa jaringan."""
import io
import json
import pathlib
import urllib.error

import pytest
from fastapi.testclient import TestClient

from siakad_agent import main as agent_main
from siakad_agent import notify, processor
from siakad_agent import report as reportmod
from siakad_agent.config import Settings
from siakad_agent.store import IncidentStore

SAMPLES = pathlib.Path(__file__).resolve().parent.parent / "samples"
REAL_SEND = notify.send_telegram  # diambil saat impor, sebelum conftest menggantinya dengan tiruan

SNAP_FIRING = {
    "ok": True, "error": None, "section_errors": {}, "duration_s": 0.1,
    "database": [{"max_connections": 100, "client_connections": 95, "deadlocks": 3, "temp_bytes": 2.4e9, "cache_hit_pct": 99.1}],
    "connections_by_state": [{"state": "idle in transaction", "application_name": "siakad-api-leaky", "usename": "siakad", "sessions": 74},
                             {"state": "active", "application_name": "siakad-api", "usename": "siakad", "sessions": 21}],
    "oldest_transactions": [{"pid": 11, "xact_age_s": 61.5}],
    "lock_waits": [{"waiting_pid": i} for i in range(19)], "root_blockers": [],
    "top_queries_mean": [{"mean_ms": 5027.6, "calls": 90, "query": "SELECT * FROM nilai n WHERE n.mahasiswa_id = $1"}],
    "table_stats": [{"table_name": "public.nilai", "n_live_tup": 1_900_000, "n_dead_tup": 950_000, "dead_pct": 33.3}],
}
SNAP_RESOLVED = {
    **SNAP_FIRING,
    "database": [{"max_connections": 100, "client_connections": 21, "deadlocks": 3, "temp_bytes": 2.4e9, "cache_hit_pct": 99.3}],
    "connections_by_state": [{"state": "active", "application_name": "siakad-api", "usename": "siakad", "sessions": 21}],
    "oldest_transactions": [], "lock_waits": [], "table_stats": [{"table_name": "public.nilai", "n_live_tup": 1_900_000, "n_dead_tup": 7_600, "dead_pct": 0.4}],
}
DIAG = {
    "category": "connection", "title": "Kebocoran koneksi oleh siakad-api-leaky", "confidence": "tinggi",
    "cause": "74 sesi idle in transaction tidak pernah ditutup aplikasi.",
    "findings": [f"bukti ke-{i}" for i in range(1, 8)],
    "recommendations": ["Kembalikan ke connection pool", "Pasang idle_in_transaction_session_timeout", "Pertimbangkan PgBouncer", "Saran keempat"],
    "proposed_actions": [],
}
ACTIONS = [{"ts": "2026-12-14T03:00:05+00:00", "kind": "terminate", "pid": 100 + i, "application_name": "siakad-api-leaky",
            "status": "dry_run", "detail": "AKAN terminate (idle 25 dtk)"} for i in range(7)]


def make_inc(**over):
    inc = {
        "id": "20261214-030000-ConnectionsHigh-abcd1234", "alertname": "ConnectionsHigh", "scenario": "connection_exhaustion",
        "category": "connection", "severity": "critical", "status": "open", "opened_at": "2026-12-14T03:00:00+00:00",
        "alert_started_at": "2026-12-14T02:59:00Z", "resolved_at": None, "duration_s": None,
        "summary": "Koneksi 95% dari max_connections", "values": {"A": 95.0},
        "snapshots": {"firing": SNAP_FIRING}, "diagnosis": DIAG, "actions": ACTIONS, "actions_dry_run": True,
    }
    inc.update(over)
    return inc


# --------------------------------------------------------------------------- isi laporan
def test_telegram_firing_berisi_akar_masalah_tindakan_dan_rekomendasi():
    text = reportmod.telegram_text(make_inc(), "firing", Settings())
    assert "RESUME INSIDEN — ConnectionsHigh (critical)" in text
    assert "Skenario: connection_exhaustion" in text and "Nilai saat alert: A=95" in text
    assert "Kebocoran koneksi oleh siakad-api-leaky" in text and "keyakinan tinggi" in text
    assert "TINDAKAN AGEN [DRY-RUN" in text and "7 direncanakan (dry-run)" in text
    assert "… 2 tindakan lain" in text and "… 2 bukti lain" in text          # dipangkas agar pesan tetap ringkas
    assert "1. Kembalikan ke connection pool" in text and "Saran keempat" not in text
    assert "koneksi 95/100" in text and "sesi menunggu lock 19" in text and "transaksi terlama 61.5 dtk" in text
    assert "/incidents/20261214-030000-ConnectionsHigh-abcd1234/report" in text


def test_telegram_tanpa_tindakan_menyebut_perlu_keputusan_manusia():
    text = reportmod.telegram_text(make_inc(actions=[]), "firing", Settings())
    assert "tidak ada tindakan otomatis" in text


def test_telegram_resolved_membandingkan_sebelum_sesudah():
    inc = make_inc(status="resolved", resolved_at="2026-12-14T03:04:10Z", duration_s=250,
                   snapshots={"firing": SNAP_FIRING, "resolved": SNAP_RESOLVED})
    text = reportmod.telegram_text(inc, "resolved", Settings())
    assert text.startswith("✅ PULIH — ConnectionsHigh (connection_exhaustion)")
    assert "Durasi insiden: 4 mnt 10 dtk" in text
    assert "• koneksi: 95/100 → 21/100" in text
    assert "• sesi menunggu lock: 19 → 0" in text and "• idle in transaction: 74 → 0" in text
    assert "dead tuple tertinggi: public.nilai 33.3% → public.nilai 0.4%" in text
    assert "deadlock" not in text  # tidak berubah -> tidak ditampilkan di Telegram


def test_markdown_lengkap_firing_dan_resolved():
    md = reportmod.markdown(make_inc(), "firing", Settings())
    assert md.startswith("# Resume insiden ConnectionsHigh — Insiden aktif")
    assert "## Akar masalah" in md and "- bukti ke-7" in md        # Markdown memuat SEMUA bukti
    assert md.count("| terminate |") == 7 and "4. Saran keempat" in md
    assert "## Kondisi database saat alert" in md and "| 5027.6 | 90 |" in md
    inc = make_inc(status="resolved", resolved_at="2026-12-14T03:04:10Z", duration_s=250,
                   snapshots={"firing": SNAP_FIRING, "resolved": SNAP_RESOLVED})
    md = reportmod.markdown(inc, "resolved", Settings())
    assert "## Kondisi sebelum vs sesudah" in md and "| koneksi | 95/100 | 21/100 |" in md


def test_laporan_tetap_jadi_bila_snapshot_dan_diagnosis_gagal():
    inc = make_inc(snapshots={"firing": {"error": "too many clients"}}, diagnosis=None, actions=[])
    assert "diagnosis belum tersedia" in reportmod.telegram_text(inc, "firing", Settings())
    assert "(snapshot tidak tersedia)" in reportmod.telegram_text({**inc, "snapshots": {}}, "resolved", Settings())


# --------------------------------------------------------------------------- pengiriman
@pytest.mark.parametrize("token,chat,expect", [
    ("", "-100123", "TELEGRAM_BOT_TOKEN belum diisi"),
    ("belum-diisi", "-100123", "TELEGRAM_BOT_TOKEN belum diisi"),
    ("123:abc", "ganti-dengan-chat-id-grup", "TELEGRAM_CHAT_ID belum diisi"),
])
def test_tidak_mengirim_bila_token_atau_chat_belum_diisi(token, chat, expect, monkeypatch):
    called = []
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: called.append(1))
    out = REAL_SEND("halo", Settings(telegram_bot_token=token, telegram_chat_id=chat))
    assert out["sent"] is False and expect in out["detail"] and not called


def test_kirim_memakai_bot_api_dan_teks_polos(monkeypatch):
    captured = {}

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout):
        captured["url"], captured["body"], captured["timeout"] = req.full_url, json.loads(req.data), timeout
        return Resp(b'{"ok": true, "result": {"message_id": 42}}')

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    out = REAL_SEND("x" * 5000, Settings(telegram_bot_token="123:abc", telegram_chat_id="-100777", telegram_timeout_s=7))
    assert out == {"sent": True, "detail": "terkirim (message_id 42)"}
    assert captured["url"] == "https://api.telegram.org/bot123:abc/sendMessage" and captured["timeout"] == 7
    assert captured["body"]["chat_id"] == "-100777" and "parse_mode" not in captured["body"]
    assert len(captured["body"]["text"]) <= notify.TELEGRAM_LIMIT and captured["body"]["text"].endswith("/report)")


def test_error_telegram_tidak_membocorkan_token(monkeypatch):
    def fake_urlopen(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"description": "Unauthorized"}'))

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    out = REAL_SEND("halo", Settings(telegram_bot_token="123:SECRET", telegram_chat_id="-1"))
    assert out == {"sent": False, "detail": "HTTP 401 dari Telegram: Unauthorized"} and "SECRET" not in out["detail"]


def test_timeout_telegram_diulang_lalu_berhasil(monkeypatch):
    calls, sleeps = [], []

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout):
        calls.append(1)
        if len(calls) < 3:
            raise TimeoutError("The read operation timed out")
        return Resp(b'{"ok": true, "result": {"message_id": 7}}')

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr(notify.time, "sleep", sleeps.append)
    out = REAL_SEND("halo", Settings(telegram_bot_token="1:a", telegram_chat_id="-1"))
    assert out == {"sent": True, "detail": "terkirim (message_id 7) pada percobaan ke-3"} and sleeps == [3.0, 3.0]


def test_429_menunggu_retry_after_dan_401_tidak_diulang(monkeypatch):
    sleeps = []
    monkeypatch.setattr(notify.time, "sleep", sleeps.append)

    def too_many(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {},
                                     io.BytesIO(b'{"description": "Too Many Requests: retry after 5", "parameters": {"retry_after": 5}}'))

    monkeypatch.setattr("urllib.request.urlopen", too_many)
    out = REAL_SEND("halo", Settings(telegram_bot_token="1:a", telegram_chat_id="-1"))
    assert out["sent"] is False and "429" in out["detail"] and sleeps == [5.0, 5.0]

    sleeps.clear()
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: (_ for _ in ()).throw(
        urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b'{"description": "bot was kicked"}'))))
    out = REAL_SEND("halo", Settings(telegram_bot_token="1:a", telegram_chat_id="-1"))
    assert out == {"sent": False, "detail": "HTTP 403 dari Telegram: bot was kicked"} and sleeps == []


# --------------------------------------------------------------------------- di alur webhook
FAKE_SNAP = {"ok": True, "error": None, "section_errors": {}, "duration_s": 0.1,
             "database": [{"max_connections": 100, "client_connections": 21, "deadlocks": 0, "temp_bytes": 0, "cache_hit_pct": 99.1}],
             "connections_by_state": [], "lock_waits": [], "root_blockers": [], "top_queries_total": [], "table_stats": []}


@pytest.fixture
def client(tmp_path, monkeypatch, no_real_telegram):
    store = IncidentStore(tmp_path)
    monkeypatch.setattr(agent_main, "store", store)

    async def process(events):
        await processor.process_events(events, store, take=lambda: dict(FAKE_SNAP))
    monkeypatch.setattr(agent_main, "_safe_process", process)
    c = TestClient(agent_main.app)
    c.store, c.sent, c.dir = store, no_real_telegram, tmp_path
    return c


def post(c, name):
    return c.post("/webhook", content=(SAMPLES / name).read_text(), headers={"Content-Type": "application/json"})


def test_laporan_dikirim_saat_firing_dan_resolved_tapi_tidak_saat_repeat(client):
    post(client, "lock_waits_firing.json")
    post(client, "lock_waits_firing.json")      # kiriman ulang Grafana
    post(client, "lock_waits_resolved.json")
    assert len(client.sent) == 2
    assert client.sent[0].startswith("🔴 RESUME INSIDEN — LockWaitsHigh") and client.sent[1].startswith("✅ PULIH — LockWaitsHigh")
    (inc,) = client.store.incidents.values()
    assert set(inc["reports"]) == {"firing", "resolved"} and inc["reports"]["firing"]["telegram"]["sent"] is True
    files = sorted(p.name for p in (client.dir / "reports").glob("*.md"))
    assert files == [f"{inc['id']}-firing.md", f"{inc['id']}-resolved.md"]
    assert client.get("/incidents").json()[0]["reports"] == {"firing": True, "resolved": True}


def test_endpoint_report_dan_kirim_ulang(client):
    post(client, "lock_waits_firing.json")
    (inc,) = client.store.incidents.values()
    r = client.get(f"/incidents/{inc['id']}/report")
    assert r.status_code == 200 and r.text.startswith("# Resume insiden LockWaitsHigh") and "markdown" in r.headers["content-type"]
    assert client.get(f"/incidents/{inc['id']}/report?phase=lain").status_code == 400
    assert client.get("/incidents/tidak-ada/report").status_code == 404
    assert client.post(f"/incidents/{inc['id']}/report/send").json()["sent"] is True and len(client.sent) == 2


def test_gagal_kirim_tidak_mengganggu_insiden(client, monkeypatch):
    monkeypatch.setattr(notify, "send_telegram", lambda text, cfg=None: {"sent": False, "detail": "HTTP 403 dari Telegram: bot was kicked"})
    post(client, "lock_waits_firing.json")
    (inc,) = client.store.incidents.values()
    assert inc["diagnosis"] and inc["reports"]["firing"]["telegram"]["sent"] is False


def test_health_dan_uji_telegram(client):
    h = client.get("/health").json()
    assert "telegram_report" in h and "telegram_detail" in h
    assert client.post("/debug/telegram-test").json()["sent"] is True
    assert client.sent[-1].startswith("🧪 Uji koneksi agen SIAKAD")


def test_dead_tuple_mengabaikan_tabel_kecil():
    snap = {"table_stats": [
        {"table_name": "public.chaos_scenario", "n_live_tup": 0, "n_dead_tup": 1, "dead_pct": 100.0},
        {"table_name": "public.nilai", "n_live_tup": 1_000_000, "n_dead_tup": 500_000, "dead_pct": 33.3},
    ]}
    assert reportmod.metrics(snap)["dead tuple tertinggi"] == "public.nilai 33.3%"
    snap["table_stats"] = snap["table_stats"][:1]
    assert reportmod.metrics(snap)["dead tuple tertinggi"] == "-"


def test_laporan_resolved_sebelum_pulih_ditolak(client):
    post(client, "lock_waits_firing.json")
    (inc,) = client.store.incidents.values()
    assert client.get(f"/incidents/{inc['id']}/report?phase=resolved").status_code == 409
    post(client, "lock_waits_resolved.json")
    assert client.get(f"/incidents/{inc['id']}/report?phase=resolved").status_code == 200


def test_angka_ribuan_tidak_mengubah_koma_di_sql():
    from siakad_agent.diagnosis import _num
    assert _num(53609833) == "53.609.833"
