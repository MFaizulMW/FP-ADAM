"""Diagnosis insiden oleh LLM (Claude), yang memeriksa database sendiri lewat alat baca (tools.py).

  * LLM hanya diberi gejala dari alert: tanpa label skenario/kategori dan tanpa hasil pemeriksaan aturan;
  * LLM MENGUSULKAN tindakan; policy.py dan verifikasi ulang (actions.py) tetap menentukan apa yang dijalankan;
  * kalau LLM gagal (tanpa kunci, jaringan, timeout, ditolak, JSON rusak) tidak ada diagnosis cadangan dan
    tidak ada tindakan: insiden ditandai gagal dan data mentahnya tetap tersimpan.

Kunci API dibaca SDK dari ANTHROPIC_API_KEY dan tidak pernah dicatat.
"""
import json
import logging
import time

from .config import Settings, settings
from .tools import TOOLS, Toolbox

log = logging.getLogger("agent.llm")

SYSTEM = """Kamu adalah DBA PostgreSQL senior yang menyelidiki insiden pada database SIAKAD \
(sistem akademik kampus: mahasiswa, KRS, kelas, nilai, pembayaran) di PostgreSQL 16.

Kamu hanya diberi gejala dari alert. Cari akar masalahnya sendiri dengan alat baca database yang tersedia.
- Panggil alat yang relevan dengan gejala; beberapa alat boleh dipanggil sekaligus. Jumlah panggilan dibatasi.
- Dasarkan setiap kesimpulan pada angka atau baris yang kamu lihat; sebut pid, tabel, query, atau nilai yang relevan.
- Alert bisa menunjukkan gejala sampingan (mis. query lambat karena antre lock, bukan karena query itu sendiri). \
Telusuri sampai penyebabnya.
- Angka pg_stat_statements dan pg_stat_database bersifat kumulatif; jangan anggap semuanya terjadi sekarang.
- Nilai pengaturan dibaca dari sesi agen (statement_timeout agen 5 detik); aplikasi memakai nilainya sendiri.
- Kalau data tidak cukup untuk yakin, turunkan keyakinan dan sebut data apa yang kurang. Jangan mengarang.

Tindakan (field actions): usulkan hanya bila ada sesi yang memang harus dibatalkan atau diputus untuk memulihkan \
layanan. Menghentikan sesi berdampak ke pengguna, jadi daftar kosong adalah jawaban yang sah.
- cancel membatalkan query yang sedang berjalan; terminate memutus sesi (satu-satunya cara untuk idle in transaction).
- pid: nomor sesi yang kamu lihat lewat alat; isi null untuk semua sesi idle in transaction milik application_name itu.
Usulanmu diperiksa ulang oleh kebijakan sebelum dijalankan.

Laporan dibaca di grup Telegram dan harus SINGKAT, gaya catatan teknis:
  * title: maks 70 karakter. cause: 1-2 kalimat, maks 250 karakter.
  * findings: 3-5 butir, masing-masing maks 110 karakter, berupa fakta + angka.
  * recommendations: 2-3 butir, masing-masing maks 140 karakter; kalau berupa SQL, tulis SQL-nya saja.
Tulis dalam Bahasa Indonesia. Teks query/SQL tetap apa adanya."""

_ACTION = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": ["cancel", "terminate"]},
        "pid": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
        "application_name": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["kind", "pid", "application_name", "reason"],
    "additionalProperties": False,
}

SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "cause": {"type": "string"},
        "confidence": {"type": "string", "enum": ["tinggi", "sedang", "rendah"]},
        "findings": {"type": "array", "items": {"type": "string"}},
        "recommendations": {"type": "array", "items": {"type": "string"}},
        "actions": {"type": "array", "items": _ACTION},
    },
    "required": ["title", "cause", "confidence", "findings", "recommendations", "actions"],
    "additionalProperties": False,
}

# hanya gejala yang dikirim: scenario/category/description menyebut penyebab, sama dengan diberi kunci jawaban
ALERT_KEYS = ("alertname", "severity", "summary", "values", "alert_started_at")


class LLMError(Exception):
    """Diagnosis LLM tidak bisa dipakai."""


def build_prompt(inc: dict) -> str:
    alert = {k: inc.get(k) for k in ALERT_KEYS}
    return "Selidiki alert berikut.\n\n" + json.dumps(alert, ensure_ascii=False, default=str)


def make_client(cfg: Settings):
    import anthropic

    return anthropic.Anthropic(timeout=cfg.llm_timeout_s, max_retries=1)


