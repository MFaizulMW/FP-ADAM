#!/usr/bin/env python3
"""Pembantu JMeter SIAKAD (tim C) — hanya library standar Python 3.9+.

    python run.py fetch-data                         # unduh CSV data uji ke data/
    python run.py run baseline                       # kondisi normal
    python run.py run s1 --mode before               # skenario 1 ON
    python run.py run s1 --mode after                # skenario 1 ON + FIX
    python run.py run s2 --mode before -D USERS=300 -D HOLD_MS=500
    python run.py summary results/<folder>           # ringkas ulang hasil yang sudah ada

Plan: baseline, s1 (missing_index), s2 (krs_war), s3 (connection_exhaustion).
Hasil: results/<plan>-<mode>-<waktu>/{results.jtl, report/index.html, jmeter.log}
plus satu baris tambahan di results/summary.csv (bahan tabel before/after laporan).
"""
import argparse
import csv
import datetime as dt
import json
import os
import pathlib
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE = pathlib.Path(__file__).resolve().parent
DATA_DIR = BASE / "data"
RESULTS_DIR = BASE / "results"

PLANS = {
    "baseline": "01_baseline.jmx",
    "s1": "02_s1_missing_index.jmx",
    "s2": "03_s2_krs_war.jmx",
    "s3": "04_s3_connection_exhaustion.jmx",
}
# CSV yang dibutuhkan tiap plan
PLAN_DATA = {"baseline": ["war"], "s1": ["mahasiswa", "search"], "s2": ["war"], "s3": ["mahasiswa"]}
# jenis CSV -> jumlah baris yang diminta (endpoint /admin/loadtest-data/{jenis}.csv?limit=N)
DATA_KINDS = {
    "mahasiswa": 2000,
    "war": 1000,
    "search": 2000,
    "dosen": 500,
    "swap_a": 100,
    "swap_b": 100,
    "pembayaran": 500,
}
MODES = ("off", "before", "after")


def _req(url, token=None, timeout=60):
    r = urllib.request.Request(url)
    if token:
        r.add_header("X-Admin-Token", token)
    return urllib.request.urlopen(r, timeout=timeout)


def fetch_data(args):
    DATA_DIR.mkdir(exist_ok=True)
    kinds = args.kind or list(DATA_KINDS)
    ok = True
    for kind in kinds:
        limit = args.limit or DATA_KINDS[kind]
        url = f"{args.url}/admin/loadtest-data/{kind}.csv?limit={limit}"
        try:
            with _req(url, args.token) as resp:
                body = resp.read()
        except urllib.error.HTTPError as e:
            print(f"[GAGAL] {kind}: HTTP {e.code} {e.reason} (token admin salah?)")
            ok = False
            continue
        except OSError as e:
            print(f"[GAGAL] {kind}: {e} — aplikasi di {args.url} sudah jalan?")
            return 1
        (DATA_DIR / f"{kind}.csv").write_bytes(body)
        rows = max(body.count(b"\n") - 1, 0)
        print(f"[OK] data/{kind}.csv  {rows} baris")
    return 0 if ok else 1


def _csv_rows(path):
    with open(path, newline="", encoding="utf-8") as f:
        return max(sum(1 for _ in f) - 1, 0)


def find_jmeter(explicit):
    if explicit:
        return explicit
    home = os.environ.get("JMETER_HOME")
    if home:
        for name in (("jmeter.bat",) if os.name == "nt" else ("jmeter",)):
            p = pathlib.Path(home) / "bin" / name
            if p.exists():
                return str(p)
    return shutil.which("jmeter")


def parse_defines(items):
    out = {}
    for it in items or []:
        if "=" not in it:
            raise SystemExit(f"-D harus berbentuk NAMA=nilai, bukan '{it}'")
        k, v = it.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def run_plan(args):
    plan_file = BASE / "jmeter" / PLANS[args.plan]
    if not plan_file.exists():
        print(f"File {plan_file} tidak ada. Jalankan: python tools/gen_jmx.py")
        return 1
    if args.plan == "baseline" and args.mode != "off":
        print("Plan baseline selalu kondisi normal; --mode diabaikan (off).")
        args.mode = "off"

    defines = parse_defines(args.define)
    parsed = urllib.parse.urlparse(args.url)
    props = {
        "HOST": parsed.hostname or "localhost",
        "PORT": str(parsed.port or 80),
        "ADMIN_TOKEN": args.token,
        "MODE": args.mode,
        "DATA_DIR": str(DATA_DIR),
        **defines,
    }

    # prasyarat data
    for kind in PLAN_DATA[args.plan]:
        f = DATA_DIR / f"{kind}.csv"
        if not f.exists():
            print(f"data/{kind}.csv belum ada. Jalankan dulu: python run.py fetch-data")
            return 1
    if args.plan == "s2":
        need = int(props.get("USERS", 300))
        have = _csv_rows(DATA_DIR / "war.csv")
        if have < need:
            print(f"war.csv hanya {have} baris < USERS={need}. Unduh ulang: python run.py fetch-data --kind war --limit {need}")
            return 1

    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out = RESULTS_DIR / f"{args.plan}-{args.mode}-{stamp}"
    cmd = [
        find_jmeter(args.jmeter) or "jmeter",
        "-n",
        "-t", str(plan_file),
        "-l", str(out / "results.jtl"),
        "-j", str(out / "jmeter.log"),
        "-e", "-o", str(out / "report"),
    ] + [f"-J{k}={v}" for k, v in props.items()]

    print("Perintah:", " ".join(cmd))
    if args.dry_run:
        return 0
    if not find_jmeter(args.jmeter):
        print("JMeter tidak ditemukan. Pasang JMeter 5.6.x, lalu set JMETER_HOME atau berikan --jmeter <path>.")
        return 1
    try:
        with _req(f"{args.url}/health", timeout=5):
            pass
    except OSError as e:
        print(f"Aplikasi tidak bisa dijangkau di {args.url}: {e}")
        return 1

    out.mkdir(parents=True, exist_ok=True)  # folder report dibuat JMeter sendiri (-o harus belum ada)
    rc = subprocess.call(cmd)
    if rc != 0:
        print(f"JMeter selesai dengan kode {rc}; lihat {out / 'jmeter.log'}")
    summarize(out, args.plan, args.mode, props.get("USERS", "default"))
    print(f"\nLaporan HTML: {out / 'report' / 'index.html'}")
    return rc


