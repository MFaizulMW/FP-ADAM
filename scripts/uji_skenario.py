#!/usr/bin/env python3
"""Uji skenario SIAKAD satu per satu sampai selesai (hanya library standar Python 3.9+).

Untuk tiap skenario:
  1. tunggu semua alert Grafana normal
  2. ON  -> tunggu alert utama FIRING -> tunggu agen mengirim resume (🔴) ke Telegram
  3. FIX -> tunggu alert kembali normal -> tunggu agen mengirim resume PULIH (✅)
  4. OFF
Di akhir dicetak tabel ringkas dan disimpan ke loadtest/results/uji-skenario-<waktu>.csv.

    python scripts/uji_skenario.py                     # semua skenario (±40-50 menit)
    python scripts/uji_skenario.py --skenario 1,3,6    # sebagian (nomor atau nama)
    python scripts/uji_skenario.py --cek               # hanya cek koneksi & status alert

Ctrl+C kapan saja: semua skenario dimatikan (POST /admin/reset) dan ringkasan sementara dicetak.
Stack harus sudah berjalan (docker compose up -d --wait). Nilai token & password dibaca dari .env.
"""
from __future__ import annotations

import argparse
import base64
import csv
import datetime as dt
import json
import pathlib
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

ROOT = pathlib.Path(__file__).resolve().parent.parent
APP, GRAFANA, AGENT = "http://localhost:8000", "http://localhost:3000", "http://localhost:8080"
NORMAL_STATES = ("inactive", "normal")


def load_env() -> dict:
    env = {}
    p = ROOT / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


ENV = load_env()
ADMIN_TOKEN = ENV.get("ADMIN_TOKEN", "siakad-admin")
GF_AUTH = base64.b64encode(
    f"{ENV.get('GRAFANA_ADMIN_USER', 'admin')}:{ENV.get('GRAFANA_ADMIN_PASSWORD', 'admin')}".encode()).decode()


@dataclass
class Skenario:
    no: int
    name: str
    rule: str                       # alert Grafana utama skenario ini
    params: dict = field(default_factory=dict)
    fire_timeout: int = 240         # detik sejak ON sampai alert FIRING
    resolve_timeout: int = 300      # detik sejak FIX sampai alert normal
    note: str = ""


SKENARIO = [
    Skenario(1, "missing_index", "QueryLatencyHigh", {"workers": 8},
             note="FIX membangun ulang index (puluhan detik)"),
    Skenario(2, "krs_war", "LockWaitsHigh", {"workers": 30, "hold_ms": 300}),
    Skenario(3, "connection_exhaustion", "ConnectionsHigh", {"workers": 10}),
    Skenario(4, "heavy_report", "TempFilesHigh", {"workers": 4}, resolve_timeout=360,
             note="CpuHigh bisa ikut menyala, tergantung CPU laptop"),
    Skenario(5, "long_transaction", "LongTransaction"),
    Skenario(6, "deadlock", "DeadlockDetected", resolve_timeout=540,
             note="alert baru normal ±5 menit setelah FIX (jendela increase[5m])"),
    Skenario(7, "table_bloat", "DeadTupleRatioHigh", fire_timeout=300, resolve_timeout=360),
]


# --------------------------------------------------------------------------- HTTP
def call(method, url, body=None, headers=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw) if raw else None


def admin(path, body=None, timeout=60):
    return call("POST", f"{APP}/admin/{path}", body, {"X-Admin-Token": ADMIN_TOKEN}, timeout)


def rule_states() -> dict:
    d = call("GET", f"{GRAFANA}/api/prometheus/grafana/api/v1/rules",
             headers={"Authorization": f"Basic {GF_AUTH}"})
    out = {}
    for g in d["data"]["groups"]:
        for r in g["rules"]:
            out[r["name"]] = (str(r.get("state", "?")).lower(), r.get("alerts") or [])
    return out


def incidents() -> list:
    d = call("GET", f"{AGENT}/incidents")
    return d if isinstance(d, list) else d.get("incidents", [])


# --------------------------------------------------------------------------- tampilan
def log(msg=""):
    print(f"{dt.datetime.now():%H:%M:%S} {msg}" if msg else "", flush=True)


def fmt(s) -> str:
    if s is None:
        return "-"
    s = int(round(s))
    return f"{s // 60}:{s % 60:02d}"


def alert_value(alerts) -> str:
    """Ringkasan alert dari Grafana (berisi nilai metrik sebenarnya, mis. 'Rata-rata waktu query 1135 ms')."""
    texts = [(a.get("annotations") or {}).get("summary") for a in alerts if a.get("state", "").lower() != "normal"]
    texts = [t for t in texts if t]
    return f"  [{'; '.join(texts[:2])}]" if texts else ""