def _final_json(response) -> dict:
    texts = [b.text for b in response.content if getattr(b, "type", None) == "text"]
    if not texts:
        raise LLMError("respons LLM tanpa teks")
    try:
        data = json.loads(texts[-1])
    except json.JSONDecodeError as e:
        raise LLMError(f"JSON LLM tidak valid: {e}") from e
    missing = [k for k in SCHEMA["required"] if k not in data]
    if missing:
        raise LLMError(f"JSON LLM kurang field: {', '.join(missing)}")
    return data


def analyze(inc: dict, toolbox: Toolbox, cfg: Settings = settings, client=None) -> dict:
    """Jalankan loop alat sampai LLM memberi diagnosis. Lempar LLMError bila gagal."""
    t0 = time.monotonic()
    messages = [{"role": "user", "content": build_prompt(inc)}]
    calls: list[str] = []
    tokens_in = tokens_out = 0
    try:
        client = client or make_client(cfg)
        for _ in range(cfg.llm_max_tool_calls + 2):
            left = cfg.llm_deadline_s - (time.monotonic() - t0)
            if left <= 0:
                raise LLMError(f"melewati batas waktu {cfg.llm_deadline_s:g} dtk")
            response = client.beta.messages.create(
                model=cfg.llm_model,
                max_tokens=16000,
                system=SYSTEM,
                tools=TOOLS,
                messages=messages,
                output_config={"effort": cfg.llm_effort, "format": {"type": "json_schema", "schema": SCHEMA}},
                cache_control={"type": "ephemeral"},  # percakapan dikirim ulang tiap putaran
                timeout=min(cfg.llm_timeout_s, left),
                # bila model utama menolak (klasifikasi keamanan), API mengulang di model cadangan dalam panggilan yang sama
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
            usage = getattr(response, "usage", None)
            tokens_in += sum(getattr(usage, k, None) or 0 for k in
                             ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            tokens_out += getattr(usage, "output_tokens", None) or 0
            if response.stop_reason == "refusal":
                raise LLMError("permintaan ditolak model (refusal)")
            if response.stop_reason == "max_tokens":
                raise LLMError("jawaban LLM terpotong (max_tokens)")
            if response.stop_reason != "tool_use":
                break
            results = []
            for block in response.content:
                if getattr(block, "type", None) != "tool_use":
                    continue
                if len(calls) >= cfg.llm_max_tool_calls:
                    text, failed_ = "batas panggilan alat tercapai; tulis diagnosis sekarang", True
                else:
                    calls.append(f"{block.name}({', '.join(f'{k}={v}' for k, v in block.input.items())})")
                    text, failed_ = toolbox.run(block.name, block.input)
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": text, "is_error": failed_})
            # isi asisten dikirim balik utuh (termasuk blok thinking); semua hasil alat dalam satu pesan
            messages += [{"role": "assistant", "content": response.content}, {"role": "user", "content": results}]
        else:
            raise LLMError("LLM terus memanggil alat tanpa memberi diagnosis")
        data = _final_json(response)
    except LLMError:
        raise
    except Exception as e:  # tanpa kunci, jaringan, 4xx/5xx setelah retry SDK
        raise LLMError(f"{type(e).__name__}: {str(e)[:200]}") from e

    return {
        "title": data["title"],
        "cause": data["cause"],
        "confidence": data["confidence"],
        "findings": list(data["findings"])[:5],
        "recommendations": list(data["recommendations"])[:3],
        "action_requests": list(data["actions"]),
        "engine": "llm",
        "model": getattr(response, "model", None) or cfg.llm_model,
        "tool_calls": calls,
        "llm": {"seconds": round(time.monotonic() - t0, 1), "input_tokens": tokens_in, "output_tokens": tokens_out},
    }


def failed(reason: str) -> dict:
    """Isi diagnosis saat LLM tidak bisa dipakai: tanpa dugaan dan tanpa tindakan."""
    return {
        "title": "Diagnosis gagal",
        "cause": "Analisis LLM tidak tersedia; penyebab belum diketahui.",
        "confidence": "-",
        "findings": [],
        "recommendations": ["Periksa manual: kondisi database saat alert tersimpan di detail insiden."],
        "action_requests": [],
        "engine": "gagal",
        "llm_error": reason,
    }


def render(diag: dict) -> list[str]:
    head = f"DIAGNOSIS [keyakinan {diag['confidence']}]: {diag['title']}"
    lines = [head, f"  {diag['cause']}"] + [f"  - {f}" for f in diag.get("findings") or []]
    if diag.get("tool_calls"):
        lines.append("  alat: " + ", ".join(diag["tool_calls"]))
    if diag.get("llm"):
        u = diag["llm"]
        lines.append(f"  LLM {diag.get('model')}: {u['seconds']} dtk, input {u['input_tokens']} / output {u['output_tokens']} token")
    if diag.get("llm_error"):
        lines.append(f"  LLM gagal: {diag['llm_error']}")
    return lines