def summarize(out, plan=None, mode=None, users="?"):
    out = pathlib.Path(out)
    stats_file = out / "report" / "statistics.json"
    if not stats_file.exists():
        print(f"{stats_file} tidak ada (run gagal / belum membuat laporan).")
        return 1
    stats = json.loads(stats_file.read_text(encoding="utf-8"))
    if plan is None:  # dari nama folder: <plan>-<mode>-<tanggal>-<jam>
        parts = out.name.split("-")
        plan, mode = parts[0], parts[1] if len(parts) > 1 else "?"

    hdr = f"{'Label':45} {'n':>7} {'err%':>6} {'avg':>8} {'p95':>8} {'p99':>8} {'rps':>7}"
    print("\n" + hdr + "\n" + "-" * len(hdr))
    for label, s in sorted(stats.items(), key=lambda kv: (kv[0] != "Total", kv[0])):
        print(
            f"{label[:45]:45} {s['sampleCount']:>7} {s['errorPct']:>6.1f} "
            f"{s['meanResTime']:>8.0f} {s['pct2ResTime']:>8.0f} {s['pct3ResTime']:>8.0f} {s['throughput']:>7.1f}"
        )
    print("(waktu dalam ms; err% = 5xx/timeout/koneksi gagal + assertion tidak lolos)")

    t = stats["Total"]
    RESULTS_DIR.mkdir(exist_ok=True)
    summary = RESULTS_DIR / "summary.csv"
    new = not summary.exists()
    with open(summary, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["waktu", "plan", "mode", "users", "samples", "error_pct", "avg_ms", "median_ms", "p90_ms", "p95_ms", "p99_ms", "rps", "folder"])
        w.writerow([
            dt.datetime.now().isoformat(timespec="seconds"), plan, mode, users, t["sampleCount"],
            round(t["errorPct"], 2), round(t["meanResTime"]), round(t["medianResTime"]),
            round(t["pct1ResTime"]), round(t["pct2ResTime"]), round(t["pct3ResTime"]),
            round(t["throughput"], 2), out.name,
        ])
    print(f"Ringkasan ditambahkan ke {summary}")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default=os.environ.get("SIAKAD_URL", "http://localhost:8000"), help="alamat aplikasi SIAKAD")
    ap.add_argument("--token", default=os.environ.get("ADMIN_TOKEN", "siakad-admin"), help="X-Admin-Token")
    sub = ap.add_subparsers(dest="cmd", required=True)

    f = sub.add_parser("fetch-data", help="unduh CSV data uji dari /admin/loadtest-data")
    f.add_argument("--kind", action="append", choices=list(DATA_KINDS), help="jenis tertentu (boleh berulang); default semua")
    f.add_argument("--limit", type=int, help="jumlah baris (default sesuai jenis)")
    f.set_defaults(fn=fetch_data)

    r = sub.add_parser("run", help="jalankan test plan (non-GUI) + ringkas hasil")
    r.add_argument("plan", choices=list(PLANS))
    r.add_argument("--mode", choices=MODES, default="off", help="off=normal, before=skenario ON, after=ON+FIX")
    r.add_argument("-D", "--define", action="append", metavar="NAMA=nilai", help="properti JMeter tambahan, mis. -D USERS=200")
    r.add_argument("--jmeter", help="path eksekusi jmeter (default: JMETER_HOME atau PATH)")
    r.add_argument("--dry-run", action="store_true", help="hanya cetak perintah")
    r.set_defaults(fn=run_plan)

    s = sub.add_parser("summary", help="ringkas hasil run yang sudah ada")
    s.add_argument("folder")
    s.set_defaults(fn=lambda a: summarize(a.folder))

    args = ap.parse_args()
    sys.exit(args.fn(args))


if __name__ == "__main__":
    main()
