import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from psycopg_pool import PoolTimeout

from . import metrics
from .db import db
from .routers import admin, api, monitor
from .scenarios import manager
from .services import DomainError

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("psycopg.pool").setLevel(logging.WARNING)
log = logging.getLogger("siakad")

STATIC = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.open()
    await manager.start()
    yield
    await manager.stop()
    await db.close()


app = FastAPI(
    title="SIAKAD Simulator — Database Performance Degradation",
    version="1.0.0",
    description=(
        "Aplikasi Sistem Informasi Akademik untuk mensimulasikan degradasi performa PostgreSQL.\n\n"
        "* Login: `POST /api/auth/login` (semua akun hasil seed berpassword `password123`), "
        "lalu klik **Authorize** dan tempel `access_token`.\n"
        "* Kontrol skenario: `/admin/*` dengan header `X-Admin-Token`, atau buka **/panel**."
    ),
    lifespan=lifespan,
)
app.include_router(api.router)
app.include_router(admin.router)
app.include_router(monitor.router)


@app.middleware("http")
async def observe(request: Request, call_next):
    start = time.perf_counter()
    metrics.IN_FLIGHT.inc()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        metrics.IN_FLIGHT.dec()
        route = request.scope.get("route")
        path = getattr(route, "path", "unmatched")
        if path != "/metrics":
            metrics.REQ_LATENCY.labels(request.method, path, str(status)).observe(time.perf_counter() - start)


# ------------------------------------------------------------- error mapping
def _err(status: int, code: str, detail: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": code, "detail": detail})


@app.exception_handler(DomainError)
async def domain_error(_: Request, exc: DomainError):
    return JSONResponse(status_code=exc.status, content={"detail": exc.message})


@app.exception_handler(PoolTimeout)
async def pool_timeout(_: Request, exc: PoolTimeout):
    return _err(503, "pool_timeout", "Semua koneksi pool aplikasi sedang dipakai; request menunggu terlalu lama")


@app.exception_handler(psycopg.errors.QueryCanceled)
async def query_canceled(_: Request, exc: psycopg.errors.QueryCanceled):
    return _err(504, "statement_timeout", f"Query dibatalkan (statement_timeout): {str(exc).strip()}")


@app.exception_handler(psycopg.errors.DeadlockDetected)
async def deadlock(_: Request, exc: psycopg.errors.DeadlockDetected):
    metrics.DEADLOCKS_SEEN.inc()
    return _err(409, "deadlock", "Transaksi dibatalkan karena deadlock, silakan ulangi")


@app.exception_handler(psycopg.OperationalError)
async def operational(_: Request, exc: psycopg.OperationalError):
    return _err(503, "database_unavailable", str(exc).strip())


@app.exception_handler(psycopg.Error)
async def db_error(_: Request, exc: psycopg.Error):
    log.warning("DB error: %s", exc)
    return _err(500, f"db_error_{exc.sqlstate or 'unknown'}", str(exc).strip())


# ------------------------------------------------------------------- misc
@app.get("/", include_in_schema=False)
async def root():
    return RedirectResponse("/panel")


@app.get("/panel", include_in_schema=False)
async def panel():
    return FileResponse(STATIC / "panel.html")


@app.get("/uji", include_in_schema=False)
async def uji():
    return FileResponse(STATIC / "uji.html")


@app.get("/health", tags=["ops"])
async def health():
    try:
        async with db.pool.connection(timeout=2) as conn:
            await conn.execute("SELECT 1")
        return {"status": "ok", "scenarios_on": [n for n, s in manager.state.items() if s.enabled]}
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(status_code=503, content={"status": "degraded", "detail": str(exc).strip()})


@app.get("/metrics", tags=["ops"], include_in_schema=False)
async def prometheus_metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
