"""Akses database: pool koneksi normal + jalur 'bocor' untuk skenario connection_exhaustion."""
import asyncio
import logging
import time
from collections.abc import Callable
from contextlib import asynccontextmanager

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from . import metrics
from .config import settings

log = logging.getLogger("siakad.db")


def conn_kwargs(app_name: str, statement_timeout_ms: int, autocommit: bool = True, extra_options: str = "") -> dict:
    options = f"-c statement_timeout={statement_timeout_ms} {extra_options}".strip()
    return {
        "autocommit": autocommit,
        "row_factory": dict_row,
        "application_name": app_name,
        "options": options,
    }


class Database:
    def __init__(self) -> None:
        self.pool: AsyncConnectionPool | None = None
        # (waktu_tutup, koneksi) — koneksi yang "lupa ditutup" oleh endpoint
        self.leaked: list[tuple[float, psycopg.AsyncConnection]] = []
        # di-set oleh ScenarioManager: mengembalikan detik kebocoran, atau None bila normal
        self.leak_seconds: Callable[[], float | None] = lambda: None
        self._reaper: asyncio.Task | None = None

    async def open(self) -> None:
        self.pool = AsyncConnectionPool(
            settings.database_url,
            min_size=settings.pool_min,
            max_size=settings.pool_max,
            timeout=settings.pool_timeout_s,
            kwargs=conn_kwargs("siakad-api", settings.statement_timeout_ms),
            name="siakad",
            open=False,
        )
        await self.pool.open(wait=True, timeout=60)
        self._reaper = asyncio.create_task(self._reap_loop())

        metrics.POOL_MAX.set(settings.pool_max)
        metrics.LEAKED_CONNECTIONS.set_function(lambda: len(self.leaked))
        metrics.POOL_SIZE.set_function(lambda: self.pool_stats().get("pool_size", 0))
        metrics.POOL_AVAILABLE.set_function(lambda: self.pool_stats().get("pool_available", 0))
        metrics.POOL_WAITING.set_function(lambda: self.pool_stats().get("requests_waiting", 0))

    async def close(self) -> None:
        if self._reaper:
            self._reaper.cancel()
        await self.close_leaked()
        if self.pool:
            await self.pool.close()

    def pool_stats(self) -> dict:
        if not self.pool:
            return {}
        return self.pool.get_stats()

    async def connect_direct(
        self,
        app_name: str,
        *,
        autocommit: bool = True,
        statement_timeout_ms: int = 0,
        extra_options: str = "",
    ) -> psycopg.AsyncConnection:
        """Koneksi baru di luar pool (untuk DDL, worker skenario, panel)."""
        return await psycopg.AsyncConnection.connect(
            settings.database_url,
            **conn_kwargs(app_name, statement_timeout_ms, autocommit, extra_options),
        )

    @asynccontextmanager
    async def connection(self):
        """Koneksi untuk satu request.

        Normal: dipinjam dari pool (dibatasi POOL_MAX, antre bila penuh).
        Skenario connection_exhaustion ON: setiap request membuka koneksi BARU
        dan tidak menutupnya (ditinggal 'idle in transaction' selama leak_seconds)
        — meniru bug aplikasi yang lupa close/commit koneksi.
        """
        leak_s = self.leak_seconds()
        if leak_s is None:
            async with self.pool.connection() as conn:
                yield conn
            return

        conn = await self.connect_direct(
            "siakad-api-leaky", autocommit=False, statement_timeout_ms=settings.statement_timeout_ms
        )
        try:
            yield conn
        finally:
            await self._leak(conn, leak_s)

    async def _leak(self, conn: psycopg.AsyncConnection, leak_s: float) -> None:
        try:
            status = conn.info.transaction_status
            if status == TransactionStatus.INERROR:
                await conn.rollback()
                status = conn.info.transaction_status
            if status == TransactionStatus.IDLE:
                # buka transaksi lalu tinggalkan -> state 'idle in transaction'
                await conn.execute("SELECT 1")
        except psycopg.Error:
            await conn.close()
            return
        self.leaked.append((time.monotonic() + leak_s, conn))

    async def close_leaked(self) -> int:
        leaked, self.leaked = self.leaked, []
        for _, conn in leaked:
            try:
                await conn.close()
            except Exception:  # noqa: BLE001
                pass
        return len(leaked)

    async def _reap_loop(self) -> None:
        while True:
            await asyncio.sleep(1)
            now = time.monotonic()
            keep, expired = [], []
            for item in self.leaked:
                (expired if item[0] <= now else keep).append(item)
            self.leaked = keep
            for _, conn in expired:
                try:
                    await conn.close()
                except Exception:  # noqa: BLE001
                    pass


db = Database()
