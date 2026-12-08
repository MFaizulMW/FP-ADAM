"""Logika bisnis SIAKAD.

Fungsi di sini dipakai oleh endpoint API dan oleh worker beban latar skenario.
Parameter seperti `contention`, `lock_order`, `gateway_in_tx` memilih jalur kode
"bermasalah" (saat skenario ON) atau jalur normal/perbaikan.
"""
import asyncio
import random
import time
import uuid
from decimal import Decimal

import psycopg

GRADES = [(85, "A", 4.0), (80, "AB", 3.5), (70, "B", 3.0), (65, "BC", 2.5), (55, "C", 2.0), (40, "D", 1.0), (0, "E", 0.0)]
MAX_SKS = 24
HARI = {1: "Senin", 2: "Selasa", 3: "Rabu", 4: "Kamis", 5: "Jumat", 6: "Sabtu", 7: "Minggu"}

NAME_FRAGMENTS = [
    "Adi", "Agus", "Ahmad", "Andi", "Ayu", "Budi", "Citra", "Dewi", "Dimas", "Fajar", "Fitri", "Hendra",
    "Indah", "Joko", "Maya", "Nadia", "Putri", "Rizky", "Sari", "Siti", "Wahyu", "Yusuf", "Pratama",
    "Saputra", "Wijaya", "Santoso", "Hidayat", "Nugroho", "Kusuma", "Siregar", "Lubis", "Rahman",
    "Gunawan", "Wibowo", "Sinaga", "Ginting", "Tarigan", "Lestari", "Rahayu", "Putra",
]


class DomainError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def nilai_huruf(v: float) -> tuple[str, float]:
    for batas, huruf, bobot in GRADES:
        if v >= batas:
            return huruf, bobot
    return "E", 0.0


async def _one(conn, sql, params=None):
    cur = await conn.execute(sql, params)
    return await cur.fetchone()


async def _all(conn, sql, params=None):
    cur = await conn.execute(sql, params)
    return await cur.fetchall()


# ---------------------------------------------------------------------------
# Referensi
# ---------------------------------------------------------------------------
_periode_cache: tuple[float, dict] | None = None


async def periode_aktif(conn) -> dict:
    global _periode_cache
    if _periode_cache and _periode_cache[0] > time.monotonic():
        return _periode_cache[1]
    row = await _one(conn, "SELECT id, kode, tahun, semester FROM periode WHERE aktif")
    if not row:
        raise DomainError(500, "Tidak ada periode aktif")
    _periode_cache = (time.monotonic() + 60, row)
    return row


# ---------------------------------------------------------------------------
# Auth & profil
# ---------------------------------------------------------------------------
async def find_user(conn, username: str) -> dict | None:
    return await _one(
        conn,
        """
        SELECT id, nama, password_hash, 'mahasiswa' AS role, status FROM mahasiswa WHERE nim = %(u)s
        UNION ALL
        SELECT id, nama, password_hash, 'dosen' AS role, 'AKTIF' AS status FROM dosen WHERE nidn = %(u)s
        LIMIT 1
        """,
        {"u": username},
    )


async def profil_mahasiswa(conn, mhs_id: int) -> dict:
    row = await _one(
        conn,
        """
        SELECT m.id, m.nim, m.nama, m.email, m.angkatan, m.status,
               ps.kode AS prodi_kode, ps.nama AS prodi, d.nama AS dosen_wali
        FROM mahasiswa m
        JOIN program_studi ps ON ps.id = m.prodi_id
        LEFT JOIN dosen d ON d.id = m.dosen_wali_id
        WHERE m.id = %s
        """,
        (mhs_id,),
    )
    if not row:
        raise DomainError(404, "Mahasiswa tidak ditemukan")
    return row


