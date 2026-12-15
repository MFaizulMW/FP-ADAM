"""Tahap 4: resume report insiden.

Dua bentuk dari data insiden yang sama:
  * telegram_text(): ringkas, teks polos, untuk grup Telegram
  * markdown():      lengkap, disimpan ke <data_dir>/reports/<id>-<phase>.md

Fase:
  * firing   — dikirim setelah diagnosis + tindakan: apa yang terjadi, akar masalah, tindakan agen, rekomendasi
  * resolved — dikirim saat alert pulih: durasi, kondisi SEBELUM vs SESUDAH
Fungsi di sini murni (dict masuk, teks keluar) sehingga mudah diuji.
"""
from collections import Counter
from datetime import datetime

from .config import Settings, settings

MAX_FINDINGS_TG = 5
MAX_RECS_TG = 3
MAX_ACTIONS_TG = 5
# batas panjang pesan Telegram yang kita inginkan (batas Telegram sendiri 4096); laporan lengkap ada di Markdown
MAX_TG_CHARS = 1800
# bila pesan masih kepanjangan, coba versi yang makin ringkas: jumlah bukti/rekomendasi/tindakan, panjang tiap butir, penilaian
_SHRINK_STEPS = [
    dict(nf=MAX_FINDINGS_TG, nr=MAX_RECS_TG, na=MAX_ACTIONS_TG, cut=None, assess=True),
    dict(nf=4, nr=3, na=3, cut=200, assess=True),
    dict(nf=3, nr=2, na=3, cut=150, assess=True),
    dict(nf=3, nr=2, na=2, cut=110, assess=False),
    dict(nf=2, nr=2, na=1, cut=90, assess=False),
]

_ACTION_STATUS = {
    "dry_run": "direncanakan (dry-run)",
    "berhasil": "berhasil",
    "terkirim": "sinyal terkirim",
    "gagal": "gagal",
    "dilewati": "dilewati",
}

MIN_BLOAT_ROWS = 10_000


# --------------------------------------------------------------------------- util
def _ts(iso: str | None) -> str:
    if not iso:
        return "-"
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).strftime("%d-%m-%Y %H:%M:%S UTC")
    except ValueError:
        return iso


def _dur(seconds) -> str:
    if seconds is None:
        return "-"
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    parts = ([f"{h} jam"] if h else []) + ([f"{m} mnt"] if m else []) + [f"{s} dtk"]
    return " ".join(parts)


def metrics(snap: dict | None) -> dict:
    """Angka kunci dari satu snapshot, dipakai untuk 'kondisi saat alert' dan perbandingan sebelum/sesudah."""
    if not snap or snap.get("error"):
        return {}
    db = (snap.get("database") or [{}])[0]
    states = Counter()
    for r in snap.get("connections_by_state") or []:
        states[r.get("state")] += r.get("sessions") or 0
    oldest = snap.get("oldest_transactions") or []
    tables = snap.get("table_stats") or []
    # tabel kecil (mis. chaos_scenario 1 baris = 100% dead) tidak bermakna; ambang sama dengan alert DeadTupleRatioHigh
    sized = [t for t in tables if (t.get("n_live_tup") or 0) + (t.get("n_dead_tup") or 0) >= MIN_BLOAT_ROWS]
    worst = max(sized, key=lambda t: t.get("dead_pct") or 0, default=None)
    top_mean = snap.get("top_queries_mean") or []
    return {
        "koneksi": f"{db.get('client_connections', '?')}/{db.get('max_connections', '?')}",
        "idle in transaction": states.get("idle in transaction", 0),
        "sesi menunggu lock": len(snap.get("lock_waits") or []),
        "transaksi terlama": f"{oldest[0].get('xact_age_s')} dtk" if oldest and oldest[0].get("xact_age_s") is not None else "0 dtk",
        "query rata-rata terlama": f"{top_mean[0].get('mean_ms')} ms" if top_mean else "-",
        "deadlock (kumulatif)": db.get("deadlocks", "-"),
        "temp file (kumulatif)": f"{(db.get('temp_bytes') or 0) / 1e6:.0f} MB",
        "cache hit": f"{db.get('cache_hit_pct', '-')}%",
        "dead tuple tertinggi": f"{worst.get('table_name')} {worst.get('dead_pct')}%" if worst and worst.get("dead_pct") else "-",
    }


