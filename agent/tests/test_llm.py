"""Tes analisis LLM tanpa jaringan: client Claude diganti tiruan."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from siakad_agent import llm, processor
from siakad_agent import report as reportmod
from siakad_agent.config import Settings
from siakad_agent.store import IncidentStore

RULE_DIAG = {
    "category": "slow_query", "title": "Seq Scan pada mahasiswa", "cause": "Tidak ada index pada kolom nim.",
    "confidence": "tinggi", "findings": ["mean 900 ms"], "recommendations": ["CREATE INDEX ..."],
    "proposed_actions": [{"kind": "cancel", "pid": 7, "allowed": True}],
}
LLM_OUT = {
    "title": "Query cari mahasiswa memindai seluruh tabel",
    "cause": "Filter WHERE nim = $1 tanpa index memaksa Seq Scan 50.000 baris.",
    "confidence": "tinggi",
    "findings": ["mean_ms 912 pada SELECT ... WHERE nim = $1", "EXPLAIN: Seq Scan on mahasiswa"],
    "recommendations": ["CREATE INDEX CONCURRENTLY idx_mahasiswa_nim ON mahasiswa (nim);"],
    "action_assessment": "Tidak ada tindakan yang perlu; masalahnya struktural.",
}


class FakeClient:
    def __init__(self, text=None, stop_reason="end_turn", exc=None):
        self.calls = []
        self._text, self._stop, self._exc = text, stop_reason, exc
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.calls.append(kw)
        if self._exc:
            raise self._exc
        return SimpleNamespace(
            stop_reason=self._stop, model=kw["model"],
            content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=self._text)],
            usage=SimpleNamespace(input_tokens=1234, output_tokens=321),
        )


def inc():
    return {"id": "x", "alertname": "QueryLatencyHigh", "severity": "warning", "scenario": "missing_index",
            "category": "slow_query", "summary": "p95 > 500ms", "values": {"A": 912}}


def test_analisis_llm_mengganti_teks_tapi_tindakan_tetap_dari_aturan():
    fake = FakeClient(json.dumps(LLM_OUT))
    out = llm.analyze(inc(), {"ok": True}, RULE_DIAG, [], Settings(llm_model="claude-opus-5-5"), client=fake)
    assert out["title"] == LLM_OUT["title"] and out["engine"] == "llm"
    assert out["proposed_actions"] == RULE_DIAG["proposed_actions"]       # LLM tidak mengubah usulan tindakan
    assert out["rule_based"]["title"] == "Seq Scan pada mahasiswa"        # pembanding tersimpan
    assert out["llm"]["input_tokens"] == 1234
    kw = fake.calls[0]
    assert kw["output_config"]["format"]["type"] == "json_schema"
    assert "tools" not in kw                                               # LLM tidak diberi alat apa pun
    assert "Seq Scan pada mahasiswa" in kw["messages"][0]["content"]       # hasil aturan ikut dikirim sebagai konteks


@pytest.mark.parametrize("fake, pesan", [
    (FakeClient(exc=ConnectionError("no internet")), "ConnectionError"),
    (FakeClient(json.dumps(LLM_OUT), stop_reason="refusal"), "refusal"),
    (FakeClient("{bukan json"), "JSON"),
    (FakeClient(json.dumps({"title": "x"})), "kurang field"),
])
def test_kegagalan_llm_menjadi_LLMError(fake, pesan):
    with pytest.raises(llm.LLMError, match=pesan):
        llm.analyze(inc(), {}, RULE_DIAG, [], Settings(), client=fake)


def test_snapshot_dipadatkan_sebelum_dikirim():
    snap = {"idle_in_tx": [{"pid": i, "last_query": "x" * 2000, "backend_start": "t"} for i in range(300)], "ok": True}
    c = llm.compact_snapshot(snap)["idle_in_tx"]
    assert c["total_baris"] == 300 and len(c[f"{llm.MAX_ROWS}_baris_pertama"]) == llm.MAX_ROWS
    row = c[f"{llm.MAX_ROWS}_baris_pertama"][0]
    assert "backend_start" not in row and len(row["last_query"]) <= llm.MAX_TEXT + 2


@pytest.mark.parametrize("mode, key, expect", [
    ("auto", True, True), ("auto", False, False), ("rule", True, False), ("llm", False, True)])
def test_mode_analisis(mode, key, expect):
    assert Settings(analysis_mode=mode, has_llm_key=key).use_llm is expect


SNAP = {"ok": True, "error": None, "section_errors": {}, "duration_s": 0.1,
        "database": [{"max_connections": 100, "client_connections": 20}], "top_queries_mean": [], "explain": []}


def _run(tmp_path, monkeypatch, analyze):
    from siakad_agent.alerts import parse_payload
    import pathlib
    store = IncidentStore(tmp_path)
    monkeypatch.setattr(llm, "analyze", analyze)
    payload = json.loads((pathlib.Path(__file__).resolve().parent.parent / "samples" / "slow_query_firing.json").read_text())
    cfg = Settings(analysis_mode="llm", data_dir=tmp_path)
    sent = []
    asyncio.run(processor.process_events(parse_payload(payload), store, take=lambda: dict(SNAP), cfg=cfg,
                                         send=lambda text, c: (sent.append(text), {"sent": True, "detail": "ok"})[1]))
    return store, sent


def test_alur_webhook_memakai_analisis_llm_di_laporan(tmp_path, monkeypatch):
    def fake_analyze(inc, snap, diag, actions, cfg):
        return {**diag, **LLM_OUT, "engine": "llm", "model": "claude-opus-5-5", "rule_based": {"title": diag["title"]}}
    store, sent = _run(tmp_path, monkeypatch, fake_analyze)
    assert "analisis: LLM (claude-opus-5-5)" in sent[0]
    assert LLM_OUT["title"] in sent[0] and "Penilaian: Tidak ada tindakan" in sent[0]


def test_alur_webhook_kembali_ke_aturan_bila_llm_gagal(tmp_path, monkeypatch):
    def broken(*a):
        raise llm.LLMError("APIConnectionError: timeout")
    store, sent = _run(tmp_path, monkeypatch, broken)
    assert "rule-based (LLM gagal: APIConnectionError: timeout)" in sent[0]


def test_markdown_menampilkan_pembanding_rule_based():
    d = {**RULE_DIAG, **LLM_OUT, "engine": "llm", "model": "claude-opus-5-5",
         "rule_based": {"title": "Seq Scan pada mahasiswa", "confidence": "tinggi", "findings": ["mean 900 ms"]},
         "llm": {"seconds": 12.3, "input_tokens": 1234, "output_tokens": 321}}
    md = reportmod.markdown({**inc(), "id": "x", "diagnosis": d, "snapshots": {}}, "firing")
    assert "| Analisis oleh | LLM (claude-opus-5-5) |" in md
    assert "## Pembanding: pemeriksaan rule-based" in md and "**Penilaian tindakan:**" in md


def test_telegram_maksimal_1800_karakter_dan_tautan_tetap_ada():
    panjang = {**RULE_DIAG, "engine": "llm", "model": "claude-opus-5-5",
               "title": "J" * 70, "cause": "sebab " * 120, "action_assessment": "nilai " * 60,
               "findings": [f"bukti {i} " + "x" * 300 for i in range(8)],
               "recommendations": [f"saran {i} " + "y" * 300 for i in range(5)]}
    acts = [{"kind": "terminate", "pid": i, "application_name": "siakad-api-leaky", "status": "dry_run",
             "detail": "AKAN terminate " + "z" * 200} for i in range(10)]
    t = reportmod.telegram_text({**inc(), "diagnosis": panjang, "actions": acts, "snapshots": {}}, "firing")
    assert len(t) <= reportmod.MAX_TG_CHARS
    assert t.splitlines()[-1] == "ID: x" and "Laporan lengkap:" in t.splitlines()[-2]
    assert "AKAR MASALAH" in t and "REKOMENDASI" in t


def test_laporan_pendek_tidak_diubah():
    d = {**RULE_DIAG, "engine": "rule"}
    t = reportmod.telegram_text({**inc(), "diagnosis": d, "actions": [], "snapshots": {}}, "firing")
    assert "mean 900 ms" in t and "…" not in t


def test_health_menampilkan_mode_analisis():
    from fastapi.testclient import TestClient
    from siakad_agent import main as agent_main
    h = TestClient(agent_main.app).get("/health").json()
    assert h["analysis"].startswith("rule-based")   # conftest memaksa mode rule
