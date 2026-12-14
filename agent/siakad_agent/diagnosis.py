"""Tahap 2: diagnosis per kategori alert.

Fungsi di sini murni: snapshot (dict) masuk, diagnosis (dict) keluar. Tidak menyentuh database,
jadi mudah diuji. Tindakan (cancel/terminate) hanya DIUSULKAN di sini; eksekusinya di actions.py
setelah sesi diverifikasi ulang.

Bentuk diagnosis:
    category, title, cause, confidence ("tinggi"|"sedang"|"rendah"),
    findings[], recommendations[], proposed_actions[]
"""
import re
from collections import Counter

from . import policy
from .config import Settings

_TABLE_RE = re.compile(r"\b(?:from|update|into|join)\s+([a-z_][a-z0-9_]*)", re.I)
_SKIP_WORDS = {"select", "pg_sleep", "set", "values"}
_LOCK_WAITS_LIMIT = 30  # batas LIMIT query snapshot lock_waits


# --------------------------------------------------------------------------- util
def _diag(category, title, cause, confidence, findings, recommendations, proposals=None):
    return {
        "category": category,
        "title": title,
        "cause": cause,
        "confidence": confidence,
        "findings": findings,
        "recommendations": recommendations,
        "proposed_actions": proposals or [],
    }


def _proposal(kind, row, expect_state, age_field, min_age_s, reason):
    ok, why = policy.check(row.get("application_name"), row.get("usename"), kind)
    return {
        "kind": kind,
        "pid": row["pid"],
        "application_name": row.get("application_name"),
        "usename": row.get("usename"),
        "backend_start": row.get("backend_start"),  # identitas sesi: mencegah salah sasaran bila pid dipakai ulang
        "xact_start": row.get("xact_start"),        # identitas transaksi: transaksi baru = sasaran lain
        "expect_state": expect_state,
        "age_field": age_field,
        "min_age_s": min_age_s,
        "age_s": row.get(age_field),
        "reason": reason,
        "allowed": ok,
        "policy": why,
    }


def _tables(queries):
    c = Counter()
    for q in queries:
        for m in _TABLE_RE.findall(q or ""):
            if m.lower() not in _SKIP_WORDS and not m.lower().startswith("pg_"):
                c[m.lower()] += 1
    return c


def _short(q, n=90):
    return (q or "").replace("\n", " ")[:n]


def _fmt_age(v):
    return f"{v:g} dtk" if v is not None else "?"