async def profil_dosen(conn, dosen_id: int) -> dict:
    row = await _one(
        conn,
        """
        SELECT d.id, d.nidn, d.nama, d.email, ps.kode AS prodi_kode, ps.nama AS prodi
        FROM dosen d JOIN program_studi ps ON ps.id = d.prodi_id WHERE d.id = %s
        """,
        (dosen_id,),
    )
    if not row:
        raise DomainError(404, "Dosen tidak ditemukan")
    return row


# ---------------------------------------------------------------------------
# Pencarian & transkrip  (sensitif terhadap skenario missing_index)
# ---------------------------------------------------------------------------
async def search_mahasiswa(conn, q: str, limit: int = 20) -> list[dict]:
    pattern = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    return await _all(
        conn,
        """
        SELECT m.id, m.nim, m.nama, m.angkatan, m.status, ps.kode AS prodi,
               (SELECT round(sum(n.bobot * mk.sks) / nullif(sum(mk.sks), 0), 2)
                  FROM nilai n
                  JOIN kelas k ON k.id = n.kelas_id
                  JOIN mata_kuliah mk ON mk.id = k.mata_kuliah_id
                 WHERE n.mahasiswa_id = m.id) AS ipk
        FROM mahasiswa m
        JOIN program_studi ps ON ps.id = m.prodi_id
        WHERE m.nim = %(q)s OR m.nama ILIKE %(p)s
        ORDER BY m.nama
        LIMIT %(lim)s
        """,
        {"q": q, "p": pattern, "lim": limit},
    )


async def mahasiswa_id_by_nim(conn, nim: str) -> int:
    row = await _one(conn, "SELECT id FROM mahasiswa WHERE nim = %s", (nim,))
    if not row:
        raise DomainError(404, f"NIM {nim} tidak ditemukan")
    return row["id"]


async def transkrip(conn, mhs_id: int) -> dict:
    rows = await _all(
        conn,
        """
        SELECT p.kode AS periode, mk.kode, mk.nama, mk.sks, n.nilai_angka, n.nilai_huruf, n.bobot
        FROM nilai n
        JOIN kelas k        ON k.id  = n.kelas_id
        JOIN mata_kuliah mk ON mk.id = k.mata_kuliah_id
        JOIN periode p      ON p.id  = k.periode_id
        WHERE n.mahasiswa_id = %s
        ORDER BY p.urutan, mk.kode
        """,
        (mhs_id,),
    )
    ambil = await _one(
        conn,
        """
        SELECT count(*) AS jumlah_krs, coalesce(sum(mk.sks), 0) AS sks_diambil
        FROM krs
        JOIN kelas k        ON k.id  = krs.kelas_id
        JOIN mata_kuliah mk ON mk.id = k.mata_kuliah_id
        WHERE krs.mahasiswa_id = %s
        """,
        (mhs_id,),
    )
    total_sks = sum(r["sks"] for r in rows)
    total_mutu = sum(Decimal(r["bobot"]) * r["sks"] for r in rows)
    ipk = round(total_mutu / total_sks, 2) if total_sks else None
    return {
        "mahasiswa_id": mhs_id,
        "ipk": ipk,
        "sks_lulus": total_sks,
        "sks_diambil": ambil["sks_diambil"],
        "jumlah_krs": ambil["jumlah_krs"],
        "matakuliah": rows,
    }


# ---------------------------------------------------------------------------
# Jadwal & kelas
# ---------------------------------------------------------------------------
def _fmt_jadwal(rows: list[dict]) -> list[dict]:
    for r in rows:
        r["hari_nama"] = HARI.get(r["hari"], str(r["hari"]))
    return rows


