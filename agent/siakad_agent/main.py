"""Layanan agen: POST /webhook (dari Grafana), plus endpoint bantu untuk melihat insiden & menguji koneksi DB."""
import asyncio
import logging

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from . import actions as actionsmod
from . import diagnosis as diagmod
from . import llm as llmmod
from . import notify
from . import report as reportmod
from . import snapshot as snapmod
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
    if not settings.use_llm:
        return "rule-based" + (" (AGENT_ANALYSIS=rule)" if settings.analysis_mode == "rule" else " (ANTHROPIC_API_KEY kosong)")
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


@app.post("/debug/llm-test", summary="Jalankan analisis LLM pada insiden tersimpan (tidak mengirim Telegram, tidak mengubah insiden)")
async def llm_test(incident: str | None = None):
    """Tanpa parameter: insiden terbaru yang punya snapshot firing. Butuh ±10-20 dtk dan memakai kuota API."""
    cands = [i for i in store.incidents.values() if (i.get("snapshots") or {}).get("firing")]
    inc = store.incidents.get(incident) if incident else max(cands, key=lambda i: i["id"], default=None)
    if not inc:
        raise HTTPException(404, "insiden tidak ditemukan (jalankan satu skenario dulu)")
    if not (inc.get("snapshots") or {}).get("firing"):
        raise HTTPException(404, f"insiden {inc['id']} tidak punya snapshot saat alert")
    rule = inc.get("diagnosis") or {}
    rule = {**rule, **(rule.get("rule_based") or {})}  # bila sudah pernah dianalisis LLM, mulai lagi dari hasil aturan
    try:
        diag = await asyncio.to_thread(llmmod.analyze, inc, inc["snapshots"]["firing"], rule, inc.get("actions") or [], settings)
    except llmmod.LLMError as e:
        return JSONResponse({"ok": False, "incident": inc["id"], "error": str(e)}, status_code=502)
    preview = reportmod.telegram_text({**inc, "diagnosis": diag}, "firing", settings)
    return {"ok": True, "incident": inc["id"], "llm": diag.get("llm"), "model": diag.get("model"),
            "telegram_chars": len(preview), "telegram_preview": preview}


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
