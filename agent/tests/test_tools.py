"""Alat diagnosis LLM: penyamaran, penyembunyian data simulasi, dan penyaring usulan tindakan."""
import json

from siakad_agent import tools
from siakad_agent.config import Settings


class FakeConn:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, sql, params=None):
        return self

    def fetchall(self):
        return list(self.rows)

    def close(self):
        pass


def sesi(pid, app, state="idle in transaction", query="SELECT 1"):
    return {"pid": pid, "usename": "siakad", "application_name": app, "state": state,
            "backend_start": "2026-01-01T00:00:00+00:00", "xact_start": "2026-01-01T00:00:01+00:00",
            "state_age_s": 60, "xact_age_s": 60, "query": query}


def test_literal_disamarkan():
    assert tools.mask("WHERE nim = '2101234' AND id = 123456 AND sks > 3 AND x = $1") == "WHERE nim = ? AND id = ? AND sks > 3 AND x = $1"


def test_sesi_simulasi_dan_identitas_tidak_dikirim_ke_llm():
    rows = [sesi(1, "siakad-api", query="SELECT * FROM mahasiswa WHERE nim = '21001'"),
            sesi(2, "siakad-chaos-admin"), sesi(3, "siakad-api", query="SELECT * FROM chaos_event")]
    box = tools.Toolbox(connect=lambda: FakeConn(rows))
    text, gagal = box.run("pengaturan", {})
    out = json.loads(text)
    assert not gagal and [r["pid"] for r in out] == [1]
    assert "21001" not in text and "backend_start" not in text
    assert box.seen[1]["backend_start"]


def test_alat_tidak_dikenal_dan_tabel_simulasi_ditolak():
    box = tools.Toolbox(connect=lambda: FakeConn([]))
    assert box.run("jalankan_sql", {"sql": "x"})[1]
    assert box.run("daftar_index", {"tabel": "chaos_event"})[1]


def test_semua_alat_punya_implementasi_dan_skema_ketat():
    for t in tools.TOOLS:
        assert hasattr(tools.Toolbox, "_t_" + t["name"])
        assert t["strict"] and t["input_schema"]["additionalProperties"] is False


def test_usulan_hanya_untuk_sesi_yang_dilihat_dan_diizinkan_policy():
    seen = {1: sesi(1, "siakad-api-leaky"), 2: sesi(2, "siakad-api-leaky"), 3: sesi(3, "siakad-api"),
            4: sesi(4, "siakad-api-leaky", state="idle")}
    cfg = Settings()
    semua = tools.build_proposals([{"kind": "terminate", "pid": None, "application_name": "siakad-api-leaky", "reason": "bocor"}], seen, cfg)
    assert [p["pid"] for p in semua] == [1, 2] and all(p["allowed"] for p in semua)
    api = tools.build_proposals([{"kind": "terminate", "pid": 3, "application_name": "siakad-api", "reason": "x"}], seen, cfg)
    assert api[0]["allowed"] is False
    assert tools.build_proposals([{"kind": "cancel", "pid": 99, "application_name": "siakad-api", "reason": "x"}], seen, cfg) == []
    assert tools.build_proposals([{"kind": "cancel", "pid": 1, "application_name": "salah", "reason": "x"}], seen, cfg) == []
    idle = tools.build_proposals([{"kind": "terminate", "pid": 4, "application_name": "siakad-api-leaky", "reason": "x"}], seen, cfg)
    assert idle[0]["allowed"] is False
