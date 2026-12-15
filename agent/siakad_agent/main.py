"""Layanan agen: POST /webhook (dari Grafana), plus endpoint bantu untuk melihat insiden & menguji koneksi DB."""
import asyncio
import logging

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from . import actions as actionsmod
from . import llm as llmmod
from . import notify
from . import report as reportmod
from . import snapshot as snapmod
from . import tools as toolsmod
from .alerts import parse_payload
from .config import settings
from .processor import process_events, send_report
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
    tg_ok, tg_why = notify.telegram_status(settings)
    return {"status": "ok", "incidents": len(store.incidents), "dry_run": settings.dry_run,
            "telegram_report": tg_ok, "telegram_detail": tg_why, "analysis": _analysis_status()}


def _analysis_status() -> str:
    if not settings.llm_enabled:
        return "dimatikan (AGENT_ANALYSIS)"
    return f"llm ({settings.llm_model}, effort {settings.llm_effort})" + ("" if settings.has_llm_key else " — PERINGATAN: ANTHROPIC_API_KEY kosong")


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


def _get_incident(incident_id: str) -> dict:
    inc = store.incidents.get(incident_id)
    if not inc:
        raise HTTPException(404, "insiden tidak ditemukan")
    return inc


@app.get("/incidents/{incident_id}/report", response_class=PlainTextResponse,
         summary="Resume report Markdown (fase terakhir; ?phase=firing|resolved untuk memilih)")
async def incident_report(incident_id: str, phase: str | None = None):
    inc = _get_incident(incident_id)
    phase = phase or ("resolved" if inc["status"] == "resolved" else "firing")
    if phase not in ("firing", "resolved"):
        raise HTTPException(400, "phase harus firing atau resolved")
    if phase == "resolved" and inc["status"] != "resolved":
        raise HTTPException(409, "insiden belum pulih; laporan resolved belum ada (pakai phase=firing)")
    return PlainTextResponse(reportmod.markdown(inc, phase, settings), media_type="text/markdown; charset=utf-8")


@app.post("/incidents/{incident_id}/report/send", summary="Kirim ulang resume report insiden ke Telegram")
async def incident_report_send(incident_id: str, phase: str | None = None):
    inc = _get_incident(incident_id)
    phase = phase or ("resolved" if inc["status"] == "resolved" else "firing")
    return await send_report(inc, phase, store, settings)


@app.post("/debug/telegram-test", summary="Kirim pesan uji ke grup Telegram (cek token & chat ID)")
async def telegram_test():
    text = ("🧪 Uji koneksi agen SIAKAD\n"
            "Bila pesan ini muncul, resume report insiden akan terkirim ke grup ini.\n"
            f"Mode tindakan: {'dry-run' if settings.dry_run else 'eksekusi'}")
    return await asyncio.to_thread(notify.send_telegram, text, settings)


def _diagnose_now(alert: dict) -> tuple[dict, list[dict]]:
    box = toolsmod.Toolbox(cfg=settings)
    try:
        diag = llmmod.analyze(alert, box, settings)
    finally:
        box.close()
    return diag, toolsmod.build_proposals(diag.pop("action_requests"), box.seen, settings)


@app.post("/debug/llm-test", summary="Diagnosis ulang insiden tersimpan terhadap database SEKARANG (tanpa Telegram, insiden tidak diubah)")
async def llm_test(incident: str | None = None):
    """Tanpa parameter: insiden terbaru. Bisa sampai ±90 dtk dan memakai kuota API."""
    inc = store.incidents.get(incident) if incident else max(store.incidents.values(), key=lambda i: i["id"], default=None)
    if not inc:
        raise HTTPException(404, "insiden tidak ditemukan (jalankan satu skenario dulu)")
    try:
        diag, _ = await asyncio.to_thread(_diagnose_now, inc)
    except llmmod.LLMError as e:
        return JSONResponse({"ok": False, "incident": inc["id"], "error": str(e)}, status_code=502)
    preview = reportmod.telegram_text({**inc, "diagnosis": diag, "actions": []}, "firing", settings)
    return {"ok": True, "incident": inc["id"], "llm": diag.get("llm"), "model": diag.get("model"),
            "telegram_chars": len(preview), "telegram_preview": preview}


@app.post("/debug/snapshot", summary="Ambil snapshot sekarang (uji hak akses & isi snapshot, tidak membuat insiden)")
async def debug_snapshot():
    snap = await asyncio.to_thread(snapmod.take_snapshot)
    return {"summary": snapmod.summarize(snap), "snapshot": to_plain(snap)}


@app.post("/debug/diagnose", summary="Diagnosis LLM dari kondisi DB SEKARANG + rencana tindakan (selalu dry-run, tidak membuat insiden)")
async def debug_diagnose(keluhan: str = "Pemeriksaan manual: cari masalah yang sedang terjadi di database."):
    try:
        diag, proposals = await asyncio.to_thread(_diagnose_now, {"alertname": "manual", "summary": keluhan})
    except llmmod.LLMError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=502)
    plan = await asyncio.to_thread(actionsmod.execute, proposals, True, settings)
    return {"ok": True, "dry_run_forced": True, "diagnosis": to_plain(diag), "plan_dry_run": to_plain(plan)}