def wait_for(desc, check, timeout, every=5):
    """Ulangi check() -> (selesai?, status) sampai selesai atau timeout. Kembalikan lama tunggu (dtk) atau None."""
    t0, last, last_print = time.time(), None, 0.0
    while True:
        el = time.time() - t0
        try:
            ok, status = check()
        except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
            ok, status = False, f"gagal membaca status: {e}"
        if ok:
            log(f"   ✓ {desc} ({fmt(el)})")
            return el
        if status != last or time.time() - last_print >= 30:
            log(f"   … {fmt(el)}  {status}")
            last, last_print = status, time.time()
        if el > timeout:
            log(f"   ✗ {desc}: batas {fmt(timeout)} terlewati")
            return None
        time.sleep(every)


# --------------------------------------------------------------------------- satu skenario
def run_one(sk: Skenario, args, seen_other: set) -> dict:
    res = {"no": sk.no, "skenario": sk.name, "alert": sk.rule, "menyala": None, "pulih": None,
           "insiden": "", "telegram_firing": "-", "telegram_pulih": "-", "alert_lain": "", "catatan": ""}
    log("=" * 78)
    log(f"SKENARIO {sk.no}: {sk.name}  (alert utama: {sk.rule})")
    if sk.note:
        log(f"   catatan: {sk.note}")

    def all_normal():
        st = rule_states()
        bad = [f"{n}={s}" for n, (s, _) in st.items() if s not in NORMAL_STATES]
        return not bad, "menunggu alert lain normal: " + ", ".join(bad)

    log("1) memastikan semua alert normal")
    if wait_for("semua alert normal", all_normal, args.timeout_normal) is None:
        log("   ! lanjut walau masih ada alert aktif")

    known = {i["id"] for i in incidents()}
    if sk.name == "krs_war":
        admin("krs-war/reset")
    log(f"2) ON {sk.params or ''}")
    st = admin(f"scenario/{sk.name}/on", sk.params or None)
    if st.get("note"):
        log(f"   app: {st['note']}")

    def rule_is(target):
        def check():
            st = rule_states()
            for n, (s, _) in st.items():
                if n != sk.rule and s == "firing":
                    seen_other.add(n)
            s, alerts = st.get(sk.rule, ("tidak ada", []))
            return (s == "firing") if target == "firing" else (s in NORMAL_STATES), f"{sk.rule}={s}{alert_value(alerts)}"
        return check

    def my_incident():
        for i in incidents():
            if i["id"] not in known and i.get("alertname") == sk.rule:
                return i
        return None

    def agent_reported(phase):
        def check():
            i = my_incident()
            if not i:
                return False, "agen belum membuka insiden"
            rep = (i.get("reports") or {})
            if phase == "resolved" and i.get("status") != "resolved":
                return False, f"insiden {i['id']} masih {i.get('status')}"
            return phase in rep, f"insiden {i['id']}: menunggu resume {phase}"
        return check

    res["menyala"] = wait_for(f"{sk.rule} FIRING", rule_is("firing"), sk.fire_timeout)
    if res["menyala"] is not None:
        wait_for("agen mengirim resume insiden (🔴)", agent_reported("firing"), 240)  # analisis LLM bisa butuh puluhan detik
    else:
        res["catatan"] = "alert tidak menyala"

    log("3) FIX")
    t_fix = time.time()
    st = admin(f"scenario/{sk.name}/fix/on", timeout=300)
    log(f"   perintah FIX selesai dalam {fmt(time.time() - t_fix)}" + (f"; app: {st['note']}" if st.get("note") else ""))
    if res["menyala"] is not None:
        el = wait_for(f"{sk.rule} kembali normal", rule_is("normal"), sk.resolve_timeout)
        res["pulih"] = None if el is None else time.time() - t_fix
        if el is not None:
            wait_for("agen mengirim resume PULIH (✅)", agent_reported("resolved"), 240)
        else:
            res["catatan"] = "alert belum pulih saat batas waktu"

    log("4) OFF")
    admin(f"scenario/{sk.name}/off")

    i = my_incident()
    if i:
        rep = i.get("reports") or {}
        label = {True: "terkirim", False: "GAGAL"}
        res["insiden"] = i["id"]
        res["telegram_firing"] = label.get(rep.get("firing"), "-")
        res["telegram_pulih"] = label.get(rep.get("resolved"), "-")
    res["alert_lain"] = ", ".join(sorted(seen_other))
    log(f"   selesai: alert menyala {fmt(res['menyala'])} setelah ON, pulih {fmt(res['pulih'])} setelah FIX")
    return res


# --------------------------------------------------------------------------- ringkasan
def summary(rows, started):
    log("=" * 78)
    log(f"RINGKASAN (total {fmt(time.time() - started)})")
    head = f"{'No':<3}{'Skenario':<23}{'Alert':<20}{'Menyala':>8}{'Pulih':>8}  {'Telegram 🔴/✅':<20}Alert lain / catatan"
    print(head)
    print("-" * len(head))
    for r in rows:
        tg = f"{r['telegram_firing']}/{r['telegram_pulih']}"
        extra = "; ".join(x for x in (r["alert_lain"], r["catatan"]) if x)
        print(f"{r['no']:<3}{r['skenario']:<23}{r['alert']:<20}{fmt(r['menyala']):>8}{fmt(r['pulih']):>8}  {tg:<20}{extra}")
    print("Menyala = lama sejak ON sampai alert FIRING; Pulih = lama sejak FIX sampai alert normal (mnt:dtk).")
    if rows:
        out = ROOT / "loadtest" / "results"
        out.mkdir(parents=True, exist_ok=True)
        path = out / f"uji-skenario-{dt.datetime.now():%Y%m%d-%H%M%S}.csv"
        with path.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            for r in rows:
                w.writerow({**r, "menyala": fmt(r["menyala"]), "pulih": fmt(r["pulih"])})
        print(f"Disimpan ke {path}")
        print(f"Laporan lengkap tiap insiden: {AGENT}/incidents/<insiden>/report")


