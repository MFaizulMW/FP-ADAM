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

from . import plans, policy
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


def _num(x) -> str:
    """Angka dengan pemisah ribuan titik (format Indonesia), tanpa menyentuh teks lain seperti SQL."""
    return f"{x:,}".replace(",", ".")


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


# --------------------------------------------------------------------------- slow_query
def _index_covers(indexes: list[str], col: str) -> bool:
    for d in indexes or []:
        cols = d.split("(", 1)[1] if "(" in d else ""
        if re.search(rf"\b{re.escape(col)}\b", cols):
            return True
    return False


def _index_sql(table: str, col: str, op: str) -> str:
    if op in ("~~*", "~~"):
        return f"CREATE INDEX CONCURRENTLY idx_{table}_{col}_trgm ON {table} USING gin ({col} gin_trgm_ops);"
    return f"CREATE INDEX CONCURRENTLY idx_{table}_{col} ON {table} ({col});"


def diagnose_slow_query(snap: dict, cfg: Settings) -> dict:
    tops = snap.get("top_queries_mean") or snap.get("top_queries_total") or []
    if not tops:
        return _diag("slow_query", "Tidak ada data query di pg_stat_statements", "Statistik kosong (mungkin baru di-reset).", "rendah",
                     ["pg_stat_statements tidak mengembalikan query"], ["Ulangi diagnosis setelah beban berjalan beberapa saat."])
    top = tops[0]
    findings = [
        f"query terlambat teratas: rata-rata {top.get('mean_ms')} ms, maks {top.get('max_ms')} ms, {top.get('calls')} panggilan",
        f"query: {_short(top.get('query'), 110)}",
    ]
    scanned = snap.get("scanned_tables") or {}
    big, recs, sqls = [], [], []
    for ex in snap.get("explain") or []:
        for sc in ex.get("seq_scans", []):
            tbl = sc["table"].split(".")[-1]
            n = (scanned.get(tbl) or {}).get("n_live_tup") or 0
            if n >= 10_000 or sc["cost_end"] >= 1_000:
                big.append((ex, sc, tbl, n))

    missing = False
    for ex, sc, tbl, n in big[:3]:
        info = scanned.get(tbl) or {}
        cols = plans.filter_columns(sc.get("filter"))
        size = f"~{_num(n)} baris" if n else f"biaya {sc['cost_end']:g}"
        findings.append(f"Seq Scan pada tabel {tbl} ({size}), filter: {_short(sc.get('filter'), 90)}")
        for col, op in cols:
            if _index_covers(info.get("indexes"), col):
                findings.append(f"  kolom {col}: sudah ada index tetapi tidak dipakai (periksa ANALYZE/tipe data)")
            else:
                missing = True
                findings.append(f"  kolom {col}: tidak ada index yang mencakupnya")
                sqls.append(_index_sql(tbl, col, op))
    if big:
        tbl0 = big[0][2]
        title = f"Query lambat akibat Seq Scan pada {tbl0}"
        if missing:
            cause = (f"Query terlambat membaca seluruh tabel {tbl0} (Seq Scan) karena tidak ada index pada kolom yang dipakai untuk menyaring. "
                     "Pola ini sesuai dengan index yang hilang/belum dibuat.")
            conf = "tinggi"
            recs = ["Buat index yang hilang (CONCURRENTLY agar tidak mengunci tabel):"] + [f"  {q}" for q in dict.fromkeys(sqls)]
        else:
            cause = f"Query terlambat melakukan Seq Scan pada {tbl0} meski ada index yang relevan; kemungkinan statistik usang atau tipe data tidak cocok."
            conf = "sedang"
            recs = ["Jalankan ANALYZE pada tabel itu dan bandingkan lagi dengan EXPLAIN ANALYZE.", "Pastikan tipe parameter sama dengan tipe kolom (hindari cast implisit)."]
        recs.append("Setelah index dibuat, reset statistik (pg_stat_statements_reset) lalu ukur ulang.")
    else:
        explained = [e for e in snap.get("explain") or [] if "plan" in e]
        title, conf = "Query lambat, tidak terlihat Seq Scan besar", "rendah"
        cause = "Rencana eksekusi tidak menunjukkan Seq Scan pada tabel besar" + ("." if explained else " (rencana tidak bisa diambil).")
        recs = ["Tinjau rencana lengkap dengan EXPLAIN (ANALYZE, BUFFERS) di lingkungan uji.", "Periksa kontensi lock dan beban bersamaan (kategori lock/connection)."]
        if not explained:
            findings.append("EXPLAIN tidak tersedia: " + "; ".join(e.get("error", "?") for e in (snap.get("explain") or [])[:2]))
    return _diag("slow_query", title, cause, conf, findings, recs)