async def jadwal_mahasiswa(conn, mhs_id: int) -> list[dict]:
    periode = await periode_aktif(conn)
    rows = await _all(
        conn,
        """
        SELECT k.id AS kelas_id, mk.kode, mk.nama, mk.sks, k.kode_kelas, k.hari, k.jam_mulai, k.jam_selesai,
               k.ruang, d.nama AS dosen
        FROM krs
        JOIN kelas k        ON k.id  = krs.kelas_id
        JOIN mata_kuliah mk ON mk.id = k.mata_kuliah_id
        LEFT JOIN dosen d   ON d.id  = k.dosen_id
        WHERE krs.mahasiswa_id = %s AND krs.periode_id = %s
        ORDER BY k.hari, k.jam_mulai
        """,
        (mhs_id, periode["id"]),
    )
    return _fmt_jadwal(rows)


async def jadwal_dosen(conn, dosen_id: int) -> list[dict]:
    periode = await periode_aktif(conn)
    rows = await _all(
        conn,
        """
        SELECT k.id AS kelas_id, mk.kode, mk.nama, mk.sks, k.kode_kelas, k.hari, k.jam_mulai, k.jam_selesai,
               k.ruang, k.kuota, k.terisi
        FROM kelas k
        JOIN mata_kuliah mk ON mk.id = k.mata_kuliah_id
        WHERE k.dosen_id = %s AND k.periode_id = %s
        ORDER BY k.hari, k.jam_mulai
        """,
        (dosen_id, periode["id"]),
    )
    return _fmt_jadwal(rows)


async def list_kelas(conn, q: str | None, limit: int) -> list[dict]:
    periode = await periode_aktif(conn)
    pattern = f"%{q}%" if q else None
    rows = await _all(
        conn,
        """
        SELECT k.id, mk.kode, mk.nama, mk.sks, mk.jenis, k.kode_kelas, k.hari, k.jam_mulai, k.jam_selesai,
               k.ruang, k.kuota, k.terisi, (k.kuota - k.terisi) AS sisa, d.nama AS dosen
        FROM kelas k
        JOIN mata_kuliah mk ON mk.id = k.mata_kuliah_id
        LEFT JOIN dosen d   ON d.id  = k.dosen_id
        WHERE k.periode_id = %(p)s
          AND (%(pat)s::text IS NULL OR mk.kode ILIKE %(pat)s OR mk.nama ILIKE %(pat)s)
        ORDER BY mk.kode, k.kode_kelas
        LIMIT %(lim)s
        """,
        {"p": periode["id"], "pat": pattern, "lim": limit},
    )
    return _fmt_jadwal(rows)


async def peserta_kelas(conn, dosen_id: int, kelas_id: int) -> list[dict]:
    owner = await _one(conn, "SELECT dosen_id FROM kelas WHERE id = %s", (kelas_id,))
    if not owner:
        raise DomainError(404, "Kelas tidak ditemukan")
    if owner["dosen_id"] != dosen_id:
        raise DomainError(403, "Anda bukan pengampu kelas ini")
    return await _all(
        conn,
        """
        SELECT krs.id AS krs_id, m.nim, m.nama, n.nilai_angka, n.nilai_huruf
        FROM krs
        JOIN mahasiswa m  ON m.id = krs.mahasiswa_id
        LEFT JOIN nilai n ON n.krs_id = krs.id
        WHERE krs.kelas_id = %s
        ORDER BY m.nim
        """,
        (kelas_id,),
    )


# ---------------------------------------------------------------------------
# KRS  (skenario krs_war & deadlock)
# ---------------------------------------------------------------------------
async def krs_saya(conn, mhs_id: int) -> list[dict]:
    return await jadwal_mahasiswa(conn, mhs_id)


