"""Tahap 3: eksekusi tindakan (cancel / terminate) dengan pengaman berlapis.

Urutan untuk setiap usulan dari diagnosis:
  1. pid yang sama belum ditangani pada payload ini
  2. kebijakan (policy.py) diperiksa ulang
  3. sesi DIVERIFIKASI ULANG ke database: masih ada, client backend, application_name sama,
     backend_start sama (bukan pid yang dipakai ulang), transaksi sama (xact_start), state sama,
     dan umurnya masih di atas ambang
  4. DRY_RUN (bawaan): hanya mencatat "AKAN ..."; bila tidak, kirim sinyal lalu cek hasilnya
Setiap hasil ditulis ke <data_dir>/actions.jsonl (log audit) dan dikembalikan untuk disimpan di insiden.
"""
import json
import logging
import time
from datetime import datetime, timezone

import psycopg
from psycopg.rows import dict_row

from . import policy
from .config import Settings, settings
from .store import to_plain

log = logging.getLogger("agent.actions")

_VERIFY_SQL = """
    SELECT pid, usename, application_name, state, backend_type, backend_start, xact_start,
           extract(epoch FROM now() - state_change) AS state_age_s,
           extract(epoch FROM now() - xact_start)   AS xact_age_s
    FROM pg_stat_activity WHERE pid = %s
"""
_FUNCS = {"cancel": "pg_cancel_backend", "terminate": "pg_terminate_backend"}


def _connect(cfg: Settings, dsn: str | None = None):
    return psycopg.connect(
        dsn or cfg.db_dsn,
        connect_timeout=cfg.connect_timeout_s,
        autocommit=True,
        row_factory=dict_row,
        application_name="siakad-agent",
        client_encoding="UTF8",
        options=f"-c statement_timeout={cfg.statement_timeout_ms} -c lock_timeout=2000",
    )


def _as_dt(v):
    """Waktu bisa berupa teks ISO (insiden dimuat dari file) atau datetime (snapshot langsung dari database)."""
    return datetime.fromisoformat(v) if isinstance(v, str) else v


def _same_instant(expected, actual) -> bool:
    expected, actual = _as_dt(expected), _as_dt(actual)
    if expected is None or actual is None:
        return expected is None and actual is None
    return expected == actual


def _result(p: dict, status: str, detail: str) -> dict:
    return {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "kind": p["kind"],
        "pid": p["pid"],
        "application_name": p.get("application_name"),
        "usename": p.get("usename"),
        "expect_state": p.get("expect_state"),
        "age_s": p.get("age_s"),
        "reason": p.get("reason"),
        "status": status,  # dry_run | berhasil | terkirim | gagal | dilewati
        "detail": detail,
    }


def _audit(results: list[dict], cfg: Settings):
    if not results:
        return
    try:
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        with open(cfg.data_dir / "actions.jsonl", "a", encoding="utf-8") as f:
            for r in results:
                f.write(json.dumps(to_plain(r), ensure_ascii=False) + "\n")
    except OSError:
        log.exception("gagal menulis actions.jsonl")


def _verify(conn, p: dict, cfg: Settings) -> str | None:
    """Kembalikan alasan menolak, atau None bila sesi sah untuk ditindak."""
    row = conn.execute(_VERIFY_SQL, (p["pid"],)).fetchone()
    if row is None:
        return "sesi sudah tidak ada"
    if row["backend_type"] != "client backend":
        return f"bukan client backend ({row['backend_type']})"
    if row["application_name"] != p.get("application_name"):
        return "application_name berubah (pid dipakai sesi lain)"
    if not _same_instant(p.get("backend_start"), row["backend_start"]):
        return "backend_start berubah (pid dipakai sesi lain)"
    if not _same_instant(p.get("xact_start"), row["xact_start"]):
        return "transaksi sudah berganti sejak snapshot"
    if row["state"] != p.get("expect_state"):
        return f"state sudah berubah menjadi '{row['state']}'"
    age = row.get(p["age_field"]) if p.get("age_field") else None
    if age is not None and float(age) < float(p.get("min_age_s") or 0):
        return f"umur {float(age):.1f} dtk kini di bawah ambang {p['min_age_s']:g} dtk"
    return None