def _action_lines(inc: dict) -> list[str]:
    acts = inc.get("actions") or []
    if not acts:
        return []
    return [
        f"{a.get('kind')} pid {a.get('pid')} ({a.get('application_name')}) — {_ACTION_STATUS.get(a.get('status'), a.get('status'))}: {a.get('detail')}"
        for a in acts
    ]


def _action_header(inc: dict) -> str:
    if not inc.get("actions"):
        return "TINDAKAN AGEN: tidak ada tindakan otomatis (perlu keputusan manusia, lihat rekomendasi)"
    mode = "DRY-RUN, belum ada sesi yang dihentikan" if inc.get("actions_dry_run", True) else "EKSEKUSI"
    counts = Counter(a.get("status") for a in inc["actions"])
    tally = ", ".join(f"{n} {_ACTION_STATUS.get(k, k)}" for k, n in counts.most_common())
    return f"TINDAKAN AGEN [{mode}]: {tally}"


def _values(inc: dict) -> str:
    vals = inc.get("values") or {}
    return ", ".join(f"{k}={v:g}" if isinstance(v, (int, float)) else f"{k}={v}" for k, v in vals.items())


def _engine(diag: dict) -> str:
    """Siapa yang menulis analisis: LLM atau aturan (dengan alasan bila LLM gagal)."""
    if diag.get("engine") == "llm":
        return f"LLM ({diag.get('model')})"
    if diag.get("llm_error"):
        return f"rule-based (LLM gagal: {diag['llm_error'][:80]})"
    return "rule-based"


def _link(inc: dict, cfg: Settings) -> str:
    return f"{cfg.public_url.rstrip('/')}/incidents/{inc['id']}/report"


# --------------------------------------------------------------------------- Telegram
def telegram_text(inc: dict, phase: str, cfg: Settings = settings) -> str:
    if phase == "resolved":
        return _fit(_telegram_resolved(inc, cfg))
    for step in _SHRINK_STEPS:
        text = _telegram_firing(inc, cfg, **step)
        if len(text) <= MAX_TG_CHARS:
            return text
    return _fit(text)


def _cut(text: str, n: int | None) -> str:
    text = str(text)
    return text if n is None or len(text) <= n else text[: n - 1].rstrip() + "…"


def _fit(text: str, limit: int = MAX_TG_CHARS) -> str:
    """Pengaman terakhir: potong bagian tengah, pertahankan 2 baris terakhir (tautan laporan lengkap & ID)."""
    if len(text) <= limit:
        return text
    lines = text.split("\n")
    tail = "\n".join(["…(dipotong, lihat laporan lengkap)", ""] + lines[-2:])
    return text[: max(0, limit - len(tail) - 1)].rstrip() + "\n" + tail