async def _validasi_krs(conn, mhs_id: int, kelas_id: int) -> dict:
    """Validasi bisnis: periode aktif, status mahasiswa, MK ganda, batas SKS, jadwal bentrok."""
    kelas = await _one(
        conn,
        """
        SELECT k.id, k.periode_id, k.mata_kuliah_id, k.hari, k.jam_mulai, k.jam_selesai,
               mk.sks, mk.kode, p.aktif
        FROM kelas k
        JOIN mata_kuliah mk ON mk.id = k.mata_kuliah_id
        JOIN periode p      ON p.id  = k.periode_id
        WHERE k.id = %s
        """,
        (kelas_id,),
    )
    if not kelas:
        raise DomainError(404, "Kelas tidak ditemukan")
    if not kelas["aktif"]:
        raise DomainError(400, "Kelas bukan pada periode aktif")
    mhs = await _one(conn, "SELECT status FROM mahasiswa WHERE id = %s", (mhs_id,))
    if not mhs or mhs["status"] != "AKTIF":
        raise DomainError(403, "Hanya mahasiswa berstatus AKTIF yang dapat mengisi KRS")
    existing = await _all(
        conn,
        """
        SELECT k.id AS kelas_id, k.mata_kuliah_id, k.hari, k.jam_mulai, k.jam_selesai, mk.sks
        FROM krs
        JOIN kelas k        ON k.id  = krs.kelas_id
        JOIN mata_kuliah mk ON mk.id = k.mata_kuliah_id
        WHERE krs.mahasiswa_id = %s AND krs.periode_id = %s
        """,
        (mhs_id, kelas["periode_id"]),
    )
    total = kelas["sks"]
    for e in existing:
        if e["kelas_id"] == kelas_id or e["mata_kuliah_id"] == kelas["mata_kuliah_id"]:
            raise DomainError(409, f"Mata kuliah {kelas['kode']} sudah diambil")
        if e["hari"] == kelas["hari"] and e["jam_mulai"] < kelas["jam_selesai"] and kelas["jam_mulai"] < e["jam_selesai"]:
            raise DomainError(409, "Jadwal bentrok dengan kelas lain di KRS")
        total += e["sks"]
    if total > MAX_SKS:
        raise DomainError(400, f"Total SKS {total} melebihi batas {MAX_SKS}")
    return kelas


async def ambil_krs(conn, mhs_id: int, kelas_id: int, *, contention: bool = False, hold_ms: int = 0) -> dict:
    if contention:
        # JALUR BERMASALAH (skenario krs_war ON):
        # kunci baris kuota kelas DULU, lalu validasi + "cek prasyarat ke layanan lain"
        # di dalam transaksi. Semua peminat kelas yang sama antre di row lock ini.
        async with conn.transaction():
            await conn.execute("SELECT id FROM kelas WHERE id = %s FOR UPDATE", (kelas_id,))
            await _validasi_krs(conn, mhs_id, kelas_id)
            if hold_ms:
                await conn.execute("SELECT pg_sleep(%s)", (hold_ms / 1000,))
            k = await _one(conn, "SELECT kuota, terisi FROM kelas WHERE id = %s", (kelas_id,))
            if k["terisi"] >= k["kuota"]:
                raise DomainError(409, "Kelas penuh")
            row = await _one(
                conn,
                "INSERT INTO krs (mahasiswa_id, kelas_id, periode_id) "
                "SELECT %s, id, periode_id FROM kelas WHERE id = %s RETURNING id",
                (mhs_id, kelas_id),
            )
            await conn.execute("UPDATE kelas SET terisi = terisi + 1, updated_at = now() WHERE id = %s", (kelas_id,))
        return {"krs_id": row["id"], "kelas_id": kelas_id, "status": "DISETUJUI"}

    # JALUR NORMAL / PERBAIKAN: validasi di luar lock, lalu satu UPDATE atomik
    # bersyarat (lock baris hanya beberapa milidetik).
    await _validasi_krs(conn, mhs_id, kelas_id)
    async with conn.transaction():
        k = await _one(
            conn,
            "UPDATE kelas SET terisi = terisi + 1, updated_at = now() "
            "WHERE id = %s AND terisi < kuota RETURNING periode_id",
            (kelas_id,),
        )
        if not k:
            raise DomainError(409, "Kelas penuh")
        row = await _one(
            conn,
            "INSERT INTO krs (mahasiswa_id, kelas_id, periode_id) VALUES (%s, %s, %s) "
            "ON CONFLICT (kelas_id, mahasiswa_id) DO NOTHING RETURNING id",
            (mhs_id, kelas_id, k["periode_id"]),
        )
        if not row:
            raise DomainError(409, "Kelas sudah ada di KRS")
    return {"krs_id": row["id"], "kelas_id": kelas_id, "status": "DISETUJUI"}


