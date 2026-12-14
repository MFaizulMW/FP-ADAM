"""Tahap 4: kirim resume report ke grup Telegram lewat Bot API.

Memakai bot dan grup yang sama dengan contact point Grafana (TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID).
Sengaja tanpa dependensi tambahan (urllib) dan tidak pernah melempar exception: gagal kirim
hanya dicatat, insiden & tindakan agen tetap jalan.
"""
import json
import logging
import urllib.error
import urllib.request

from .config import Settings, settings

log = logging.getLogger("agent.notify")

TELEGRAM_LIMIT = 4096  # batas panjang satu pesan Telegram
_PLACEHOLDERS = ("", "belum-diisi", "ganti-dengan-token-bot-telegram", "ganti-dengan-chat-id-grup")


def telegram_status(cfg: Settings = settings) -> tuple[bool, str]:
    """(aktif?, alasan) — dipakai juga oleh /health supaya mudah dicek saat persiapan demo."""
    if not cfg.report_telegram:
        return False, "dimatikan (AGENT_REPORT_TELEGRAM=false)"
    if cfg.telegram_bot_token.strip() in _PLACEHOLDERS:
        return False, "TELEGRAM_BOT_TOKEN belum diisi di .env"
    if cfg.telegram_chat_id.strip() in _PLACEHOLDERS:
        return False, "TELEGRAM_CHAT_ID belum diisi di .env"
    return True, "aktif"


def fit(text: str, limit: int = TELEGRAM_LIMIT) -> str:
    """Potong pesan yang terlalu panjang; laporan lengkap tetap ada di file Markdown."""
    if len(text) <= limit:
        return text
    note = "\n\n… (dipotong; laporan lengkap: GET /incidents/<id>/report)"
    return text[: limit - len(note)] + note


def send_telegram(text: str, cfg: Settings = settings) -> dict:
    """Kirim satu pesan teks polos. Mengembalikan {"sent": bool, "detail": str}."""
    ok, why = telegram_status(cfg)
    if not ok:
        return {"sent": False, "detail": f"tidak dikirim: {why}"}
    url = f"https://api.telegram.org/bot{cfg.telegram_bot_token.strip()}/sendMessage"
    body = json.dumps({
        "chat_id": cfg.telegram_chat_id.strip(),
        "text": fit(text),
        # teks polos (sama dengan contact point Grafana): karakter seperti _ * > di query tidak merusak pesan
        "disable_web_page_preview": True,
    }).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=cfg.telegram_timeout_s) as resp:
            data = json.loads(resp.read().decode() or "{}")
        if data.get("ok"):
            return {"sent": True, "detail": f"terkirim (message_id {data.get('result', {}).get('message_id')})"}
        return {"sent": False, "detail": f"ditolak Telegram: {data.get('description', data)}"}
    except urllib.error.HTTPError as e:  # 400 chat not found, 401 token salah, 403 bot dikeluarkan dari grup, ...
        try:
            desc = json.loads(e.read().decode()).get("description", "")
        except Exception:  # noqa: BLE001
            desc = ""
        detail = f"HTTP {e.code} dari Telegram: {desc or e.reason}"
    except Exception as e:  # noqa: BLE001 — jaringan, timeout, DNS
        detail = f"gagal menghubungi Telegram: {type(e).__name__}: {e}"
    # jangan pernah menulis token ke log
    detail = detail.replace(cfg.telegram_bot_token.strip(), "<token>")
    log.warning("resume report tidak terkirim: %s", detail)
    return {"sent": False, "detail": detail}
