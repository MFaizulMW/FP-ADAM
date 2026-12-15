"""Diagnosis LLM: loop alat, batas, kegagalan, dan alur webhook (tanpa API dan tanpa database)."""
import asyncio
import json
import pathlib
from types import SimpleNamespace as NS

import pytest

from siakad_agent import llm, processor, tools
from siakad_agent import report as reportmod
from siakad_agent.alerts import parse_payload
from siakad_agent.config import Settings
from siakad_agent.store import IncidentStore

INC = {"alertname": "ConnectionsHigh", "severity": "critical", "summary": "Koneksi 86%", "values": {"A": 86},
       "scenario": "connection_exhaustion", "category": "connection", "description": "koneksi bocor"}
OUT = {"title": "Koneksi bocor", "cause": "Banyak sesi idle in transaction.", "confidence": "tinggi",
       "findings": ["60 sesi idle"], "recommendations": ["Perbaiki commit"],
       "actions": [{"kind": "terminate", "pid": None, "application_name": "siakad-api-leaky", "reason": "bocor"}]}


def usage():
    return NS(input_tokens=10, output_tokens=5, cache_read_input_tokens=2, cache_creation_input_tokens=0)


def tool_use(i, name, args=None):
    return NS(stop_reason="tool_use", model="m", usage=usage(),
              content=[NS(type="tool_use", id=f"t{i}", name=name, input=args or {})])


def final(data=OUT, stop="end_turn"):
    return NS(stop_reason=stop, model="m", usage=usage(), content=[NS(type="text", text=json.dumps(data))])


class Client:
    def __init__(self, *responses):
        self.responses, self.requests = list(responses), []
        self.beta = NS(messages=NS(create=self._create))

    def _create(self, **kw):
        self.requests.append({**kw, "messages": list(kw["messages"])})
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]


class Box:
    def __init__(self):
        self.seen, self.ran = {}, []

    def run(self, name, args):
        self.ran.append(name)
        return "[]", False

    def close(self):
        pass


def test_gejala_dikirim_tanpa_kunci_jawaban():
    prompt = llm.build_prompt(INC)
    assert "ConnectionsHigh" in prompt and "Koneksi 86%" in prompt
    for bocor in ("connection_exhaustion", "category", "bocor"):
        assert bocor not in prompt


def test_loop_menjalankan_alat_lalu_mengembalikan_diagnosis():
    client, box = Client(tool_use(1, "sesi_aktif"), final()), Box()
    d = llm.analyze(INC, box, Settings(), client)
    assert box.ran == ["sesi_aktif"] and d["tool_calls"] == ["sesi_aktif()"]
    assert d["engine"] == "llm" and d["title"] == "Koneksi bocor" and d["action_requests"] == OUT["actions"]
    assert d["llm"]["input_tokens"] == 24 and d["llm"]["output_tokens"] == 10
    hasil = client.requests[1]["messages"][-1]["content"]
    assert hasil[0]["tool_use_id"] == "t1" and hasil[0]["is_error"] is False


def test_batas_panggilan_alat():
    client, box = Client(tool_use(1, "pengaturan"), tool_use(2, "pengaturan"), final()), Box()
    llm.analyze(INC, box, Settings(llm_max_tool_calls=1), client)
    assert box.ran == ["pengaturan"]
    assert client.requests[2]["messages"][-1]["content"][0]["is_error"] is True


@pytest.mark.parametrize("responses, pesan", [
    ([tool_use(1, "pengaturan")], "tanpa memberi diagnosis"),
    ([final(stop="refusal")], "refusal"),
    ([final(stop="max_tokens")], "max_tokens"),
    ([final({"title": "x"})], "kurang field"),
])
def test_kegagalan_menjadi_llm_error(responses, pesan):
    with pytest.raises(llm.LLMError, match=pesan):
        llm.analyze(INC, Box(), Settings(), Client(*responses))


def test_batas_waktu():
    with pytest.raises(llm.LLMError, match="batas waktu"):
        llm.analyze(INC, Box(), Settings(llm_deadline_s=0), Client(final()))


def _run(tmp_path, monkeypatch, analyze, **cfg):
    monkeypatch.setattr(llm, "analyze", analyze)
    store, sent, executed = IncidentStore(tmp_path), [], []

    class SeenBox(Box):
        def __init__(self, cfg=None):
            super().__init__()
            self.seen = {7: {"pid": 7, "application_name": "siakad-api-leaky", "usename": "siakad",
                             "state": "idle in transaction", "state_age_s": 60, "xact_age_s": 60}}

    monkeypatch.setattr(tools, "Toolbox", SeenBox)
    payload = json.loads((pathlib.Path(__file__).resolve().parent.parent / "samples" / "connection_firing.json").read_text())
    asyncio.run(processor.process_events(
        parse_payload(payload), store, take=lambda: {"ok": True, "error": None},
        execute=lambda p, dry, c, acted: executed.extend(p) or [],
        cfg=Settings(data_dir=tmp_path, **{"analysis_mode": "auto", **cfg}),
        send=lambda text, c: (sent.append(text), {"sent": True, "detail": "ok"})[1]))
    (inc,) = store.incidents.values()
    return inc, sent, executed


def test_alur_webhook_memakai_diagnosis_dan_usulan_llm(tmp_path, monkeypatch):
    def fake(inc, box, cfg):
        return {**{k: OUT[k] for k in ("title", "cause", "confidence", "findings", "recommendations")},
                "action_requests": OUT["actions"], "engine": "llm", "model": "claude-opus-5-5", "tool_calls": ["sesi_aktif()"]}

    inc, sent, executed = _run(tmp_path, monkeypatch, fake)
    assert inc["diagnosis"]["title"] == "Koneksi bocor"
    assert [(p["kind"], p["pid"], p["allowed"]) for p in executed] == [("terminate", 7, True)]
    assert "analisis: LLM (claude-opus-5-5)" in sent[0]
    md = reportmod.markdown(inc, "firing", Settings())
    assert "Pemeriksaan yang dilakukan LLM" in md and "rule-based" not in md


@pytest.mark.parametrize("cfg, pesan", [({}, "timeout"), ({"analysis_mode": "off"}, "dimatikan")])
def test_tanpa_llm_tidak_ada_diagnosis_cadangan_dan_tidak_ada_tindakan(tmp_path, monkeypatch, cfg, pesan):
    def broken(*a):
        raise llm.LLMError("APIConnectionError: timeout")

    inc, sent, executed = _run(tmp_path, monkeypatch, broken, **cfg)
    assert inc["diagnosis"]["engine"] == "gagal" and pesan in inc["diagnosis"]["llm_error"]
    assert executed == [] and "Diagnosis gagal" in sent[0]


def test_health_menampilkan_mode_analisis():
    from fastapi.testclient import TestClient

    from siakad_agent import main as agent_main
    h = TestClient(agent_main.app).get("/health").json()
    assert h["analysis"].startswith("llm (")