async def batal_krs(conn, mhs_id: int, kelas_id: int) -> dict:
    async with conn.transaction():
        row = await _one(
            conn,
            """
            DELETE FROM krs USING periode p
            WHERE krs.mahasiswa_id = %s AND krs.kelas_id = %s AND p.id = krs.periode_id AND p.aktif
            RETURNING krs.id
            """,
            (mhs_id, kelas_id),
        )
        if not row:
            raise DomainError(404, "Kelas tidak ada di KRS periode aktif")
        await conn.execute(
            "UPDATE kelas SET terisi = greatest(terisi - 1, 0), updated_at = now() WHERE id = %s", (kelas_id,)
        )
    return {"krs_id": row["id"], "kelas_id": kelas_id, "status": "DIBATALKAN"}


async def tukar_kelas(
    conn, mhs_id: int, dari: int, ke: int, *, lock_order: str = "sorted", sleep_ms: int = 0
) -> dict:
    """Pindah ke kelas paralel (MK sama).

    lock_order="request": kunci kelas asal lalu kelas tujuan (urutan tergantung request)
      -> dua mahasiswa yang bertukar arah berlawanan bisa DEADLOCK.
    lock_order="sorted": kunci kedua kelas berurutan id (perbaikan).
    """
    if dari == ke:
        raise DomainError(400, "Kelas asal dan tujuan sama")
    rows = await _all(
        conn,
        "SELECT k.id, k.mata_kuliah_id, p.aktif FROM kelas k JOIN periode p ON p.id = k.periode_id "
        "WHERE k.id = ANY(%s)",
        ([dari, ke],),
    )
    if len(rows) != 2:
        raise DomainError(404, "Kelas tidak ditemukan")
    if rows[0]["mata_kuliah_id"] != rows[1]["mata_kuliah_id"] or not all(r["aktif"] for r in rows):
        raise DomainError(400, "Hanya bisa pindah ke kelas paralel mata kuliah yang sama di periode aktif")
    if not await _one(conn, "SELECT 1 FROM krs WHERE mahasiswa_id = %s AND kelas_id = %s", (mhs_id, dari)):
        raise DomainError(404, "Anda tidak terdaftar di kelas asal")

    async with conn.transaction():
        if lock_order == "sorted":
            await conn.execute("SELECT id FROM kelas WHERE id = ANY(%s) ORDER BY id FOR UPDATE", ([dari, ke],))
        await conn.execute("UPDATE kelas SET terisi = terisi - 1, updated_at = now() WHERE id = %s", (dari,))
        if sleep_ms:
            await conn.execute("SELECT pg_sleep(%s)", (sleep_ms / 1000,))
        if not await _one(
            conn,
            "UPDATE kelas SET terisi = terisi + 1, updated_at = now() WHERE id = %s AND terisi < kuota RETURNING id",
            (ke,),
        ):
            raise DomainError(409, "Kelas tujuan penuh")
        if not await _one(
            conn,
            "UPDATE krs SET kelas_id = %s WHERE mahasiswa_id = %s AND kelas_id = %s RETURNING id",
            (ke, mhs_id, dari),
        ):
            raise DomainError(404, "Anda tidak terdaftar di kelas asal")
    return {"mahasiswa_id": mhs_id, "dari_kelas_id": dari, "ke_kelas_id": ke, "status": "PINDAH"}