# --------------------------------------------------------------------------- lock
def diagnose_lock(snap: dict, cfg: Settings) -> dict:
    waits = snap.get("lock_waits") or []
    roots = snap.get("root_blockers") or []
    if not waits:
        return _diag(
            "lock", "Tidak ada antrean lock saat snapshot",
            "Antrean sudah mereda sebelum snapshot diambil (alert berasal dari beberapa saat sebelumnya).",
            "rendah", ["sesi menunggu lock: 0"], ["Pantau apakah alert muncul lagi; bila ya, ambil snapshot saat antrean sedang terjadi."],
        )

    n = len(waits)
    n_txt = f"{n}+" if n >= _LOCK_WAITS_LIMIT else str(n)
    longest = max((w.get("waiting_s") or 0) for w in waits)
    apps = Counter(w.get("application_name") or "(tanpa nama)" for w in waits)
    tables = _tables(w.get("query") for w in waits)
    findings = [
        f"{n_txt} sesi menunggu lock; paling lama {_fmt_age(longest)}",
        "yang menunggu: " + ", ".join(f"{a} x{c}" for a, c in apps.most_common(3)),
    ]
    if tables:
        t, c = tables.most_common(1)[0]
        findings.append(f"tabel yang diperebutkan (dari query yang menunggu): {t} ({c} sesi)")
    target = tables.most_common(1)[0][0] if tables else "tabel yang sama"

    if not roots:
        return _diag(
            "lock", "Antrean lock tanpa pemegang tunggal",
            "Tidak ada sesi akar yang memegang lock (semua sesi saling menunggu): kemungkinan lingkaran tunggu/deadlock yang sedang diselesaikan PostgreSQL.",
            "rendah", findings, ["Cek counter deadlock dan log PostgreSQL."],
        )

    top = roots[0]
    age = top.get("xact_age_s")      # umur transaksi: SUDAH termasuk waktu antre sebelum mendapat lock, jadi bukan ukuran 'macet'
    hold = top.get("state_age_s")    # lama sesi berada di state sekarang: ukuran sebenarnya (idle = diam, active = lama query berjalan)
    n_roots = len(roots)
    findings.append(
        f"pemegang lock teratas: pid {top['pid']} ({top.get('application_name')}), state {top.get('state')} selama {_fmt_age(hold)} "
        f"(umur transaksi {_fmt_age(age)}), menahan {top.get('blocked_sessions')} sesi"
    )
    if top.get("query"):
        findings.append(f"query pemegang: {_short(top['query'])}")
    if n_roots > 1:
        findings.append(f"total {n_roots} pemegang lock berbeda pada snapshot ini")

    # --- pemegang macet: lama diam / lama menjalankan satu query sambil memegang lock
    if hold is not None and hold >= cfg.lock_root_min_age_s:
        state = top.get("state")
        kind = "terminate" if state == "idle in transaction" else "cancel"
        why = "transaksi diam (idle in transaction), hanya bisa diselesaikan dengan memutus sesi" if kind == "terminate" else "query berjalan terlalu lama"
        prop = _proposal(kind, top, state, "state_age_s", cfg.lock_root_min_age_s, f"pemegang lock teratas, menahan {top.get('blocked_sessions')} sesi; {why}")
        return _diag(
            "lock", f"Sesi macet memegang lock pada {target}",
            f"Satu sesi ({top.get('application_name')}, pid {top['pid']}) memegang lock sambil berada di state '{state}' selama {_fmt_age(hold)} sehingga {n_txt} sesi lain antre di belakangnya.",
            "tinggi", findings,
            [
                "Pastikan transaksi di aplikasi itu cepat di-commit/rollback; jangan menunggu proses lain sambil memegang lock.",
                "Pasang idle_in_transaction_session_timeout agar sesi diam tidak menahan lock tanpa batas.",
            ],
            [prop],
        )

    # --- kontensi: banyak sesi berebut, pemegang berganti-ganti
    if top.get("wait_event") == "PgSleep":
        findings.append("pemegang sedang menjalankan pekerjaan lambat (PgSleep) sambil memegang lock")
    queue_note = f" Umur transaksinya ({_fmt_age(age)}) sebagian besar adalah waktu antre sebelum mendapat lock." if age and hold is not None and age > hold + 1 else ""
    return _diag(
        "lock", f"Kontensi lock pada {target}",
        f"Banyak sesi berebut baris/tabel yang sama. Tidak ada sesi macet: pemegang lock saat ini baru {_fmt_age(hold)} di state '{top.get('state')}' "
        f"(ambang macet {cfg.lock_root_min_age_s:g} dtk) dan silih berganti.{queue_note} "
        "Antrean menumpuk karena setiap pemegang menahan lock terlalu lama dibanding laju permintaan.",
        "tinggi" if n >= 5 else "sedang", findings,
        [
            "Persingkat waktu memegang lock: pindahkan validasi/pekerjaan lambat ke luar transaksi atau ke sebelum lock diambil.",
            "Ganti pola SELECT ... FOR UPDATE lalu validasi dengan satu pernyataan atomik, mis. UPDATE ... SET terisi = terisi + 1 WHERE id = ? AND terisi < kuota.",
            "Tidak ada tindakan otomatis: menghentikan pemegang yang hanya memegang lock sebentar akan menggagalkan permintaan pengguna tanpa mengurangi antrean.",
        ],
    )


