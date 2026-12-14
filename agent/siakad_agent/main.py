"""Layanan agen: POST /webhook (dari Grafana), plus endpoint bantu untuk melihat insiden & menguji koneksi DB."""
import asyncio
import logging

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from . import actions as actionsmod
from . import diagnosis as diagmod
from . import snapshot as snapmod
from .alerts import parse_payload
from .config import settings
from .processor import process_events
from .store import IncidentStore, to_plain

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("agent")

app = FastAPI(title="SIAKAD Agent", version="0.1.0")
store = IncidentStore(settings.data_dir)


async def _safe_process(events):
    try:
        await process_events(events, store)
    except Exception:  # jangan sampai satu alert bermasalah mematikan pemrosesan berikutnya
        log.exception("gagal memproses alert")


@app.get("/health")
async def health():
    return {"status": "ok", "incidents": len(store.incidents), "dry_run": settings.dry_run}


@app.get("/health/db", summary="Cek login role agent & hak aksesnya")
async def health_db():
    return await asyncio.to_thread(snapmod.ping)


@app.post("/webhook", summary="Penerima alert Grafana (selalu 2xx bila JSON valid)")
async def webhook(request: Request, background: BackgroundTasks):
    try:
        payload = await request.json()
    except ValueError:
        return JSONResponse({"error": "body bukan JSON"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "payload harus objek JSON"}, status_code=400)
    events = parse_payload(payload)
    log.info("webhook diterima: status=%s, %d alert (%s)", payload.get("status"), len(events), ", ".join(f"{e.alertname}:{e.status}" for e in events))
    # balas dulu, proses di latar: snapshot bisa makan beberapa detik, Grafana tidak boleh menunggu
    background.add_task(_safe_process, events)
    return {"accepted": len(events)}


@app.get("/incidents")
async def incidents():
    return store.summaries()


@app.get("/incidents/{incident_id}")
async def incident(incident_id: str):
    inc = store.incidents.get(incident_id)
    if not inc:
        raise HTTPException(404, "insiden tidak ditemukan")
    return inc


@app.post("/debug/snapshot", summary="Ambil snapshot sekarang (uji hak akses & isi snapshot, tidak membuat insiden)")
async def debug_snapshot():
    snap = await asyncio.to_thread(snapmod.take_snapshot)
    return {"summary": snapmod.summarize(snap), "snapshot": to_plain(snap)}


@app.post("/debug/diagnose", summary="Diagnosis dari kondisi DB SEKARANG + rencana tindakan (selalu dry-run, tidak membuat insiden)")
async def debug_diagnose(category: str | None = None):
    snap = await asyncio.to_thread(snapmod.take_snapshot)
    categories = [category] if category else list(diagmod.DIAGNOSERS)
    out = []
    for c in categories:
        diag = diagmod.diagnose(c, snap, settings)
        plan = await asyncio.to_thread(actionsmod.execute, diag["proposed_actions"], True, settings)
        out.append({**diag, "plan_dry_run": plan})
    return {"dry_run_forced": True, "snapshot_ok": snap.get("ok"), "snapshot_error": snap.get("error"), "diagnoses": to_plain(out)}
