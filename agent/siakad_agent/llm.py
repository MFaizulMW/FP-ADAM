"""Analisis insiden oleh LLM (Claude).

Pembagian tugas (mode hybrid):
  * rule-based (diagnosis.py) tetap menghitung USULAN TINDAKAN dan policy tetap menyaringnya,
    jadi LLM tidak pernah bisa menyuruh agen menghentikan sesi;
  * LLM membaca snapshot + alert + hasil cek otomatis + tindakan yang sudah dijalankan,
    lalu menulis ANALISIS: judul, akar masalah, bukti, keyakinan, rekomendasi, dan penilaian tindakan.

Kalau LLM gagal (tanpa kunci, tanpa internet, timeout, ditolak, JSON rusak), pemanggil memakai
diagnosis rule-based apa adanya. Kunci API dibaca SDK dari ANTHROPIC_API_KEY dan tidak pernah dicatat.
"""
import json
import logging
import time

from .config import Settings, settings

log = logging.getLogger("agent.llm")

MAX_ROWS = 25          # baris per bagian snapshot yang dikirim (sisanya hanya dihitung)
MAX_TEXT = 600         # panjang maksimum satu teks (query/plan) yang dikirim
_DROP_KEYS = {"backend_start", "xact_start"}  # identitas teknis untuk verifikasi tindakan, tidak berguna untuk analisis

SYSTEM = """Kamu adalah DBA PostgreSQL senior yang menganalisis insiden pada database SIAKAD \
(sistem akademik kampus: mahasiswa, KRS, kelas, nilai, pembayaran) di PostgreSQL 16.

Kamu menerima: alert dari Grafana, snapshot kondisi database saat alert (pg_stat_activity, pg_locks, \
pg_stat_statements, EXPLAIN, pg_stat_user_tables, pengaturan), hasil pemeriksaan otomatis berbasis aturan, \
dan tindakan yang sudah dijalankan agen.

Tugasmu: tentukan akar masalah yang paling mungkin dan jelaskan untuk tim operasional.
- Dasarkan setiap kesimpulan pada angka atau baris di snapshot; sebut pid, tabel, query, atau nilai yang relevan.
- Bagian snapshot "settings" dibaca dari sesi agen sendiri (statement_timeout agen 5 detik, \
idle_in_transaction_session_timeout agen 10 detik). Aplikasi SIAKAD memakai nilainya sendiri (statement_timeout 15 detik), \
jadi jangan simpulkan timeout aplikasi dari bagian itu. Sesi agen dan exporter sudah dikecualikan dari daftar sesi.
- Hasil pemeriksaan otomatis bisa salah atau kurang lengkap. Kalau datanya menunjukkan hal lain, ikuti data dan katakan bedanya.
- Kalau data tidak cukup untuk yakin, turunkan keyakinan dan sebut data apa yang kurang. Jangan mengarang.
- Rekomendasi harus bisa langsung dikerjakan (perintah SQL, perubahan konfigurasi, atau perbaikan di aplikasi), \
urut dari yang paling mendesak.
- Nilai tindakan agen: apakah tepat sasaran, kurang, atau berisiko. Agen hanya boleh cancel/terminate sesi \
sesuai aturan; kamu tidak menjalankan tindakan apa pun.
- Laporan dibaca di grup Telegram dan harus SINGKAT, gaya catatan teknis, bukan esai:
  * title: maks 70 karakter. Contoh: "Seq Scan pada nilai: index mahasiswa_id hilang"
  * cause: 1-2 kalimat, maks 250 karakter.
  * findings: 3-5 butir, masing-masing maks 110 karakter, berupa fakta + angka. \
Contoh: "pid 5003 (siakad-api) menahan lock kelas, 18 sesi antre, terlama 6.4 dtk"
  * recommendations: 2-3 butir, masing-masing maks 140 karakter; kalau berupa SQL, tulis SQL-nya saja.
  * action_assessment: 1 kalimat, maks 120 karakter.
  Jangan mengulang angka yang sama di beberapa butir. Pilih bukti yang paling menentukan saja.
- Tulis dalam Bahasa Indonesia. Teks query/SQL tetap apa adanya."""

SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "Judul akar masalah, maks 70 karakter."},
        "cause": {"type": "string", "description": "Akar masalah, 1-2 kalimat, maks 250 karakter."},
        "confidence": {"type": "string", "enum": ["tinggi", "sedang", "rendah"]},
        "findings": {"type": "array", "items": {"type": "string"}, "description": "3-5 bukti dari snapshot, masing-masing maks 110 karakter."},
        "recommendations": {"type": "array", "items": {"type": "string"}, "description": "2-3 langkah perbaikan urut prioritas, masing-masing maks 140 karakter."},
        "action_assessment": {"type": "string", "description": "Penilaian tindakan agen, 1 kalimat, maks 120 karakter."},
    },
    "required": ["title", "cause", "confidence", "findings", "recommendations", "action_assessment"],
    "additionalProperties": False,
}


class LLMError(Exception):
    """Analisis LLM tidak bisa dipakai; pemanggil kembali ke diagnosis rule-based."""


# --------------------------------------------------------------------------- input
def _clip(v):
    if isinstance(v, str) and len(v) > MAX_TEXT:
        return v[:MAX_TEXT] + " …"
    return v