# --------------------------------------------------------------------------- connection
def diagnose_connection(snap: dict, cfg: Settings) -> dict:
    db = (snap.get("database") or [{}])[0]
    mx = db.get("max_connections") or 0
    cur = db.get("client_connections") or 0
    pct = round(100 * cur / mx, 1) if mx else None
    states = Counter()
    per_app = Counter()
    for r in snap.get("connections_by_state") or []:
        states[r["state"]] += r["sessions"]
        per_app[r.get("application_name") or "(tanpa nama)"] += r["sessions"]
    idle_tx = snap.get("idle_in_tx") or []
    n_idle_tx = states.get("idle in transaction", 0)

    findings = [f"koneksi klien {cur}/{mx}" + (f" ({pct}%)" if pct is not None else "")]
    if states:
        findings.append("per state: " + ", ".join(f"{k}={v}" for k, v in states.most_common()))
    if per_app:
        findings.append("per aplikasi: " + ", ".join(f"{a}={c}" for a, c in per_app.most_common(4)))

    # usulan tindakan: sesi idle in transaction yang sudah melewati ambang
    proposals, not_allowed = [], Counter()
    for r in idle_tx:
        age = r.get("state_age_s") or 0
        if age < cfg.conn_idle_min_age_s:
            continue
        p = _proposal("terminate", r, "idle in transaction", "state_age_s", cfg.conn_idle_min_age_s,
                      f"idle in transaction {_fmt_age(age)} (ambang {cfg.conn_idle_min_age_s:g} dtk): kemungkinan koneksi bocor")
        if p["allowed"]:
            proposals.append(p)
        else:
            not_allowed[p["application_name"] or "(tanpa nama)"] += 1
    proposals.sort(key=lambda p: -(p["age_s"] or 0))
    if idle_tx:
        oldest = max((r.get("state_age_s") or 0) for r in idle_tx)
        findings.append(f"sesi idle in transaction: {len(idle_tx)}, terlama diam {_fmt_age(oldest)}")
    if not_allowed:
        findings.append("tidak dihentikan karena kebijakan: " + ", ".join(f"{a} x{c}" for a, c in not_allowed.most_common()))

    share = (n_idle_tx / cur) if cur else 0
    leak_apps = Counter(r.get("application_name") or "(tanpa nama)" for r in idle_tx)
    if share >= 0.5 and leak_apps:
        app, c = leak_apps.most_common(1)[0]
        title, conf = "Kebocoran koneksi: banyak sesi idle in transaction", "tinggi"
        cause = (f"{n_idle_tx} dari {cur} koneksi berstatus 'idle in transaction'; sumber terbesar: aplikasi {app} ({c} sesi). "
                 "Aplikasi membuka koneksi/transaksi lalu tidak menutupnya sehingga slot koneksi habis.")
        recs = [
            "Pastikan koneksi selalu dikembalikan ke pool dan transaksi ditutup (blok finally / context manager).",
            "Gunakan pool koneksi terbatas (atau PgBouncer) alih-alih membuka koneksi baru per request.",
            "Pasang idle_in_transaction_session_timeout agar sesi bocor diputus otomatis oleh PostgreSQL.",
        ]
    elif states.get("active", 0) >= 0.5 * max(cur, 1):
        title, conf = "Koneksi habis karena banyak query aktif", "sedang"
        top = (snap.get("top_queries_mean") or [{}])[0]
        cause = f"Mayoritas koneksi sedang menjalankan query. Query rata-rata terlama: {_short(top.get('query'))} ({top.get('mean_ms')} ms)."
        recs = ["Periksa dan optimalkan query terlama (index/EXPLAIN).", "Batasi konkurensi di sisi aplikasi atau tambah pooler."]
    elif states.get("idle", 0) >= 0.5 * max(cur, 1):
        title, conf = "Koneksi habis karena banyak koneksi idle", "sedang"
        cause = "Mayoritas koneksi idle: klien menahan koneksi tanpa memakainya (pool terlalu besar atau tanpa pooler)."
        recs = ["Kecilkan ukuran pool klien atau gunakan PgBouncer.", "Atur idle_session_timeout bila sesuai."]
    else:
        title, conf = "Koneksi tinggi, penyebab belum jelas", "rendah"
        cause = "Komposisi state koneksi tidak didominasi satu jenis."
        recs = ["Tinjau snapshot per aplikasi dan top query secara manual."]
    return _diag("connection", title, cause, conf, findings, recs, proposals)