async def touch_kelas_pair(conn, first: int, second: int, *, sorted_order: bool, sleep_ms: int) -> None:
    """Beban latar skenario deadlock: update 2 baris kelas dalam 1 transaksi (tanpa mengubah data)."""
    async with conn.transaction():
        if sorted_order:
            await conn.execute("SELECT id FROM kelas WHERE id = ANY(%s) ORDER BY id FOR UPDATE", ([first, second],))
        await conn.execute("UPDATE kelas SET updated_at = now() WHERE id = %s", (first,))
        if sleep_ms:
            await conn.execute("SELECT pg_sleep(%s)", (sleep_ms / 1000,))
        await conn.execute("UPDATE kelas SET updated_at = now() WHERE id = %s", (second,))


# ---------------------------------------------------------------------------
# Nilai
# ---------------------------------------------------------------------------
async def input_nilai(conn, dosen_id: int, krs_id: int, nilai_angka: float) -> dict:
    huruf, bobot = nilai_huruf(nilai_angka)
    row = await _one(
        conn,
        """
        INSERT INTO nilai (krs_id, mahasiswa_id, kelas_id, nilai_angka, nilai_huruf, bobot, dinilai_oleh)
        SELECT krs.id, krs.mahasiswa_id, krs.kelas_id, %(v)s, %(h)s, %(b)s, %(d)s
        FROM krs JOIN kelas k ON k.id = krs.kelas_id
        WHERE krs.id = %(krs)s AND k.dosen_id = %(d)s
        ON CONFLICT (krs_id) DO UPDATE
           SET nilai_angka = EXCLUDED.nilai_angka, nilai_huruf = EXCLUDED.nilai_huruf,
               bobot = EXCLUDED.bobot, dinilai_oleh = EXCLUDED.dinilai_oleh, updated_at = now()
        RETURNING id, krs_id, mahasiswa_id, kelas_id, nilai_angka, nilai_huruf, bobot
        """,
        {"v": nilai_angka, "h": huruf, "b": bobot, "d": dosen_id, "krs": krs_id},
    )
    if not row:
        raise DomainError(404, "KRS tidak ditemukan atau Anda bukan pengampu kelas tersebut")
    return row


# ---------------------------------------------------------------------------
# Laporan (skenario heavy_report)
# ---------------------------------------------------------------------------
IPK_LIVE_SQL = """
    SELECT m.id AS mahasiswa_id, m.nim, m.nama, m.angkatan, ps.kode AS prodi,
           sum(n.bobot * mk.sks) / nullif(sum(mk.sks), 0) AS ipk, sum(mk.sks)::int AS total_sks
    FROM nilai n
    JOIN kelas k          ON k.id  = n.kelas_id
    JOIN mata_kuliah mk   ON mk.id = k.mata_kuliah_id
    JOIN mahasiswa m      ON m.id  = n.mahasiswa_id
    JOIN program_studi ps ON ps.id = m.prodi_id
    GROUP BY m.id, m.nim, m.nama, m.angkatan, ps.kode
"""
IPK_MV_SQL = "SELECT mahasiswa_id, nim, nama, angkatan, prodi, ipk, total_sks FROM mv_rekap_ipk"

REKAP_SQL = """
WITH ipk AS ({source}),
f AS (SELECT * FROM ipk WHERE %(angkatan)s::int IS NULL OR angkatan = %(angkatan)s),
ranked AS (
    SELECT f.*, rank() OVER (PARTITION BY prodi, angkatan ORDER BY ipk DESC NULLS LAST, nim) AS rnk
    FROM f
)
SELECT prodi, angkatan,
       count(*)                                                        AS jumlah_mahasiswa,
       round(avg(ipk), 2)                                              AS rata_ipk,
       round((percentile_cont(0.5) WITHIN GROUP (ORDER BY ipk))::numeric, 2) AS median_ipk,
       count(*) FILTER (WHERE ipk >= 3.5)                              AS cumlaude,
       count(*) FILTER (WHERE ipk < 2.0)                               AS ipk_dibawah_2,
       round(avg(total_sks), 1)                                        AS rata_sks,
       jsonb_agg(jsonb_build_object('nim', nim, 'nama', nama, 'ipk', round(ipk, 2)) ORDER BY rnk)
           FILTER (WHERE rnk <= 3)                                     AS top3
FROM ranked
GROUP BY prodi, angkatan
ORDER BY prodi, angkatan
"""


