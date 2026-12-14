"""Pemicu skenario degradasi performa (chaos) untuk SIAKAD.

Setiap skenario punya dua saklar:
  * enabled  -> memicu masalah (mengubah jalur kode / DDL / menjalankan beban latar)
  * fixed    -> menerapkan perbaikan sementara pemicu tetap berjalan,
                untuk perbandingan BEFORE (ON) vs AFTER (ON + FIX).

Status disimpan di tabel chaos_scenario (bertahan saat app restart) dan setiap
perubahan dicatat di chaos_event (bisa dipakai untuk anotasi Grafana).
"""
from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from dataclasses import dataclass, field

import psycopg
from psycopg.types.json import Jsonb

from . import metrics, services
from .config import settings
from .db import db
from .services import DomainError

log = logging.getLogger("siakad.chaos")

# Index yang di-DROP oleh skenario missing_index (dan dibuat ulang saat OFF/FIX)
INDEXES = {
    "idx_mahasiswa_nim": "CREATE UNIQUE INDEX IF NOT EXISTS idx_mahasiswa_nim ON mahasiswa (nim)",
    "idx_mahasiswa_nama_trgm": "CREATE INDEX IF NOT EXISTS idx_mahasiswa_nama_trgm ON mahasiswa USING gin (nama gin_trgm_ops)",
    "idx_krs_mahasiswa": "CREATE INDEX IF NOT EXISTS idx_krs_mahasiswa ON krs (mahasiswa_id, periode_id)",
    "idx_nilai_mahasiswa": "CREATE INDEX IF NOT EXISTS idx_nilai_mahasiswa ON nilai (mahasiswa_id)",
}


@dataclass(frozen=True)
class ScenarioInfo:
    name: str
    no: int
    title: str
    week: int
    trigger: str
    symptom: str
    alert: str
    fix: str
    endpoints: tuple[str, ...]
    defaults: dict
    param_help: dict