# --------------------------------------------------------------------------- transaction
def diagnose_transaction(snap: dict, cfg: Settings) -> dict:
    txs = snap.get("oldest_transactions") or []
    old = [t for t in txs if (t.get("xact_age_s") or 0) >= cfg.tx_max_age_s]
    if not old:
        top_age = txs[0].get("xact_age_s") if txs else None
        return _diag(
            "transaction", "Tidak ada transaksi melewati ambang saat snapshot",
            f"Transaksi tertua saat ini {_fmt_age(top_age)} (ambang {cfg.tx_max_age_s:g} dtk); kemungkinan sudah selesai sebelum snapshot diambil.",
            "rendah", [f"transaksi tertua: {_fmt_age(top_age)}"], ["Pantau apakah alert muncul lagi."],
        )

    blockers = {r["pid"]: r.get("blocked_sessions") for r in (snap.get("root_blockers") or [])}
    t0 = old[0]
    tables = ", ".join(t0.get("locked_tables") or []) or "(tidak ada tabel terkunci)"
    findings = [
        f"{len(old)} transaksi melewati ambang {cfg.tx_max_age_s:g} dtk",
        f"tertua: pid {t0['pid']} ({t0.get('application_name')}), state {t0.get('state')}, berumur {_fmt_age(t0.get('xact_age_s'))}",
        f"tabel yang dikunci: {tables}",
    ]
    if blockers.get(t0["pid"]):
        findings.append(f"transaksi ini menahan {blockers[t0['pid']]} sesi lain")
    if t0.get("query"):
        findings.append(f"query terakhir: {_short(t0['query'])}")

    proposals, not_allowed, active_busy = [], Counter(), 0
    for t in old:
        state = t.get("state")
        sa = t.get("state_age_s") or 0
        if state == "idle in transaction" and sa >= cfg.conn_idle_min_age_s:
            kind, min_age = "terminate", cfg.conn_idle_min_age_s
            why = f"transaksi {_fmt_age(t.get('xact_age_s'))} (ambang {cfg.tx_max_age_s:g} dtk) dan diam {_fmt_age(sa)}"
        elif state == "active" and sa >= cfg.tx_max_age_s:
            kind, min_age = "cancel", cfg.tx_max_age_s
            why = f"satu query berjalan {_fmt_age(sa)} di dalam transaksi {_fmt_age(t.get('xact_age_s'))}"
        else:
            active_busy += 1   # transaksi panjang tetapi sedang aktif bekerja / baru sebentar diam: bukan sesi macet
            continue
        p = _proposal(kind, t, state, "state_age_s", min_age, why)
        proposals.append(p)  # yang ditolak kebijakan tetap dicatat (jejak: "dilewati: ...") oleh actions.execute
        if not p["allowed"]:
            not_allowed[f"{p['application_name'] or '(tanpa nama)'}: {p['policy']}"] += 1
    if active_busy:
        findings.append(f"{active_busy} transaksi panjang lain sedang aktif bekerja atau baru sebentar diam: tidak ada tindakan otomatis")
    if not_allowed:
        findings.append("tidak dihentikan karena kebijakan: " + "; ".join(not_allowed))

    if t0.get("state") == "idle in transaction":
        cause = (f"Transaksi dibiarkan terbuka tanpa aktivitas ({_fmt_age(t0.get('state_age_s'))} terakhir) sambil memegang lock pada {tables}. "
                 "Pola umum: aplikasi menunggu proses lain (mis. memanggil layanan eksternal) di dalam transaksi, atau lupa commit/rollback.")
        conf = "tinggi"
    else:
        cause = f"Query berjalan sangat lama dalam satu transaksi ({_short(t0.get('query'))})."
        conf = "sedang"
    return _diag(
        "transaction", f"Transaksi panjang oleh {t0.get('application_name') or 'sesi tanpa nama'}", cause, conf, findings,
        [
            "Panggil layanan eksternal (mis. payment gateway) di luar transaksi; buka transaksi hanya untuk operasi database.",
            "Pasang idle_in_transaction_session_timeout (mis. 30 dtk) untuk job dan aplikasi.",
            "Transaksi panjang menahan VACUUM (xmin) sehingga dead tuple menumpuk; selesaikan secepatnya.",
        ],
        proposals,
    )


# --------------------------------------------------------------------------- pintu masuk
DIAGNOSERS = {"lock": diagnose_lock, "connection": diagnose_connection, "transaction": diagnose_transaction}


def diagnose(category: str, snap: dict, cfg: Settings) -> dict:
    if snap.get("error"):
        return _diag(
            category, "Snapshot gagal, diagnosis tidak bisa dibuat", snap["error"], "rendah",
            [snap["error"]], ["Periksa ketersediaan database dan hak akses role agent (GET /health/db)."],
        )
    fn = DIAGNOSERS.get(category)
    if fn is None:
        return _diag(
            category, f"Belum ada modul diagnosis untuk kategori '{category}'",
            "Snapshot tersimpan di insiden untuk analisis manual.", "rendah",
            [f"kategori yang sudah didukung: {', '.join(DIAGNOSERS)}"], [],
        )
    return fn(snap, cfg)


def render(diag: dict) -> list[str]:
    """Baris ringkas untuk log agen."""
    lines = [f"DIAGNOSIS [{diag['category']}] {diag['title']} (keyakinan {diag['confidence']})", f"  penyebab: {diag['cause']}"]
    lines += [f"  bukti: {f}" for f in diag["findings"]]
    lines += [f"  saran: {r}" for r in diag["recommendations"]]
    return lines