# --------------------------------------------------------------------------- temp_file / resource
def _temp_mb(r):
    return (r.get("temp_blks_written") or 0) * 8 / 1024


def diagnose_heavy(snap: dict, cfg: Settings, category: str) -> dict:
    seen, qs = set(), []
    for k in ("top_queries_total", "top_queries_mean"):
        for r in snap.get(k) or []:
            if r["queryid"] not in seen:
                seen.add(r["queryid"])
                qs.append(r)
    db = (snap.get("database") or [{}])[0]
    work_mem = next((f"{r['setting']}{r.get('unit') or ''}" for r in snap.get("settings") or [] if r["name"] == "work_mem"), "?")
    findings = [f"temp file kumulatif database: {db.get('temp_files')} file / {(db.get('temp_bytes') or 0) / 1e6:.0f} MB; work_mem = {work_mem}"]
    by_temp = sorted(qs, key=_temp_mb, reverse=True)
    heavy = by_temp[0] if by_temp and _temp_mb(by_temp[0]) > 1 else None
    recs = [
        "Pra-agregasi hasil laporan (materialized view) dan segarkan terjadwal, bukan menghitung ulang tiap permintaan.",
        "Jadwalkan/batasi laporan berat di luar jam sibuk agar tidak berebut CPU dan disk dengan transaksi normal.",
        "Bila perlu, naikkan work_mem hanya untuk sesi laporan (SET LOCAL work_mem = '64MB'), bukan global.",
    ]
    if heavy:
        findings.append(f"query dengan temp file terbesar: {_temp_mb(heavy):.0f} MB ditulis ke disk, rata-rata {heavy.get('mean_ms')} ms, {heavy.get('calls')} panggilan")
        findings.append(f"query: {_short(heavy.get('query'), 110)}")
        ex = next((e for e in snap.get("explain") or [] if e["queryid"] == heavy["queryid"] and "plan" in e), None)
        if ex and ex.get("heavy_nodes"):
            top_nodes = sorted(ex["heavy_nodes"], key=lambda n: -n["rows"])[:3]
            findings.append("node berat pada rencana: " + ", ".join(f"{n['node']} (~{_num(n['rows'])} baris)" for n in top_nodes))
        for sc in (ex or {}).get("seq_scans", [])[:2]:
            findings.append(f"Seq Scan pada {sc['table']} (biaya {sc['cost_end']:g})")
        title = "Query berat menulis temp file ke disk" if category == "temp_file" else "CPU tinggi akibat query berat"
        cause = (f"Satu query agregasi/pengurutan besar tidak muat dalam work_mem ({work_mem}) sehingga menumpahkan {_temp_mb(heavy):.0f} MB ke disk "
                 "dan memakan CPU; query lain ikut melambat.")
        return _diag(category, title, cause, "tinggi", findings, recs)

    if qs:
        top = qs[0]
        findings.append(f"query dengan total waktu terbesar: {top.get('total_ms')} ms ({top.get('calls')} panggilan): {_short(top.get('query'), 100)}")
    title = "CPU tinggi, belum ada query dengan temp file besar" if category == "resource" else "Temp file naik, query penyebab tidak terlihat"
    return _diag(category, title, "Tidak ada query yang menulis temp file besar pada statistik saat ini; penyebab perlu ditinjau dari query dengan total waktu terbesar.",
                 "rendah", findings, recs[:2])


def diagnose_temp_file(snap, cfg):
    return diagnose_heavy(snap, cfg, "temp_file")


def diagnose_resource(snap, cfg):
    return diagnose_heavy(snap, cfg, "resource")