SCENARIOS: list[ScenarioInfo] = [
    ScenarioInfo(
        name="missing_index",
        no=1,
        title="Missing index (full table scan)",
        week=1,
        trigger="DROP index nim & nama mahasiswa, krs.mahasiswa_id, nilai.mahasiswa_id.",
        symptom="Seq Scan di tabel krs/nilai (2 juta baris), mean_exec_time naik, CPU & disk read naik.",
        alert="Rata-rata waktu query > 500 ms selama 1 menit",
        fix="CREATE INDEX ulang (index dibangun kembali walau skenario tetap ON).",
        endpoints=("GET /api/mahasiswa?q=", "GET /api/mahasiswa/{nim}/transkrip", "GET /api/transkrip"),
        defaults={"workers": 0},
        param_help={"workers": "beban latar internal: jumlah worker cari mahasiswa/transkrip (0 = pakai JMeter saja)"},
    ),
    ScenarioInfo(
        name="krs_war",
        no=2,
        title="War KRS (lock contention)",
        week=1,
        trigger="Ambil KRS memakai SELECT ... FOR UPDATE pada kuota kelas lalu validasi lambat di dalam lock.",
        symptom="Banyak sesi wait_event_type = Lock pada baris kelas yang sama, request timeout.",
        alert="Sesi menunggu lock > 5 selama 1 menit",
        fix="UPDATE atomik bersyarat (terisi < kuota) setelah validasi; lock hanya milidetik.",
        endpoints=("POST /api/krs", "kelas MKU901-A (kuota 40)"),
        defaults={"hold_ms": 300, "workers": 0},
        param_help={
            "hold_ms": "lama 'cek prasyarat' di dalam lock (ms)",
            "workers": "beban latar internal: mahasiswa acak berebut kelas MKU901-A",
        },
    ),
    ScenarioInfo(
        name="connection_exhaustion",
        no=3,
        title="Connection exhaustion",
        week=1,
        trigger="Setiap request membuka koneksi baru tanpa pool dan lupa menutupnya (idle in transaction).",
        symptom="Koneksi mendekati max_connections, error 'too many clients', idle in transaction menumpuk.",
        alert="Koneksi aktif > 80% max_connections",
        fix="Kembali memakai connection pool terbatas (POOL_MAX) + koneksi bocor ditutup.",
        endpoints=("semua endpoint /api/*",),
        defaults={"leak_seconds": 60, "workers": 0, "interval_ms": 100},
        param_help={
            "leak_seconds": "berapa lama koneksi bocor dibiarkan terbuka",
            "workers": "beban latar internal: worker yang membuka koneksi terus-menerus",
            "interval_ms": "jeda antar request per worker",
        },
    ),
    ScenarioInfo(
        name="heavy_report",
        no=4,
        title="Laporan berat",
        week=2,
        trigger="Rekap IPK seluruh angkatan dihitung langsung (join + agregasi 2 juta baris) dengan work_mem kecil.",
        symptom="Temp file ke disk, CPU tinggi, query lain ikut melambat.",
        alert="temp_bytes naik atau CPU > 85% selama 2 menit",
        fix="Laporan dibaca dari materialized view mv_rekap_ipk (di-REFRESH saat FIX ON) dengan work_mem 8MB agar sort tidak ke disk.",
        endpoints=("GET /api/laporan/rekap-ipk",),
        defaults={"work_mem": "64kB", "workers": 0},
        param_help={
            "work_mem": "work_mem untuk query laporan (mis. 64kB, 1MB)",
            "workers": "beban latar internal: worker yang membuka laporan terus-menerus",
        },
    ),
    ScenarioInfo(
        name="long_transaction",
        no=5,
        title="Transaksi lama / idle in transaction",
        week=2,
        trigger="Job 'rekonsiliasi pembayaran' membuka transaksi, mengunci tagihan BELUM, lalu diam. "
        "Endpoint bayar memanggil payment gateway di dalam transaksi.",
        symptom="Umur transaksi tinggi, lock tagihan tertahan, autovacuum terhambat (xmin horizon).",
        alert="Transaksi berjalan > 60 detik",
        fix="idle_in_transaction_session_timeout=30s untuk job; gateway dipanggil di luar transaksi.",
        endpoints=("POST /api/pembayaran/{id}/bayar",),
        defaults={"duration_s": 300, "holders": 1, "gateway_delay_s": 3.0},
        param_help={
            "duration_s": "lama transaksi job dibiarkan terbuka (detik)",
            "holders": "jumlah sesi job yang menahan transaksi",
            "gateway_delay_s": "lama panggilan payment gateway (detik)",
        },
    ),
    ScenarioInfo(
        name="deadlock",
        no=6,
        title="Deadlock",
        week=2,
        trigger="Tukar kelas meng-update 2 baris kelas dengan urutan sesuai request (A->B vs B->A).",
        symptom="Counter deadlocks naik, error 40P01 di log, request tukar kelas gagal.",
        alert="Deadlock bertambah > 0 dalam 5 menit",
        fix="Kunci kedua baris dengan urutan id yang konsisten (ORDER BY id FOR UPDATE).",
        endpoints=("POST /api/krs/tukar", "kelas MKU902-A <-> MKU902-B"),
        defaults={"workers": 4, "sleep_ms": 50},
        param_help={
            "workers": "beban latar internal: worker tukar kelas (genap A->B, ganjil B->A)",
            "sleep_ms": "jeda antara update baris pertama dan kedua",
        },
    ),
    ScenarioInfo(
        name="table_bloat",
        no=7,
        title="Table bloat",
        week=2,
        trigger="Autovacuum tabel nilai dimatikan lalu job meng-UPDATE massal per rentang id (batch_pct % baris per batch).",
        symptom="n_dead_tup tinggi, tabel membengkak, scan makin lambat.",
        alert="Rasio dead tuple > 20%",
        fix="Autovacuum agresif per tabel (scale_factor 0.02, cost_delay 0) + VACUUM (ANALYZE).",
        endpoints=("tabel nilai",),
        defaults={"batch_pct": 10, "interval_s": 5, "max_batches": 10},
        param_help={
            "batch_pct": "persentase baris nilai yang di-UPDATE per batch",
            "interval_s": "jeda antar batch (detik)",
            "max_batches": "jumlah batch sebelum beban update berhenti",
        },
    ),
]

LIMITS = {
    "workers": (0, 50),
    "hold_ms": (0, 10_000),
    "leak_seconds": (5, 3600),
    "interval_ms": (10, 10_000),
    "duration_s": (10, 3600),
    "holders": (1, 10),
    "gateway_delay_s": (0.0, 60.0),
    "sleep_ms": (0, 5000),
    "batch_pct": (1, 100),
    "interval_s": (0, 600),
    "max_batches": (1, 500),
}