def _telegram_firing(inc: dict, cfg: Settings, nf: int = MAX_FINDINGS_TG, nr: int = MAX_RECS_TG,
                     na: int = MAX_ACTIONS_TG, cut: int | None = None, assess: bool = True) -> str:
    diag = inc.get("diagnosis") or {}
    lines = [
        f"🔴 RESUME INSIDEN — {inc['alertname']} ({inc.get('severity')})",
        f"Skenario: {inc.get('scenario')} · Kategori: {inc.get('category')}",
        f"Mulai: {_ts(inc.get('alert_started_at') or inc.get('opened_at'))}",
    ]
    if inc.get("summary"):
        lines.append(f"Alert: {inc['summary']}")
    if _values(inc):
        lines.append(f"Nilai saat alert: {_values(inc)}")

    lines += ["", f"AKAR MASALAH (keyakinan {diag.get('confidence', '-')}) — analisis: {_engine(diag)}", diag.get("title", "diagnosis belum tersedia")]
    if diag.get("cause"):
        lines.append(_cut(diag["cause"], cut and cut * 2))

    findings = diag.get("findings") or []
    if findings:
        lines += ["", "BUKTI"] + [f"• {_cut(f, cut)}" for f in findings[:nf]]
        if len(findings) > nf:
            lines.append(f"• … {len(findings) - nf} bukti lain di laporan lengkap")

    lines += ["", _action_header(inc)]
    acts = _action_lines(inc)
    lines += [f"• {_cut(a, cut)}" for a in acts[:na]]
    if len(acts) > na:
        lines.append(f"• … {len(acts) - na} tindakan lain di laporan lengkap")
    if assess and diag.get("action_assessment"):
        lines.append(f"Penilaian: {_cut(diag['action_assessment'], cut)}")

    recs = diag.get("recommendations") or []
    if recs:
        lines += ["", "REKOMENDASI"] + [f"{i}. {_cut(r, cut and cut + 40)}" for i, r in enumerate(recs[:nr], 1)]

    m = metrics((inc.get("snapshots") or {}).get("firing"))
    if m:
        keys = ("koneksi", "sesi menunggu lock", "idle in transaction", "transaksi terlama", "query rata-rata terlama")
        lines += ["", "KONDISI DB SAAT ALERT", " · ".join(f"{k} {m[k]}" for k in keys)]

    lines += ["", f"Laporan lengkap: {_link(inc, cfg)}", f"ID: {inc['id']}"]
    return "\n".join(lines)


def _telegram_resolved(inc: dict, cfg: Settings) -> str:
    diag = inc.get("diagnosis") or {}
    lines = [
        f"✅ PULIH — {inc['alertname']} ({inc.get('scenario')})",
        f"Durasi insiden: {_dur(inc.get('duration_s'))} · pulih {_ts(inc.get('resolved_at'))}",
        f"Akar masalah: {diag.get('title', '-')}",
    ]
    acts = inc.get("actions") or []
    if acts:
        lines.append(_action_header(inc))
    else:
        lines.append("Tindakan agen: tidak ada (pulih setelah penanganan/skenario dimatikan)")

    lines += ["", "SEBELUM → SESUDAH"] + _before_after(inc, as_table=False)
    recs = diag.get("recommendations") or []
    if recs:
        lines += ["", "Tindak lanjut permanen:"] + [f"{i}. {r}" for i, r in enumerate(recs[:2], 1)]
    lines += ["", f"Laporan lengkap: {_link(inc, cfg)}", f"ID: {inc['id']}"]
    return "\n".join(lines)


def _before_after(inc: dict, as_table: bool) -> list[str]:
    snaps = inc.get("snapshots") or {}
    before, after = metrics(snaps.get("firing")), metrics(snaps.get("resolved"))
    if not before and not after:
        return ["(snapshot tidak tersedia)"]
    keys = list(before or after)
    if as_table:
        out = ["| Metrik | Saat alert | Setelah pulih |", "|---|---|---|"]
        out += [f"| {k} | {before.get(k, '-')} | {after.get(k, '-')} |" for k in keys]
        return out
    # di Telegram tampilkan yang berubah saja (ditambah koneksi sebagai acuan)
    out = [f"• {k}: {before.get(k, '-')} → {after.get(k, '-')}" for k in keys if k == "koneksi" or before.get(k) != after.get(k)]
    return out or ["• tidak ada perubahan berarti pada metrik utama"]


