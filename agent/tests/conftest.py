import pytest

from siakad_agent import notify


@pytest.fixture(autouse=True)
def no_real_telegram(monkeypatch):
    """Tidak ada tes yang boleh mengirim pesan sungguhan ke grup, walau .env berisi token.
    Pesan yang 'terkirim' dikumpulkan di daftar ini untuk diperiksa tes."""
    sent: list[str] = []

    def fake_send(text, cfg=None):
        sent.append(text)
        return {"sent": True, "detail": "terkirim (tes)"}

    monkeypatch.setattr(notify, "send_telegram", fake_send)
    return sent


@pytest.fixture(autouse=True)
def no_real_llm(monkeypatch):
    """Tidak ada tes yang boleh memanggil Claude API sungguhan (biaya + butuh internet), walau kunci terisi.
    Tes yang butuh LLM memberi client palsu sendiri."""
    from siakad_agent import llm

    def blocked(cfg):
        raise RuntimeError("panggilan LLM sungguhan diblokir di tes")

    monkeypatch.setattr(llm, "make_client", blocked)
    # tes lama menguji jalur rule-based; tes LLM menyalakan mode llm sendiri
    from siakad_agent.config import settings
    monkeypatch.setattr(settings, "analysis_mode", "rule")