def refresh_stats() -> None:
    """ANALYZE seluruh database.

    Statistik PostgreSQL (n_live_tup) hilang bila container mati tidak bersih (Docker Desktop ditutup, laptop sleep).
    Tabel lalu tercatat 0 baris hidup sehingga DeadTupleRatioHigh bisa menyala palsu. ANALYZE memulihkannya.
    """
    try:
        r = subprocess.run(["docker", "compose", "exec", "-T", "db", "psql", "-U", "postgres", "-d", "siakad", "-qc", "ANALYZE"],
                           cwd=ROOT, capture_output=True, text=True, timeout=300)
        log("   statistik tabel disegarkan (ANALYZE)" if r.returncode == 0 else f"   ANALYZE gagal: {r.stderr.strip()[:200]}")
    except (OSError, subprocess.TimeoutExpired) as e:
        log(f"   ANALYZE dilewati: {e}")


def preflight() -> bool:
    ok = True
    for name, fn in (("aplikasi", lambda: call("GET", f"{APP}/admin/status", headers={"X-Admin-Token": ADMIN_TOKEN})),
                     ("agen", lambda: call("GET", f"{AGENT}/health")),
                     ("grafana", rule_states)):
        try:
            r = fn()
            if name == "agen":
                log(f"   agen      OK  dry_run={r.get('dry_run')} telegram={r.get('telegram_detail')}")
            elif name == "grafana":
                bad = {n: s for n, (s, _) in r.items() if s not in NORMAL_STATES}
                log(f"   grafana   OK  {len(r)} alert rule" + (f", aktif: {bad}" if bad else ", semua normal"))
            else:
                log("   aplikasi  OK")
        except urllib.error.HTTPError as e:
            ok = False
            hint = " (cek GRAFANA_ADMIN_PASSWORD di .env)" if name == "grafana" and e.code == 401 else ""
            log(f"   {name:<9} GAGAL: HTTP {e.code}{hint}")
        except (urllib.error.URLError, OSError) as e:
            ok = False
            log(f"   {name:<9} GAGAL: {e} (jalankan: docker compose up -d --wait)")
    return ok


def pick(spec: str | None) -> list:
    if not spec:
        return SKENARIO
    chosen = []
    for part in spec.split(","):
        part = part.strip()
        m = [s for s in SKENARIO if part in (str(s.no), s.name)]
        if not m:
            sys.exit(f"skenario tidak dikenal: {part} (pilihan: 1-7 atau {', '.join(s.name for s in SKENARIO)})")
        chosen += m
    return chosen


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass
    ap = argparse.ArgumentParser(description="Uji skenario SIAKAD satu per satu sampai selesai")
    ap.add_argument("--skenario", help="nomor/nama dipisah koma, mis. 1,3,deadlock (default: semua)")
    ap.add_argument("--timeout-normal", type=int, default=480, help="maks. detik menunggu semua alert normal sebelum ON")
    ap.add_argument("--cek", action="store_true", help="hanya cek koneksi dan status alert")
    args = ap.parse_args()

    log("Cek layanan")
    if not preflight():
        sys.exit(1)
    refresh_stats()
    if args.cek:
        return
    todo = pick(args.skenario)
    log(f"Akan dijalankan: {', '.join(f'{s.no}.{s.name}' for s in todo)}")
    log("Pantau Grafana (dashboard siakad-scenarios & Alert rules) dan grup Telegram. Ctrl+C untuk berhenti.")

    rows, started = [], time.time()
    try:
        for sk in todo:
            try:
                rows.append(run_one(sk, args, set()))
            except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
                log(f"   ✗ skenario {sk.no} gagal: {e}. Mematikan skenario lalu lanjut.")
                try:
                    admin(f"scenario/{sk.name}/off")
                except (urllib.error.URLError, OSError):
                    pass
                rows.append({"no": sk.no, "skenario": sk.name, "alert": sk.rule, "menyala": None, "pulih": None,
                             "insiden": "", "telegram_firing": "-", "telegram_pulih": "-", "alert_lain": "",
                             "catatan": f"error: {e}"})
    except KeyboardInterrupt:
        log("Dihentikan. Mematikan semua skenario …")
        try:
            admin("reset")
        except (urllib.error.URLError, OSError) as e:
            log(f"   reset gagal: {e}; jalankan manual POST /admin/reset")
    summary(rows, started)


if __name__ == "__main__":
    main()