# --------------------------------------------------------------------------- Markdown
def markdown(inc: dict, phase: str, cfg: Settings = settings) -> str:
    diag = inc.get("diagnosis") or {}
    title = "Insiden pulih" if phase == "resolved" else "Insiden aktif"
    md = [
        f"# Resume insiden {inc['alertname']} — {title}",
        "",
        "| | |",
        "|---|---|",
        f"| ID | `{inc['id']}` |",
        f"| Alert | {inc['alertname']} (severity {inc.get('severity')}) |",
        f"| Skenario / kategori | {inc.get('scenario')} / {inc.get('category')} |",
        f"| Mulai | {_ts(inc.get('alert_started_at') or inc.get('opened_at'))} |",
        f"| Pulih | {_ts(inc.get('resolved_at')) if inc.get('resolved_at') else 'masih berlangsung'} |",
        f"| Durasi | {_dur(inc.get('duration_s')) if inc.get('duration_s') is not None else '-'} |",
    ]
    if inc.get("summary"):
        md.append(f"| Ringkasan alert | {inc['summary']} |")
    if _values(inc):
        md.append(f"| Nilai saat alert | {_values(inc)} |")

    md.append(f"| Analisis oleh | {_engine(diag)} |")
    md += ["", "## Akar masalah", "", f"**{diag.get('title', 'diagnosis belum tersedia')}** (keyakinan {diag.get('confidence', '-')})", ""]
    if diag.get("cause"):
        md += [diag["cause"], ""]
    if diag.get("findings"):
        md += ["### Bukti", ""] + [f"- {f}" for f in diag["findings"]] + [""]

    md += ["## Tindakan agen", "", _action_header(inc).split(": ", 1)[-1].capitalize(), ""]
    acts = inc.get("actions") or []
    if acts:
        md += ["| Waktu | Tindakan | PID | Aplikasi | Status | Keterangan |", "|---|---|---|---|---|---|"]
        md += [
            f"| {_ts(a.get('ts'))} | {a.get('kind')} | {a.get('pid')} | {a.get('application_name')} | "
            f"{_ACTION_STATUS.get(a.get('status'), a.get('status'))} | {a.get('detail')} |"
            for a in acts
        ]
        md.append("")
    if diag.get("action_assessment"):
        md += [f"**Penilaian tindakan:** {diag['action_assessment']}", ""]

    if diag.get("recommendations"):
        md += ["## Rekomendasi", ""] + [f"{i}. {r}" for i, r in enumerate(diag["recommendations"], 1)] + [""]

    if phase == "resolved":
        md += ["## Kondisi sebelum vs sesudah", ""] + _before_after(inc, as_table=True) + [""]
    else:
        m = metrics((inc.get("snapshots") or {}).get("firing"))
        if m:
            md += ["## Kondisi database saat alert", "", "| Metrik | Nilai |", "|---|---|"]
            md += [f"| {k} | {v} |" for k, v in m.items()] + [""]

    rb = diag.get("rule_based")
    if rb:
        md += ["## Pembanding: pemeriksaan rule-based", "", f"**{rb.get('title')}** (keyakinan {rb.get('confidence')})", ""]
        if rb.get("cause"):
            md += [rb["cause"], ""]
        md += [f"- {f}" for f in rb.get("findings") or []] + [""]
    llm = diag.get("llm")
    if llm:
        md += [f"_LLM: {llm.get('seconds')} dtk, input {llm.get('input_tokens')} / output {llm.get('output_tokens')} token._", ""]

    snap = (inc.get("snapshots") or {}).get("firing") or {}
    top = snap.get("top_queries_mean") or []
    if top:
        md += ["## Query dengan rata-rata waktu tertinggi (saat alert)", "", "| Mean ms | Calls | Query |", "|---|---|---|"]
        md += [f"| {q.get('mean_ms')} | {q.get('calls')} | `{(q.get('query') or '').replace(chr(10), ' ').replace('|', '/')[:120]}` |" for q in top[:5]]
        md.append("")

    md += ["---", f"Dibuat otomatis oleh agen SIAKAD. Data mentah: `GET /incidents/{inc['id']}`."]
    return "\n".join(md) + "\n"
