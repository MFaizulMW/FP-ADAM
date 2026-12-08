"""Endpoint kontrol skenario (chaos) — butuh header X-Admin-Token."""
import csv
import io
import random
from typing import Any

from fastapi import APIRouter, Body, Depends, Query
from fastapi.responses import PlainTextResponse

from .. import services
from ..config import settings
from ..db import db
from ..deps import require_admin
from ..scenarios import manager
from ..services import DomainError

router = APIRouter(prefix="/admin", tags=["admin / chaos"], dependencies=[Depends(require_admin)])


def _params(body: dict[str, Any] | None) -> dict | None:
    if not body:
        return None
    return body.get("params", body)


@router.get("/scenarios", summary="Daftar skenario beserta status, parameter & penjelasan")
async def scenarios():
    return manager.describe()


@router.post("/scenario/{name}/on", summary="Nyalakan skenario (body opsional: parameter)")
async def scenario_on(
    name: str,
    body: dict[str, Any] | None = Body(default=None, examples=[{"workers": 10}]),
):
    return await manager.turn_on(name, _params(body))


@router.post("/scenario/{name}/off", summary="Matikan skenario & pulihkan kondisi normal")
async def scenario_off(name: str):
    return await manager.turn_off(name)


@router.post("/scenario/{name}/fix/on", summary="Aktifkan mode perbaikan (AFTER) saat skenario ON")
async def fix_on(name: str):
    return await manager.set_fix(name, True)


@router.post("/scenario/{name}/fix/off", summary="Matikan mode perbaikan (kembali ke BEFORE)")
async def fix_off(name: str):
    return await manager.set_fix(name, False)


@router.post("/reset", summary="Matikan semua skenario & kosongkan kelas war KRS")
async def reset_all():
    return await manager.reset_all()


@router.post("/krs-war/reset", summary="Kosongkan kelas MKU901-A & hitung ulang kuota kelas khusus")
async def reset_war():
    return await manager.reset_special_classes()


@router.get("/status", summary="Kondisi DB & aplikasi saat ini (dipakai panel)")
async def status():
    return await manager.db_status()


@router.get("/events", summary="Riwayat ON/OFF/FIX skenario")
async def events(limit: int = Query(50, ge=1, le=500)):
    async with db.pool.connection() as conn:
        return await services._all(
            conn,
            "SELECT id, ts, scenario, action, params, note FROM chaos_event ORDER BY id DESC LIMIT %s",
            (limit,),
        )


@router.post("/stats/reset", summary="Reset pg_stat_statements (sebelum uji before/after)")
async def reset_stats():
    # pg_stat_reset() sengaja tidak dipakai: ikut mengosongkan n_live_tup/n_dead_tup tabel
    async with db.pool.connection() as conn:
        await conn.execute("SELECT pg_stat_statements_reset()")
    await manager._event("*", "STATS_RESET", None, None)
    return {"ok": True}


# ------------------------------------------------------------------ data JMeter
LOADTEST_KINDS = {
    "mahasiswa": "nim,password — mahasiswa AKTIF untuk alur login/jadwal/KRS/transkrip",
    "dosen": "nidn,password,kelas_id — dosen + salah satu kelas yang diampu (input nilai)",
    "war": "nim,password,kelas_id — mahasiswa AKTIF yang belum mengambil MKU901-A (war KRS)",
    "swap_a": "nim,password,dari_kelas_id,ke_kelas_id — peserta MKU902-A (tukar A->B)",
    "swap_b": "nim,password,dari_kelas_id,ke_kelas_id — peserta MKU902-B (tukar B->A)",
    "pembayaran": "nim,password,tagihan_id — tagihan UKT periode aktif berstatus BELUM",
    "search": "q — kata kunci pencarian mahasiswa (nama/NIM)",
}


@router.get("/loadtest-data", summary="Jenis CSV data uji JMeter yang tersedia")
async def loadtest_kinds():
    return LOADTEST_KINDS


@router.get("/loadtest-data/{kind}.csv", response_class=PlainTextResponse, summary="Unduh CSV data uji JMeter")
async def loadtest_data(kind: str, limit: int = Query(500, ge=1, le=20000)):
    pw = settings.seed_password
    ctx = manager.ctx
    queries = {
        "mahasiswa": (
            "SELECT nim, %(pw)s AS password FROM mahasiswa WHERE status = 'AKTIF' ORDER BY md5(nim) LIMIT %(n)s",
            {},
        ),
        "dosen": (
            "SELECT DISTINCT ON (d.id) d.nidn, %(pw)s AS password, k.id AS kelas_id "
            "FROM kelas k JOIN dosen d ON d.id = k.dosen_id "
            "WHERE k.periode_id = %(periode)s AND k.terisi > 0 ORDER BY d.id, k.id LIMIT %(n)s",
            {"periode": ctx["periode_id"]},
        ),
        "war": (
            "SELECT m.nim, %(pw)s AS password, %(war)s AS kelas_id FROM mahasiswa m "
            "WHERE m.status = 'AKTIF' AND NOT EXISTS (SELECT 1 FROM krs WHERE krs.mahasiswa_id = m.id "
            "AND krs.kelas_id = ANY(%(special)s)) ORDER BY md5(m.nim) LIMIT %(n)s",
            {"war": ctx["war_kelas"], "special": [ctx["war_kelas"], ctx["swap_a"], ctx["swap_b"]]},
        ),
        "swap_a": (
            "SELECT m.nim, %(pw)s AS password, %(a)s AS dari_kelas_id, %(b)s AS ke_kelas_id "
            "FROM krs JOIN mahasiswa m ON m.id = krs.mahasiswa_id WHERE krs.kelas_id = %(a)s ORDER BY m.nim LIMIT %(n)s",
            {"a": ctx["swap_a"], "b": ctx["swap_b"]},
        ),
        "swap_b": (
            "SELECT m.nim, %(pw)s AS password, %(a)s AS dari_kelas_id, %(b)s AS ke_kelas_id "
            "FROM krs JOIN mahasiswa m ON m.id = krs.mahasiswa_id WHERE krs.kelas_id = %(a)s ORDER BY m.nim LIMIT %(n)s",
            {"a": ctx["swap_b"], "b": ctx["swap_a"]},
        ),
        "pembayaran": (
            "SELECT m.nim, %(pw)s AS password, b.id AS tagihan_id FROM pembayaran b "
            "JOIN mahasiswa m ON m.id = b.mahasiswa_id "
            "WHERE b.periode_id = %(periode)s AND b.status = 'BELUM' ORDER BY md5(m.nim) LIMIT %(n)s",
            {"periode": ctx["periode_id"]},
        ),
        "search": (
            "SELECT nim AS q FROM mahasiswa ORDER BY md5(nim) LIMIT %(n)s",
            {},
        ),
    }
    if kind not in queries:
        raise DomainError(404, f"Jenis data tidak dikenal. Pilihan: {', '.join(queries)}")
    sql, extra = queries[kind]
    async with db.pool.connection() as conn:
        cur = await conn.execute(sql, {"pw": pw, "n": limit, **extra})
        rows = await cur.fetchall()
    if kind == "search":
        # campur NIM dengan potongan nama supaya pencarian ILIKE ikut teruji
        rows = [{"q": r["q"] if i % 2 else random.choice(services.NAME_FRAGMENTS)} for i, r in enumerate(rows)]

    buf = io.StringIO()
    if rows:
        writer = csv.DictWriter(buf, fieldnames=list(rows[0].keys()), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    return PlainTextResponse(
        buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{kind}.csv"'},
    )