async def rekap_ipk(conn, angkatan: int | None, *, source: str = "live", work_mem: str | None = None) -> dict:
    sql = REKAP_SQL.format(source=IPK_MV_SQL if source == "mv" else IPK_LIVE_SQL)
    t0 = time.perf_counter()
    async with conn.transaction():
        if work_mem:
            await conn.execute("SELECT set_config('work_mem', %s, true)", (work_mem,))
        rows = await _all(conn, sql, {"angkatan": angkatan})
    return {
        "sumber": "materialized_view" if source == "mv" else "query_langsung",
        "angkatan": angkatan,
        "durasi_ms": round((time.perf_counter() - t0) * 1000, 1),
        "baris": rows,
    }


# ---------------------------------------------------------------------------
# Pembayaran (skenario long_transaction)
# ---------------------------------------------------------------------------
async def tagihan_saya(conn, mhs_id: int) -> list[dict]:
    return await _all(
        conn,
        """
        SELECT b.id, p.kode AS periode, b.jenis, b.jumlah, b.status, b.jatuh_tempo, b.dibayar_at, b.ref_gateway
        FROM pembayaran b JOIN periode p ON p.id = b.periode_id
        WHERE b.mahasiswa_id = %s
        ORDER BY p.urutan DESC
        """,
        (mhs_id,),
    )


async def _payment_gateway(delay_s: float) -> str:
    """Simulasi panggilan HTTP ke payment gateway eksternal."""
    await asyncio.sleep(delay_s)
    return "PG-" + uuid.uuid4().hex[:12].upper()


async def bayar(conn, mhs_id: int, tagihan_id: int, *, gateway_in_tx: bool, gateway_delay_s: float) -> dict:
    t = await _one(conn, "SELECT id, status FROM pembayaran WHERE id = %s AND mahasiswa_id = %s", (tagihan_id, mhs_id))
    if not t:
        raise DomainError(404, "Tagihan tidak ditemukan")
    if t["status"] == "LUNAS":
        raise DomainError(409, "Tagihan sudah lunas")

    if gateway_in_tx:
        # JALUR BERMASALAH: lock tagihan, lalu menunggu gateway DI DALAM transaksi
        # -> sesi 'idle in transaction', lock & snapshot tertahan selama panggilan eksternal.
        async with conn.transaction():
            await conn.execute("SELECT id FROM pembayaran WHERE id = %s FOR UPDATE", (tagihan_id,))
            ref = await _payment_gateway(gateway_delay_s)
            row = await _one(
                conn,
                "UPDATE pembayaran SET status = 'LUNAS', dibayar_at = now(), ref_gateway = %s "
                "WHERE id = %s AND status = 'BELUM' RETURNING id, status, ref_gateway",
                (ref, tagihan_id),
            )
    else:
        # JALUR NORMAL / PERBAIKAN: panggil gateway dulu, transaksi DB singkat.
        ref = await _payment_gateway(gateway_delay_s)
        async with conn.transaction():
            row = await _one(
                conn,
                "UPDATE pembayaran SET status = 'LUNAS', dibayar_at = now(), ref_gateway = %s "
                "WHERE id = %s AND status = 'BELUM' RETURNING id, status, ref_gateway",
                (ref, tagihan_id),
            )
    if not row:
        raise DomainError(409, "Tagihan sudah lunas")
    return row


def random_name_fragment() -> str:
    return random.choice(NAME_FRAGMENTS)


__all__ = ["DomainError", "psycopg"]
