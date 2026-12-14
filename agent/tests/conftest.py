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
