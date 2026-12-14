"""Tes alur webhook -> insiden tanpa database (snapshot diganti palsu)."""
import json
import pathlib

import pytest
from fastapi.testclient import TestClient

from siakad_agent import main as agent_main
from siakad_agent import processor
from siakad_agent.store import IncidentStore

SAMPLES = pathlib.Path(__file__).resolve().parent.parent / "samples"
FAKE_SNAP = {"taken_at": "2026-12-13T00:00:00+00:00", "ok": True, "error": None, "section_errors": {}, "duration_s": 0.1,
             "database": [{"max_connections": 100, "client_connections": 21, "deadlocks": 0, "temp_files": 0, "temp_bytes": 0, "cache_hit_pct": 99.1}],
             "connections_by_state": [{"state": "active", "application_name": "siakad-api", "usename": "siakad", "sessions": 3}],
             "lock_waits": [], "root_blockers": [], "top_queries_total": [], "table_stats": []}


@pytest.fixture
def client(tmp_path, monkeypatch):
    calls = []

    def fake_take(dsn=None):
        calls.append(1)
        return dict(FAKE_SNAP)

    store = IncidentStore(tmp_path)
    monkeypatch.setattr(agent_main, "store", store)
    monkeypatch.setattr(processor.snapmod, "take_snapshot", fake_take)
    # process_events memakai default argumen saat didefinisikan -> arahkan lewat pembungkus
    async def process(events):
        await processor.process_events(events, store, take=fake_take)
    monkeypatch.setattr(agent_main, "_safe_process", process)
    c = TestClient(agent_main.app)
    c.store, c.calls = store, calls
    return c


def post(c, name):
    return c.post("/webhook", content=(SAMPLES / name).read_text(), headers={"Content-Type": "application/json"})


def test_firing_membuat_insiden_dan_snapshot(client):
    r = post(client, "lock_waits_firing.json")
    assert r.status_code == 200 and r.json() == {"accepted": 1}
    (inc,) = client.store.incidents.values()
    assert inc["status"] == "open" and inc["category"] == "lock" and inc["scenario"] == "krs_war"
    assert inc["severity"] == "critical" and "firing" in inc["snapshots"]
    assert len(client.calls) == 1


def test_kirim_ulang_tidak_membuat_insiden_baru(client):
    post(client, "lock_waits_firing.json")
    post(client, "lock_waits_firing.json")
    assert len(client.store.incidents) == 1 and len(client.calls) == 1
    (inc,) = client.store.incidents.values()
    assert [e["type"] for e in inc["events"]] == ["firing", "repeat"]


def test_resolved_menutup_insiden_dan_ambil_snapshot_lagi(client):
    post(client, "lock_waits_firing.json")
    post(client, "lock_waits_resolved.json")
    (inc,) = client.store.incidents.values()
    assert inc["status"] == "resolved" and inc["resolved_at"] == "2026-12-13T05:49:50Z"
    assert set(inc["snapshots"]) == {"firing", "resolved"} and len(client.calls) == 2


def test_resolved_tanpa_insiden_diabaikan(client):
    post(client, "lock_waits_resolved.json")
    assert not client.store.incidents and not client.calls


def test_dua_alert_satu_payload_berbagi_satu_snapshot(client):
    post(client, "heavy_report_firing.json")
    assert len(client.store.incidents) == 2 and len(client.calls) == 1


def test_json_rusak_ditolak_tapi_payload_aneh_tetap_2xx(client):
    assert client.post("/webhook", content="bukan json", headers={"Content-Type": "application/json"}).status_code == 400
    assert client.post("/webhook", json={"foo": "bar"}).json() == {"accepted": 0}
    assert client.post("/webhook", json={"alerts": [{}]}).status_code == 200  # field hilang -> nilai bawaan


def test_store_dimuat_ulang_setelah_restart(client, tmp_path):
    post(client, "lock_waits_firing.json")
    again = IncidentStore(client.store.dir.parent)
    assert len(again.incidents) == 1 and again.find_open("sample-lock-0001") is not None


def test_endpoint_insiden(client):
    post(client, "lock_waits_firing.json")
    (row,) = client.get("/incidents").json()
    assert row["alertname"] == "LockWaitsHigh"
    assert client.get(f"/incidents/{row['id']}").json()["snapshots"]["firing"]["ok"] is True
    assert client.get("/incidents/tidak-ada").status_code == 404