# --------------------------------------------------------------------------- bloat
def diagnose_bloat(snap: dict, cfg: Settings) -> dict:
    rows = [t for t in snap.get("table_stats") or [] if (t.get("dead_pct") or 0) >= 20 and (t.get("n_live_tup") or 0) + (t.get("n_dead_tup") or 0) >= 10_000]
    if not rows:
        return _diag("bloat", "Tidak ada tabel dengan dead tuple tinggi saat snapshot", "Rasio dead tuple sudah turun (autovacuum mungkin sudah bekerja).", "rendah",
                     [f"tabel teratas: {(snap.get('table_stats') or [{}])[0].get('table_name')} {(snap.get('table_stats') or [{}])[0].get('dead_pct')}%"], ["Pantau ulang."])
    t0 = rows[0]
    name = t0["table_name"].split(".")[-1]
    off = [t for t in rows if any("autovacuum_enabled=false" in (o or "") for o in (t.get("reloptions") or []))]
    findings = []
    for t in rows[:3]:
        mb = (t.get("total_bytes") or 0) / 1e6
        findings.append(f"{t['table_name']}: {t['dead_pct']}% dead tuple ({_num(t['n_dead_tup'])} baris), ukuran {mb:.0f} MB, autovacuum terakhir {t.get('last_autovacuum') or 'belum pernah'}")
    for t in off:
        findings.append(f"{t['table_name']}: autovacuum DIMATIKAN lewat storage parameter ({', '.join(t['reloptions'])})")
    job = [a for a in snap.get("connections_by_state") or [] if (a.get("application_name") or "").startswith("siakad-job-update")]
    if job:
        findings.append(f"ada sesi {job[0]['application_name']} (UPDATE massal) yang aktif")
    long_tx = [x for x in snap.get("oldest_transactions") or [] if (x.get("xact_age_s") or 0) >= cfg.tx_max_age_s]
    if long_tx:
        findings.append(f"transaksi tertua berumur {_fmt_age(long_tx[0]['xact_age_s'])} menahan pembersihan (xmin)")

    if off:
        cause = f"Autovacuum dimatikan pada tabel {name} sehingga baris lama dari UPDATE massal tidak pernah dibersihkan dan tabel membengkak."
        conf = "tinggi"
    elif long_tx:
        cause = f"Dead tuple pada {name} tidak bisa dibersihkan karena ada transaksi lama yang menahan xmin."
        conf = "sedang"
    else:
        cause = f"UPDATE massal pada {name} menghasilkan dead tuple lebih cepat daripada kecepatan autovacuum."
        conf = "sedang"
    recs = []
    if off:
        recs.append(f"Aktifkan lagi autovacuum: ALTER TABLE {name} RESET (autovacuum_enabled);")
    recs += [
        f"Bersihkan sekarang: VACUUM (ANALYZE) {name};  (perlu hak pemilik tabel; agen belum menjalankannya otomatis)",
        f"Buat autovacuum lebih agresif untuk tabel ini: ALTER TABLE {name} SET (autovacuum_vacuum_scale_factor = 0.02);",
        "Pecah UPDATE massal menjadi batch kecil dengan jeda agar autovacuum sempat bekerja.",
    ]
    return _diag("bloat", f"Table bloat pada {name}", cause, conf, findings, recs)


# --------------------------------------------------------------------------- deadlock
def diagnose_deadlock(snap: dict, cfg: Settings) -> dict:
    db = (snap.get("database") or [{}])[0]
    findings = [f"counter deadlock database (kumulatif): {db.get('deadlocks')}"]
    multi = [q for q in (snap.get("top_queries_total") or []) + (snap.get("top_queries_mean") or [])
             if re.search(r"for update", q.get("query") or "", re.I) and re.search(r"any\s*\(", q.get("query") or "", re.I)]
    swap = [a for a in snap.get("connections_by_state") or [] if (a.get("application_name") or "").startswith("siakad-tukar-kelas")]
    if multi:
        findings.append(f"query yang mengunci beberapa baris sekaligus: {_short(multi[0]['query'], 100)}")
    if swap:
        findings.append(f"ada sesi {swap[0]['application_name']} yang aktif")
    conf = "sedang" if multi else "rendah"
    cause = ("Dua transaksi saling menunggu karena mengunci beberapa baris dengan urutan berlawanan (mis. A lalu B melawan B lalu A). "
             "PostgreSQL memutus salah satunya setelah deadlock_timeout." if multi else
             "Counter deadlock bertambah. Pihak yang bentrok tidak terlihat dari statistik; detailnya ada di log PostgreSQL.")
    return _diag(
        "deadlock", "Deadlock terdeteksi", cause, conf, findings,
        [
            "Kunci baris dengan urutan yang konsisten, mis. SELECT ... WHERE id = ANY(...) ORDER BY id FOR UPDATE.",
            "Perpendek transaksi dan hindari pekerjaan lambat di dalam transaksi.",
            "Terapkan retry otomatis pada error SQLSTATE 40P01 di sisi aplikasi.",
            "Pembacaan log deadlock oleh agen belum aktif; lihat $PGDATA/log untuk pasangan query yang bentrok.",
        ],
    )