def _rows(rows: list) -> dict | list:
    out = [{k: _clip(v) for k, v in r.items() if k not in _DROP_KEYS} if isinstance(r, dict) else r for r in rows[:MAX_ROWS]]
    if len(rows) > MAX_ROWS:
        return {"total_baris": len(rows), f"{MAX_ROWS}_baris_pertama": out}
    return out


def compact_snapshot(snap: dict | None) -> dict:
    """Snapshot yang diringkas: tiap daftar dibatasi MAX_ROWS baris, teks panjang dipotong.
    Sesi 'idle in transaction' bisa ratusan baris saat connection exhaustion; yang penting jumlah dan polanya."""
    if not snap:
        return {"error": "snapshot tidak tersedia"}
    out = {}
    for k, v in snap.items():
        if isinstance(v, list):
            out[k] = _rows(v)
        elif isinstance(v, dict) and k == "scanned_tables":
            out[k] = v
        else:
            out[k] = _clip(v)
    return out


def _rule_view(diag: dict) -> dict:
    return {k: diag.get(k) for k in ("category", "title", "cause", "confidence", "findings", "recommendations")}


def _action_view(actions: list[dict], dry_run: bool) -> dict:
    return {
        "mode": "dry-run (hanya direncanakan)" if dry_run else "eksekusi nyata",
        "tindakan": [
            {k: a.get(k) for k in ("kind", "pid", "application_name", "usename", "status", "detail", "reason")}
            for a in actions
        ],
    }


def build_prompt(inc: dict, snap: dict | None, rule_diag: dict, actions: list[dict], dry_run: bool) -> str:
    alert = {k: inc.get(k) for k in ("alertname", "severity", "scenario", "category", "summary", "values", "alert_started_at")}
    parts = {
        "alert": alert,
        "hasil_pemeriksaan_otomatis": _rule_view(rule_diag),
        "tindakan_agen": _action_view(actions, dry_run),
        "snapshot": compact_snapshot(snap),
    }
    return (
        "Analisis insiden berikut. Data dalam JSON.\n\n"
        + json.dumps(parts, ensure_ascii=False, default=str, indent=1)
    )


# --------------------------------------------------------------------------- panggilan
def make_client(cfg: Settings):
    import anthropic  # impor di sini supaya mode rule tidak butuh paket ini

    # SDK sudah mengulang otomatis untuk 429/5xx/timeout (max_retries); timeout per percobaan dibatasi
    return anthropic.Anthropic(timeout=cfg.llm_timeout_s, max_retries=2)


def _text(response) -> str:
    for block in response.content:
        if getattr(block, "type", None) == "text":
            return block.text
    raise LLMError("respons LLM tanpa teks")


def analyze(inc: dict, snap: dict | None, rule_diag: dict, actions: list[dict], cfg: Settings = settings, client=None) -> dict:
    """Kembalikan diagnosis baru (rule_diag + analisis LLM). Lempar LLMError bila gagal."""
    t0 = time.monotonic()
    try:
        client = client or make_client(cfg)
        response = client.beta.messages.create(
            model=cfg.llm_model,
            max_tokens=16000,
            system=SYSTEM,
            messages=[{"role": "user", "content": build_prompt(inc, snap, rule_diag, actions, cfg.dry_run)}],
            output_config={"effort": cfg.llm_effort, "format": {"type": "json_schema", "schema": SCHEMA}},
            # bila model utama menolak (klasifikasi keamanan), API mengulang di model cadangan dalam panggilan yang sama
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
    except LLMError:
        raise
    except Exception as e:  # tanpa kunci, jaringan, 4xx/5xx setelah retry SDK
        raise LLMError(f"{type(e).__name__}: {str(e)[:200]}") from e

    if response.stop_reason == "refusal":
        raise LLMError("permintaan ditolak model (refusal)")
    if response.stop_reason == "max_tokens":
        raise LLMError("jawaban LLM terpotong (max_tokens)")
    try:
        data = json.loads(_text(response))
    except json.JSONDecodeError as e:
        raise LLMError(f"JSON LLM tidak valid: {e}") from e
    missing = [k for k in SCHEMA["required"] if k not in data]
    if missing:
        raise LLMError(f"JSON LLM kurang field: {', '.join(missing)}")

    usage = getattr(response, "usage", None)
    diag = dict(rule_diag)  # category & proposed_actions tetap dari rule-based
    diag.update({k: data[k] for k in ("title", "cause", "confidence", "action_assessment")})
    # pengaman bila model tetap terlalu panjang: jumlah butir sama dengan versi rule-based
    diag["findings"] = list(data["findings"])[:5]
    diag["recommendations"] = list(data["recommendations"])[:3]
    diag["engine"] = "llm"
    diag["model"] = getattr(response, "model", None) or cfg.llm_model
    diag["llm"] = {
        "seconds": round(time.monotonic() - t0, 1),
        "input_tokens": getattr(usage, "input_tokens", None),
        "output_tokens": getattr(usage, "output_tokens", None),
        "request_id": getattr(response, "_request_id", None),
    }
    diag["rule_based"] = _rule_view(rule_diag)
    return diag
