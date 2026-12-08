"""Endpoint inti SIAKAD (dipakai pengguna & JMeter)."""
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from .. import services
from ..db import db
from ..deps import User, current_user, require_role
from ..scenarios import manager
from ..security import create_token, verify_password
from ..services import DomainError

router = APIRouter(prefix="/api")
mahasiswa_only = require_role("mahasiswa")
dosen_only = require_role("dosen")


class LoginIn(BaseModel):
    username: str = Field(..., description="NIM (mahasiswa) atau NIDN (dosen)", examples=["2023010001"])
    password: str = Field(..., examples=["password123"])


class KrsIn(BaseModel):
    kelas_id: int


class TukarIn(BaseModel):
    dari_kelas_id: int
    ke_kelas_id: int


class NilaiIn(BaseModel):
    krs_id: int
    nilai_angka: float = Field(..., ge=0, le=100)


# ------------------------------------------------------------------- auth
@router.post("/auth/login", tags=["auth"], summary="Login mahasiswa/dosen, mengembalikan bearer token")
async def login(body: LoginIn):
    async with db.connection() as conn:
        user = await services.find_user(conn, body.username)
    if not user or not verify_password(body.username, body.password, user["password_hash"]):
        raise DomainError(401, "Username atau password salah")
    return {
        "access_token": create_token(user["id"], user["role"], body.username),
        "token_type": "bearer",
        "role": user["role"],
        "nama": user["nama"],
    }


@router.get("/me", tags=["auth"], summary="Profil pengguna yang login")
async def me(user: User = Depends(current_user)):
    async with db.connection() as conn:
        if user.role == "mahasiswa":
            return await services.profil_mahasiswa(conn, user.id)
        return await services.profil_dosen(conn, user.id)


# ------------------------------------------------------------- akademik
@router.get("/jadwal", tags=["akademik"], summary="Jadwal kuliah periode aktif")
async def jadwal(user: User = Depends(current_user)):
    async with db.connection() as conn:
        if user.role == "mahasiswa":
            return await services.jadwal_mahasiswa(conn, user.id)
        return await services.jadwal_dosen(conn, user.id)


@router.get("/kelas", tags=["akademik"], summary="Daftar kelas yang dibuka di periode aktif")
async def kelas(
    q: str | None = Query(None, description="filter kode/nama MK, mis. MKU901"),
    limit: int = Query(50, ge=1, le=500),
    user: User = Depends(current_user),
):
    async with db.connection() as conn:
        return await services.list_kelas(conn, q, limit)


@router.get("/mahasiswa", tags=["akademik"], summary="Cari mahasiswa (nama/NIM) beserta IPK")
async def cari_mahasiswa(
    q: str = Query(..., min_length=2), limit: int = Query(20, ge=1, le=100), user: User = Depends(current_user)
):
    async with db.connection() as conn:
        return await services.search_mahasiswa(conn, q, limit)


@router.get("/mahasiswa/{nim}/transkrip", tags=["akademik"], summary="Transkrip mahasiswa berdasarkan NIM")
async def transkrip_by_nim(nim: str, user: User = Depends(current_user)):
    async with db.connection() as conn:
        mhs_id = await services.mahasiswa_id_by_nim(conn, nim)
        return await services.transkrip(conn, mhs_id)


@router.get("/transkrip", tags=["akademik"], summary="Transkrip mahasiswa yang login")
async def transkrip(user: User = Depends(mahasiswa_only)):
    async with db.connection() as conn:
        return await services.transkrip(conn, user.id)


# ------------------------------------------------------------------ KRS
@router.get("/krs", tags=["krs"], summary="KRS periode aktif")
async def krs_saya(user: User = Depends(mahasiswa_only)):
    async with db.connection() as conn:
        return await services.krs_saya(conn, user.id)


@router.post("/krs", tags=["krs"], status_code=201, summary="Ambil kelas (transaksi KRS)")
async def ambil_krs(body: KrsIn, user: User = Depends(mahasiswa_only)):
    async with db.connection() as conn:
        return await services.ambil_krs(
            conn,
            user.id,
            body.kelas_id,
            contention=manager.active("krs_war"),
            hold_ms=manager.p("krs_war", "hold_ms") if manager.active("krs_war") else 0,
        )


@router.delete("/krs/{kelas_id}", tags=["krs"], summary="Batalkan kelas dari KRS")
async def batal_krs(kelas_id: int, user: User = Depends(mahasiswa_only)):
    async with db.connection() as conn:
        return await services.batal_krs(conn, user.id, kelas_id)


@router.post("/krs/tukar", tags=["krs"], summary="Pindah ke kelas paralel (rawan deadlock saat skenario ON)")
async def tukar_kelas(body: TukarIn, user: User = Depends(mahasiswa_only)):
    on = manager.enabled("deadlock")
    async with db.connection() as conn:
        return await services.tukar_kelas(
            conn,
            user.id,
            body.dari_kelas_id,
            body.ke_kelas_id,
            lock_order="request" if manager.active("deadlock") else "sorted",
            sleep_ms=manager.p("deadlock", "sleep_ms") if on else 0,
        )


# ---------------------------------------------------------------- nilai
@router.get("/dosen/kelas", tags=["nilai"], summary="Kelas yang diampu dosen di periode aktif")
async def kelas_dosen(user: User = Depends(dosen_only)):
    async with db.connection() as conn:
        return await services.jadwal_dosen(conn, user.id)


@router.get("/dosen/kelas/{kelas_id}/peserta", tags=["nilai"], summary="Peserta kelas + nilai")
async def peserta(kelas_id: int, user: User = Depends(dosen_only)):
    async with db.connection() as conn:
        return await services.peserta_kelas(conn, user.id, kelas_id)


@router.post("/nilai", tags=["nilai"], summary="Input/ubah nilai mahasiswa")
async def input_nilai(body: NilaiIn, user: User = Depends(dosen_only)):
    async with db.connection() as conn:
        return await services.input_nilai(conn, user.id, body.krs_id, body.nilai_angka)


# -------------------------------------------------------------- laporan
@router.get("/laporan/rekap-ipk", tags=["laporan"], summary="Rekap IPK per prodi & angkatan (query berat)")
async def rekap_ipk(angkatan: int | None = Query(None, ge=2019, le=2026), user: User = Depends(current_user)):
    async with db.connection() as conn:
        return await services.rekap_ipk(conn, angkatan, **manager.report_mode())


# ----------------------------------------------------------- pembayaran
@router.get("/pembayaran", tags=["pembayaran"], summary="Daftar tagihan UKT")
async def tagihan(user: User = Depends(mahasiswa_only)):
    async with db.connection() as conn:
        return await services.tagihan_saya(conn, user.id)


@router.post("/pembayaran/{tagihan_id}/bayar", tags=["pembayaran"], summary="Bayar tagihan via payment gateway")
async def bayar(tagihan_id: int, user: User = Depends(mahasiswa_only)):
    on = manager.enabled("long_transaction")
    async with db.connection() as conn:
        return await services.bayar(
            conn,
            user.id,
            tagihan_id,
            gateway_in_tx=manager.active("long_transaction"),
            gateway_delay_s=manager.p("long_transaction", "gateway_delay_s") if on else 0.05,
        )