def _run_one(conn, p: dict, dry_run: bool, acted: set, cfg: Settings) -> dict:
    kind, pid = p["kind"], p["pid"]
    label = f"{kind} pid {pid} ({p.get('application_name')}, {p.get('expect_state')}, {p.get('age_s')} dtk)"
    if pid in acted:
        return _result(p, "dilewati", "pid sudah ditangani pada payload yang sama")
    ok, why = policy.check(p.get("application_name"), p.get("usename"), kind)
    if not ok:
        return _result(p, "dilewati", f"kebijakan: {why}")
    reason = _verify(conn, p, cfg)
    if reason:
        return _result(p, "dilewati", f"verifikasi ulang: {reason}")
    acted.add(pid)
    if dry_run:
        return _result(p, "dry_run", f"AKAN {label}")
    try:
        sent = conn.execute(f"SELECT {_FUNCS[kind]}(%s) AS ok", (pid,)).fetchone()["ok"]
    except psycopg.Error as e:
        return _result(p, "gagal", str(e).strip().splitlines()[0])
    if not sent:
        return _result(p, "gagal", f"{_FUNCS[kind]} mengembalikan false")
    time.sleep(0.5)
    after = conn.execute(_VERIFY_SQL, (pid,)).fetchone()
    gone = after is None or not _same_instant(p.get("backend_start"), after["backend_start"])
    if kind == "terminate":
        return _result(p, "berhasil" if gone else "terkirim", f"{label}: " + ("sesi sudah tidak ada" if gone else "sinyal terkirim, sesi belum hilang"))
    changed = gone or after["state"] != p.get("expect_state") or not _same_instant(p.get("xact_start"), after["xact_start"])
    return _result(p, "berhasil" if changed else "terkirim", f"{label}: " + ("query berhenti" if changed else "sinyal terkirim, query belum berhenti"))


def execute(proposals: list[dict], dry_run: bool | None = None, cfg: Settings = settings, acted: set | None = None, connect=None) -> list[dict]:
    """Jalankan usulan tindakan. `dry_run=None` memakai pengaturan AGENT_DRY_RUN (bawaan true)."""
    if not proposals:
        return []
    dry = cfg.dry_run if dry_run is None else dry_run
    acted = acted if acted is not None else set()
    todo = [p for p in proposals if p.get("allowed", True)]
    results: list[dict] = []
    for p in proposals:
        if not p.get("allowed", True):
            results.append(_result(p, "dilewati", f"kebijakan: {p.get('policy')}"))

    if not todo:  # semua ditolak kebijakan: tidak perlu membuka koneksi (penting saat koneksi DB sedang penuh)
        _audit(results, cfg)
        return results

    try:
        conn = (connect or _connect)(cfg)
    except psycopg.Error as e:
        results += [_result(p, "gagal", f"tidak bisa konek untuk verifikasi: {str(e).strip().splitlines()[0]}") for p in todo]
        _audit(results, cfg)
        return results

    with conn:
        for i, p in enumerate(todo):
            if i >= cfg.max_actions:
                results += [_result(q, "dilewati", f"melebihi batas {cfg.max_actions} tindakan per insiden") for q in todo[i:]]
                break
            results.append(_run_one(conn, p, dry, acted, cfg))
    _audit(results, cfg)
    return results


def render(results: list[dict], dry_run: bool) -> list[str]:
    if not results:
        return []
    mode = "DRY-RUN (tidak ada yang dihentikan)" if dry_run else "EKSEKUSI"
    lines = [f"TINDAKAN [{mode}]"]
    for r in results:
        lines.append(f"  [{r['status']}] {r['kind']} pid {r['pid']} ({r.get('application_name')}): {r['detail']}")
    return lines