@dataclass
class State:
    enabled: bool = False
    fixed: bool = False
    params: dict = field(default_factory=dict)
    changed_at: float | None = None
    note: str | None = None


class ScenarioManager:
    def __init__(self) -> None:
        self.info = {s.name: s for s in SCENARIOS}
        self.state = {s.name: State(params=dict(s.defaults)) for s in SCENARIOS}
        self.tasks: dict[str, list[asyncio.Task]] = {s.name: [] for s in SCENARIOS}
        self._bg: set[asyncio.Task] = set()
        self._lock = asyncio.Lock()
        self.ctx: dict = {}
        self._status_conn: psycopg.AsyncConnection | None = None
        self._status_lock = asyncio.Lock()

    # ------------------------------------------------------------------ query
    def _get(self, name: str) -> State:
        if name not in self.state:
            raise DomainError(404, f"Skenario '{name}' tidak dikenal. Pilihan: {', '.join(self.state)}")
        return self.state[name]

    def enabled(self, name: str) -> bool:
        return self.state[name].enabled

    def fixed(self, name: str) -> bool:
        return self.state[name].fixed

    def active(self, name: str) -> bool:
        """Masalah sedang berlaku (ON dan belum diperbaiki)."""
        st = self.state[name]
        return st.enabled and not st.fixed

    def p(self, name: str, key: str):
        return self.state[name].params.get(key, self.info[name].defaults[key])

    def describe(self) -> list[dict]:
        out = []
        for s in SCENARIOS:
            st = self.state[s.name]
            out.append({
                "name": s.name, "no": s.no, "title": s.title, "minggu": s.week,
                "enabled": st.enabled, "fixed": st.fixed,
                "mode": "OFF" if not st.enabled else ("ON+FIX" if st.fixed else "ON"),
                "params": st.params, "defaults": s.defaults, "param_help": s.param_help,
                "changed_at": st.changed_at, "note": st.note,
                "workers_running": sum(1 for t in self.tasks[s.name] if not t.done()),
                "pemicu": s.trigger, "gejala": s.symptom, "alert": s.alert, "perbaikan": s.fix,
                "endpoints": list(s.endpoints),
            })
        return out

    # -------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        db.leak_seconds = lambda: (
            float(self.p("connection_exhaustion", "leak_seconds")) if self.active("connection_exhaustion") else None
        )
        await self._load_context()
        await self._load_state()
        for name, st in self.state.items():
            try:
                await self._reconcile(name, prev=None)
            except Exception:  # noqa: BLE001
                log.exception("reconcile awal %s gagal", name)
            self._spawn_workers(name)
        self._update_metrics()
        log.info("ScenarioManager siap: %s", {n: s.enabled for n, s in self.state.items()})

    async def stop(self) -> None:
        for name in self.state:
            await self._stop_workers(name)
        for t in list(self._bg):
            t.cancel()
        if self._status_conn is not None:
            await self._status_conn.close()

    async def _load_context(self) -> None:
        async with db.pool.connection() as conn:
            rows = await services._all(
                conn,
                """
                SELECT mk.kode || '-' || k.kode_kelas AS key, k.id
                FROM kelas k
                JOIN mata_kuliah mk ON mk.id = k.mata_kuliah_id
                JOIN periode p ON p.id = k.periode_id
                WHERE p.aktif AND mk.kode IN ('MKU901', 'MKU902')
                """,
            )
            special = {r["key"]: r["id"] for r in rows}
            self.ctx["war_kelas"] = special.get("MKU901-A")
            self.ctx["swap_a"] = special.get("MKU902-A")
            self.ctx["swap_b"] = special.get("MKU902-B")
            row = await services._one(
                conn,
                "SELECT max(id) AS max_id, array_agg(id) FILTER (WHERE status = 'AKTIF') AS aktif FROM mahasiswa",
            )
            self.ctx["max_mhs_id"] = row["max_id"] or 1
            self.ctx["mhs_aktif"] = row["aktif"] or [1]
            self.ctx["periode_id"] = (await services.periode_aktif(conn))["id"]
        log.info("kelas khusus: war=%s swap=%s/%s", self.ctx["war_kelas"], self.ctx["swap_a"], self.ctx["swap_b"])

    async def _load_state(self) -> None:
        async with db.pool.connection() as conn:
            rows = await services._all(conn, "SELECT name, enabled, fixed, params, updated_at FROM chaos_scenario")
        for r in rows:
            if r["name"] in self.state:
                st = self.state[r["name"]]
                st.enabled, st.fixed = r["enabled"], r["fixed"] and r["enabled"]
                st.params = {**self.info[r["name"]].defaults, **(r["params"] or {})}
                st.changed_at = r["updated_at"].timestamp()

    # ---------------------------------------------------------------- actions
    async def turn_on(self, name: str, params: dict | None = None) -> dict:
        st = self._get(name)
        async with self._lock:
            prev = (st.enabled, st.fixed)
            if params:
                st.params = self._merge(name, params)
            st.enabled = True
            st.changed_at = time.time()
            st.note = None
            await self._apply(name, prev)
            await self._record(name, "ON", st.params)
        return self.describe()[self.info[name].no - 1]

    async def turn_off(self, name: str) -> dict:
        st = self._get(name)
        async with self._lock:
            prev = (st.enabled, st.fixed)
            st.enabled = False
            st.fixed = False
            st.changed_at = time.time()
            st.note = None
            await self._apply(name, prev)
            await self._record(name, "OFF", None)
        return self.describe()[self.info[name].no - 1]

    async def set_fix(self, name: str, fixed: bool) -> dict:
        st = self._get(name)
        if not st.enabled:
            raise DomainError(400, "Nyalakan skenario (ON) dulu sebelum mengaktifkan mode perbaikan")
        async with self._lock:
            prev = (st.enabled, st.fixed)
            st.fixed = fixed
            st.changed_at = time.time()
            await self._apply(name, prev)
            await self._record(name, "FIX_ON" if fixed else "FIX_OFF", None)
        return self.describe()[self.info[name].no - 1]

    async def reset_all(self) -> list[dict]:
        for name, st in self.state.items():
            if st.enabled:
                await self.turn_off(name)
        await self.reset_special_classes()
        return self.describe()

    async def reset_special_classes(self) -> dict:
        """Kosongkan kelas war KRS & hitung ulang kuota kelas tukar."""
        async with db.pool.connection() as conn, conn.transaction():
            cur = await conn.execute("DELETE FROM krs WHERE kelas_id = %s", (self.ctx["war_kelas"],))
            deleted = cur.rowcount
            await conn.execute(
                "UPDATE kelas k SET terisi = (SELECT count(*) FROM krs WHERE krs.kelas_id = k.id), updated_at = now() "
                "WHERE k.id = ANY(%s)",
                ([self.ctx["war_kelas"], self.ctx["swap_a"], self.ctx["swap_b"]],),
            )
        await self._event("*", "RESET_KELAS", None, f"{deleted} KRS kelas war dihapus")
        return {"krs_war_dihapus": deleted}

    # --------------------------------------------------------------- internal
    def _merge(self, name: str, params: dict) -> dict:
        defaults = self.info[name].defaults
        merged = dict(self.state[name].params)
        for key, value in params.items():
            if key not in defaults:
                raise DomainError(400, f"Parameter '{key}' tidak dikenal untuk {name}. Pilihan: {list(defaults)}")
            d = defaults[key]
            try:
                if isinstance(d, bool):
                    value = bool(value)
                elif isinstance(d, int):
                    value = int(value)
                elif isinstance(d, float):
                    value = float(value)
                else:
                    value = str(value).strip()
            except (TypeError, ValueError) as exc:
                raise DomainError(400, f"Nilai parameter '{key}' tidak valid") from exc
            if key in LIMITS:
                lo, hi = LIMITS[key]
                if not lo <= value <= hi:
                    raise DomainError(400, f"Parameter '{key}' harus di antara {lo} dan {hi}")
            if key == "work_mem" and not re.fullmatch(r"\d+(kB|MB)", value):
                raise DomainError(400, "work_mem harus berformat seperti 64kB atau 1MB")
            merged[key] = value
        return merged

    async def _apply(self, name: str, prev: tuple[bool, bool]) -> None:
        await self._stop_workers(name)
        try:
            await self._reconcile(name, prev)
        except psycopg.Error as exc:
            self.state[name].note = f"gagal menerapkan perubahan DB: {exc}"
            log.exception("reconcile %s gagal", name)
        self._spawn_workers(name)
        self._update_metrics()

    async def _reconcile(self, name: str, prev: tuple[bool, bool] | None) -> None:
        fn = getattr(self, f"_rc_{name}", None)
        if fn:
            await fn(prev)

    async def _admin_conn(self) -> psycopg.AsyncConnection:
        return await db.connect_direct("siakad-chaos-admin", statement_timeout_ms=0)

    def _background(self, coro, label: str) -> None:
        async def runner():
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("tugas latar %s gagal", label)

        task = asyncio.create_task(runner(), name=label)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    async def _vacuum(self, table: str, scenario: str) -> None:
        conn = await self._admin_conn()
        try:
            self.state[scenario].note = f"VACUUM (ANALYZE) {table} berjalan..."
            t0 = time.perf_counter()
            await conn.execute(f"VACUUM (ANALYZE) {table}")
            self.state[scenario].note = f"VACUUM (ANALYZE) {table} selesai dalam {time.perf_counter() - t0:.1f}s"
        finally:
            await conn.close()

    # --- reconcile per skenario: menyesuaikan kondisi DB dengan state --------
    async def _rc_missing_index(self, prev) -> None:
        drop = self.active("missing_index")
        conn = await self._admin_conn()
        try:
            await conn.execute("SET lock_timeout = '15s'")
            for idx, ddl in INDEXES.items():
                await conn.execute(f"DROP INDEX IF EXISTS {idx}" if drop else ddl)
        finally:
            await conn.close()
        self.state["missing_index"].note = (
            "index di-DROP: " if drop else "index tersedia: "
        ) + ", ".join(INDEXES)

    async def _rc_connection_exhaustion(self, prev) -> None:
        if not self.active("connection_exhaustion"):
            closed = await db.close_leaked()
            if closed:
                self.state["connection_exhaustion"].note = f"{closed} koneksi bocor ditutup"

    async def _rc_heavy_report(self, prev) -> None:
        st = self.state["heavy_report"]
        if st.enabled and st.fixed:
            conn = await self._admin_conn()
            try:
                t0 = time.perf_counter()
                await conn.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY mv_rekap_ipk")
                st.note = f"mv_rekap_ipk di-refresh dalam {time.perf_counter() - t0:.1f}s"
            finally:
                await conn.close()

    async def _rc_table_bloat(self, prev) -> None:
        st = self.state["table_bloat"]
        conn = await self._admin_conn()
        try:
            await conn.execute("SET lock_timeout = '15s'")
            if st.enabled and not st.fixed:
                await conn.execute("ALTER TABLE nilai SET (autovacuum_enabled = false)")
                st.note = "autovacuum nilai dimatikan"
            elif st.enabled and st.fixed:
                await conn.execute(
                    "ALTER TABLE nilai SET (autovacuum_enabled = true, autovacuum_vacuum_scale_factor = 0.02, "
                    "autovacuum_vacuum_threshold = 1000, autovacuum_vacuum_cost_delay = 0)"
                )
                self._background(self._vacuum("nilai", "table_bloat"), "vacuum-nilai")
            else:
                await conn.execute(
                    "ALTER TABLE nilai RESET (autovacuum_enabled, autovacuum_vacuum_scale_factor, "
                    "autovacuum_vacuum_threshold, autovacuum_vacuum_cost_delay)"
                )
                if prev and prev[0]:
                    self._background(self._vacuum("nilai", "table_bloat"), "vacuum-nilai")
        finally:
            await conn.close()

    # --- worker beban latar ---------------------------------------------------
    def _spawn_workers(self, name: str) -> None:
        if not self.state[name].enabled:
            return
        factory = getattr(self, f"_wk_{name}", None)
        if not factory:
            return
        self.tasks[name] = [
            asyncio.create_task(self._guard(name, coro), name=f"{name}-{i}") for i, coro in enumerate(factory())
        ]

    async def _stop_workers(self, name: str) -> None:
        tasks, self.tasks[name] = self.tasks[name], []
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _guard(self, name: str, coro) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("worker %s berhenti karena error", name)

    @staticmethod
    def _ok(name: str) -> None:
        metrics.WORKER_OPS.labels(name, "ok").inc()

    @staticmethod
    def _err(name: str, result: str = "error") -> None:
        metrics.WORKER_OPS.labels(name, result).inc()

    def _wk_missing_index(self):
        return [self._loop_missing_index() for _ in range(self.p("missing_index", "workers"))]

    async def _loop_missing_index(self) -> None:
        while True:
            try:
                async with db.connection() as conn:
                    if random.random() < 0.5:
                        await services.transkrip(conn, random.randint(1, self.ctx["max_mhs_id"]))
                    else:
                        await services.search_mahasiswa(conn, services.random_name_fragment(), 20)
                self._ok("missing_index")
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                self._err("missing_index")
                await asyncio.sleep(0.5)
            await asyncio.sleep(0.01)

    def _wk_krs_war(self):
        return [self._loop_krs_war() for _ in range(self.p("krs_war", "workers"))]

    async def _loop_krs_war(self) -> None:
        kelas = self.ctx["war_kelas"]
        while True:
            mhs = random.choice(self.ctx["mhs_aktif"])
            try:
                async with db.connection() as conn:
                    await services.ambil_krs(
                        conn, mhs, kelas, contention=self.active("krs_war"), hold_ms=self.p("krs_war", "hold_ms")
                    )
                    await asyncio.sleep(random.uniform(0.05, 0.3))
                    await services.batal_krs(conn, mhs, kelas)
                self._ok("krs_war")
            except asyncio.CancelledError:
                raise
            except DomainError:
                self._err("krs_war", "rejected")
            except Exception:  # noqa: BLE001
                self._err("krs_war")
                await asyncio.sleep(0.2)

    def _wk_connection_exhaustion(self):
        return [self._loop_connection_exhaustion() for _ in range(self.p("connection_exhaustion", "workers"))]

    async def _loop_connection_exhaustion(self) -> None:
        interval = self.p("connection_exhaustion", "interval_ms") / 1000
        while True:
            try:
                async with db.connection() as conn:
                    await conn.execute(
                        "SELECT id, terisi FROM kelas WHERE periode_id = %s LIMIT 20", (self.ctx["periode_id"],)
                    )
                self._ok("connection_exhaustion")
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                self._err("connection_exhaustion")
            await asyncio.sleep(interval)

    def _wk_heavy_report(self):
        return [self._loop_heavy_report() for _ in range(self.p("heavy_report", "workers"))]

    async def _loop_heavy_report(self) -> None:
        while True:
            try:
                async with db.connection() as conn:
                    await services.rekap_ipk(conn, None, **self.report_mode())
                self._ok("heavy_report")
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                self._err("heavy_report")
            await asyncio.sleep(0.5)

    def report_mode(self) -> dict:
        if self.enabled("heavy_report") and self.fixed("heavy_report"):
            # 8MB cukup agar ranking 50 ribu baris di-sort di memori (4,8 MB); dengan 4MB bawaan
            # sort tumpah ke disk ±2,6 MB per panggilan sehingga temp_bytes tetap naik dan alert tidak pulih.
            return {"source": "mv", "work_mem": "8MB"}
        if self.active("heavy_report"):
            return {"source": "live", "work_mem": self.p("heavy_report", "work_mem")}
        return {"source": "live", "work_mem": None}

    def _wk_long_transaction(self):
        return [self._holder(i) for i in range(self.p("long_transaction", "holders"))]

    async def _holder(self, i: int) -> None:
        """Job 'rekonsiliasi pembayaran' yang membuka transaksi lalu lupa commit."""
        st = self.state["long_transaction"]
        holders = self.p("long_transaction", "holders")
        duration = self.p("long_transaction", "duration_s")
        while True:
            timeout_ms = 30_000 if st.fixed else 0
            conn = None
            try:
                conn = await db.connect_direct(
                    f"siakad-job-rekonsiliasi-{i}",
                    autocommit=False,
                    extra_options=f"-c idle_in_transaction_session_timeout={timeout_ms}",
                )
                cur = await conn.execute(
                    "UPDATE pembayaran SET ref_gateway = ref_gateway "
                    "WHERE periode_id = %s AND status = 'BELUM' AND mahasiswa_id %% %s = %s",
                    (self.ctx["periode_id"], holders, i),
                )
                st.note = f"job {i}: transaksi terbuka, {cur.rowcount} tagihan terkunci, ditahan {duration}s"
                self._ok("long_transaction")
                # saat FIX, cek sesi tepat setelah batas 30s supaya pemutusan oleh server terlihat
                await asyncio.sleep(min(duration, 32) if st.fixed else duration)
                await conn.execute("SELECT 1")
                if st.fixed and duration > 32:
                    await asyncio.sleep(duration - 32)
                await conn.rollback()
                st.note = f"job {i}: transaksi di-rollback setelah {duration}s, mengulang"
            except asyncio.CancelledError:
                raise
            except psycopg.Error as exc:
                self._err("long_transaction", "terminated")
                st.note = f"job {i}: sesi dihentikan server ({type(exc).__name__}) — perbaikan bekerja"
            finally:
                if conn is not None:
                    await conn.close()
            await asyncio.sleep(5)

    def _wk_deadlock(self):
        return [self._loop_deadlock(i) for i in range(self.p("deadlock", "workers"))]

    async def _loop_deadlock(self, i: int) -> None:
        a, b = self.ctx["swap_a"], self.ctx["swap_b"]
        first, second = (a, b) if i % 2 == 0 else (b, a)
        sleep_ms = self.p("deadlock", "sleep_ms")
        sorted_order = not self.active("deadlock")
        conn = None
        try:
            while True:
                try:
                    if conn is None or conn.closed:
                        conn = await db.connect_direct(
                            f"siakad-tukar-kelas-{i}", statement_timeout_ms=settings.statement_timeout_ms
                        )
                    await services.touch_kelas_pair(conn, first, second, sorted_order=sorted_order, sleep_ms=sleep_ms)
                    self._ok("deadlock")
                except asyncio.CancelledError:
                    raise
                except psycopg.errors.DeadlockDetected:
                    metrics.DEADLOCKS_SEEN.inc()
                    self._err("deadlock", "deadlock")
                except psycopg.Error:
                    self._err("deadlock")
                    await asyncio.sleep(0.5)
                await asyncio.sleep(random.uniform(0.01, 0.05))
        finally:
            if conn is not None:
                await conn.close()

    def _wk_table_bloat(self):
        return [self._loop_table_bloat()]

    async def _loop_table_bloat(self) -> None:
        """Job 'rekalkulasi nilai' yang meng-UPDATE nilai per rentang id secara bergiliran.
        Tiap UPDATE meninggalkan versi baris lama (dead tuple) yang hanya dibersihkan VACUUM."""
        st = self.state["table_bloat"]
        max_batches = self.p("table_bloat", "max_batches")
        interval = self.p("table_bloat", "interval_s")
        conn = await db.connect_direct("siakad-job-update-nilai")
        try:
            cur = await conn.execute("SELECT min(id) AS lo, max(id) AS hi FROM nilai")
            bounds = await cur.fetchone()
            lo_id, hi_id = bounds["lo"] or 1, bounds["hi"] or 1
            chunk = max(1, (hi_id - lo_id + 1) * self.p("table_bloat", "batch_pct") // 100)
            n_chunks = max(1, -(-(hi_id - lo_id + 1) // chunk))
            for batch in range(max_batches):
                start = lo_id + (batch % n_chunks) * chunk
                t0 = time.perf_counter()
                cur = await conn.execute(
                    "UPDATE nilai SET updated_at = now() WHERE id >= %s AND id < %s", (start, start + chunk)
                )
                self._ok("table_bloat")
                st.note = (
                    f"batch {batch + 1}/{max_batches}: {cur.rowcount} baris di-UPDATE "
                    f"({time.perf_counter() - t0:.1f}s)"
                )
                await asyncio.sleep(interval)
            st.note = (st.note or "") + " — beban update selesai"
        finally:
            await conn.close()

    # ---------------------------------------------------------------- record
    async def _record(self, name: str, action: str, params: dict | None) -> None:
        st = self.state[name]
        try:
            async with db.pool.connection(timeout=3) as conn:
                await conn.execute(
                    """
                    INSERT INTO chaos_scenario (name, enabled, fixed, params, updated_at)
                    VALUES (%s, %s, %s, %s, now())
                    ON CONFLICT (name) DO UPDATE
                       SET enabled = EXCLUDED.enabled, fixed = EXCLUDED.fixed,
                           params = EXCLUDED.params, updated_at = now()
                    """,
                    (name, st.enabled, st.fixed, Jsonb(st.params)),
                )
        except Exception:  # noqa: BLE001
            log.warning("gagal menyimpan state %s", name, exc_info=True)
        await self._event(name, action, params, st.note)
        log.info("skenario %s -> %s %s", name, action, params or "")

    async def _event(self, name: str, action: str, params: dict | None, note: str | None) -> None:
        try:
            async with db.pool.connection(timeout=3) as conn:
                await conn.execute(
                    "INSERT INTO chaos_event (scenario, action, params, note) VALUES (%s, %s, %s, %s)",
                    (name, action, Jsonb(params) if params is not None else None, note),
                )
        except Exception:  # noqa: BLE001
            log.warning("gagal mencatat event %s %s", name, action, exc_info=True)

    def _update_metrics(self) -> None:
        for name, st in self.state.items():
            metrics.SCENARIO_ENABLED.labels(name).set(1 if st.enabled else 0)
            metrics.SCENARIO_FIXED.labels(name).set(1 if st.fixed else 0)

    # ---------------------------------------------------------------- status
    async def db_status(self) -> dict:
        """Ringkasan kondisi DB untuk panel. Memakai satu koneksi persisten
        supaya tetap bisa membaca status ketika pool/max_connections habis."""
        async with self._status_lock:
            try:
                if self._status_conn is None or self._status_conn.closed:
                    self._status_conn = await db.connect_direct("siakad-panel-status", statement_timeout_ms=5000)
                cur = await self._status_conn.execute(STATUS_SQL, {"indexes": list(INDEXES)})
                row = await cur.fetchone()
                cur = await self._status_conn.execute(TOP_QUERIES_SQL)
                row["top_queries"] = await cur.fetchall()
            except psycopg.Error as exc:
                if self._status_conn is not None:
                    await self._status_conn.close()
                self._status_conn = None
                return {"error": str(exc).strip()}
        row["app"] = {"pool": db.pool_stats(), "pool_max": settings.pool_max, "leaked_connections": len(db.leaked)}
        return row


STATUS_SQL = """
SELECT
  (SELECT setting::int FROM pg_settings WHERE name = 'max_connections') AS max_connections,
  (SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend') AS connections,
  (SELECT coalesce(jsonb_object_agg(state, c), '{}'::jsonb)
     FROM (SELECT coalesce(state, 'unknown') AS state, count(*) AS c FROM pg_stat_activity
           WHERE backend_type = 'client backend' GROUP BY 1) s) AS connections_by_state,
  (SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock') AS lock_waits,
  (SELECT coalesce(round(max(extract(epoch FROM now() - xact_start))::numeric, 1), 0)
     FROM pg_stat_activity
    WHERE backend_type = 'client backend' AND xact_start IS NOT NULL AND pid <> pg_backend_pid()) AS longest_tx_s,
  (SELECT count(*) FROM pg_stat_activity WHERE state = 'idle in transaction') AS idle_in_tx,
  d.deadlocks, d.temp_files, d.temp_bytes, d.xact_commit, d.xact_rollback,
  round(d.blks_hit * 100.0 / nullif(d.blks_hit + d.blks_read, 0), 2) AS cache_hit_pct,
  (SELECT jsonb_build_object(
            'live', n_live_tup, 'dead', n_dead_tup,
            'dead_pct', round(n_dead_tup * 100.0 / nullif(n_live_tup + n_dead_tup, 0), 2),
            'size', pg_size_pretty(pg_total_relation_size('nilai')),
            'last_autovacuum', last_autovacuum, 'last_vacuum', last_vacuum,
            'autovacuum_enabled', coalesce((SELECT NOT ('autovacuum_enabled=false' = ANY(reloptions))
                                              FROM pg_class WHERE oid = 'nilai'::regclass AND reloptions IS NOT NULL), true))
     FROM pg_stat_user_tables WHERE relname = 'nilai') AS nilai_table,
  (SELECT coalesce(jsonb_object_agg(i, EXISTS (SELECT 1 FROM pg_indexes WHERE indexname = i)), '{}'::jsonb)
     FROM unnest(%(indexes)s::text[]) AS i) AS indexes
FROM pg_stat_database d
WHERE d.datname = current_database()
"""

TOP_QUERIES_SQL = """
SELECT left(regexp_replace(query, '\\s+', ' ', 'g'), 140) AS query, calls,
       round(mean_exec_time::numeric, 1) AS mean_ms, round(total_exec_time::numeric) AS total_ms,
       temp_blks_written
FROM pg_stat_statements
WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
  AND query !~* 'pg_stat|pg_settings|chaos_'
ORDER BY mean_exec_time DESC
LIMIT 8
"""

manager = ScenarioManager()