# --------------------------------------------------------------------------- cache
def diagnose_cache(snap: dict, cfg: Settings) -> dict:
    db = (snap.get("database") or [{}])[0]
    qs = sorted((snap.get("top_queries_total") or []) + (snap.get("top_queries_mean") or []), key=lambda r: -(r.get("shared_blks_read") or 0))
    findings = [f"cache hit ratio {db.get('cache_hit_pct')}% (ambang alert 95%)"]
    if qs and (qs[0].get("shared_blks_read") or 0) > 0:
        findings.append(f"query dengan pembacaan disk terbanyak: {_num(qs[0]['shared_blks_read'])} blok: {_short(qs[0]['query'], 90)}")
    seq = [s for e in snap.get("explain") or [] for s in e.get("seq_scans", [])]
    if seq:
        findings.append(f"Seq Scan pada {seq[0]['table']} memaksa pembacaan tabel penuh")
    return _diag(
        "cache", "Cache hit ratio rendah",
        "Banyak data dibaca dari disk, bukan dari memori. Penyebab umum: Seq Scan pada tabel besar, atau working set lebih besar dari shared_buffers/RAM.",
        "sedang" if seq else "rendah", findings,
        ["Tambahkan index agar query tidak membaca tabel penuh (lihat diagnosis slow_query).", "Pertimbangkan menaikkan shared_buffers atau memori server bila working set memang besar."],
    )


# --------------------------------------------------------------------------- availability
def availability_from_error(error: str) -> dict:
    e = error.lower()
    if "too many clients" in e or "remaining connection slots" in e:
        title, cause = "Database menolak koneksi: slot koneksi habis", "PostgreSQL masih hidup tetapi semua slot koneksi terpakai; koneksi baru ditolak."
        recs = ["Lihat diagnosis kategori connection (sesi idle in transaction / bocor).", "Putus sesi yang bocor lalu pastikan aplikasi memakai pool."]
    elif "refused" in e or "could not connect" in e or "timeout" in e or "no route" in e:
        title, cause = "Database tidak dapat dijangkau", "Koneksi ke PostgreSQL gagal (container mati, jaringan, atau sedang restart)."
        recs = ["Cek status container: docker compose ps dan docker compose logs db.", "Periksa kesehatan disk/memori host."]
    else:
        title, cause = "Database tidak dapat diakses oleh agen", error
        recs = ["Periksa GET /health/db dan log PostgreSQL."]
    return _diag("availability", title, cause, "tinggi", [error], recs)


def diagnose_availability(snap: dict, cfg: Settings) -> dict:
    db = (snap.get("database") or [{}])[0]
    return _diag(
        "availability", "Database hidup dari sisi agen; masalah ada di jalur pemantauan",
        "Agen berhasil terhubung ke PostgreSQL, jadi database tersedia. Alert berasal dari exporter/pemantauan: exporter bisa gagal konek saat slot koneksi hampir penuh atau saat exporter restart.",
        "sedang", [f"koneksi klien {db.get('client_connections')}/{db.get('max_connections')}"],
        ["Periksa container postgres-exporter: docker compose ps dan docker compose logs postgres-exporter.", "Cek apakah koneksi sempat penuh (kategori connection)."],
    )


# --------------------------------------------------------------------------- pintu masuk
DIAGNOSERS = {
    "lock": diagnose_lock,
    "connection": diagnose_connection,
    "transaction": diagnose_transaction,
    "slow_query": diagnose_slow_query,
    "temp_file": diagnose_temp_file,
    "resource": diagnose_resource,
    "bloat": diagnose_bloat,
    "deadlock": diagnose_deadlock,
    "cache": diagnose_cache,
    "availability": diagnose_availability,
}


def diagnose(category: str, snap: dict, cfg: Settings) -> dict:
    if snap.get("error"):
        if category == "availability":  # untuk alert ketersediaan, snapshot yang gagal justru jawabannya
            return availability_from_error(snap["error"])
        return _diag(
            category, "Snapshot gagal, diagnosis tidak bisa dibuat", snap["error"], "rendah",
            [snap["error"]], ["Periksa ketersediaan database dan hak akses role agent (GET /health/db)."],
        )
    fn = DIAGNOSERS.get(category)
    if fn is None:
        return _diag(
            category, f"Belum ada modul diagnosis untuk kategori '{category}'",
            "Snapshot tersimpan di insiden untuk analisis manual.", "rendah",
            [f"kategori yang didukung: {', '.join(DIAGNOSERS)}"], [],
        )
    return fn(snap, cfg)


def render(diag: dict) -> list[str]:
    """Baris ringkas untuk log agen."""
    lines = [f"DIAGNOSIS [{diag['category']}] {diag['title']} (keyakinan {diag['confidence']})", f"  penyebab: {diag['cause']}"]
    lines += [f"  bukti: {f}" for f in diag["findings"]]
    lines += [f"  saran: {r}" for r in diag["recommendations"]]
    return lines
