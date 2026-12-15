"""Alur penanganan alert (tahap 0-4 dari agent/ALUR.md):
deduplikasi -> snapshot -> diagnosis -> tindakan (dry-run bawaan) -> catat insiden -> resume report.

Resume report dikirim sekali saat insiden dibuka (setelah tindakan) dan sekali saat pulih
(dengan perbandingan sebelum/sesudah). Kiriman ulang Grafana ('repeat') tidak memicu laporan baru.
"""
import asyncio
import logging
from typing import Callable

from . import actions as actionsmod
from . import diagnosis as diagmod
from . import llm as llmmod
from . import notify
from . import report as reportmod
from . import snapshot as snapmod
from .alerts import AlertEvent
from .config import Settings, settings
from .store import IncidentStore

log = logging.getLogger("agent.processor")


async def process_events(
    events: list[AlertEvent],
    store: IncidentStore,
    take: Callable[[], dict] = snapmod.take_snapshot,
    execute: Callable = actionsmod.execute,
    cfg: Settings = settings,
    send: Callable[[str, Settings], dict] | None = None,
) -> list[dict]:
    """Proses semua alert dalam satu payload webhook. Satu snapshot dipakai bersama oleh semua insiden baru di payload itu."""
    needs: list[tuple[dict, str]] = []

    # bagian ini sinkron (tanpa await) sehingga payload bersamaan dengan fingerprint sama tidak membuat insiden ganda
    for ev in events:
        inc = store.find_open(ev.fingerprint)
        if ev.status == "firing":
            if inc:
                store.add_event(inc, "repeat")
                log.info("alert %s [%s] masih firing (kirim ulang Grafana) -> insiden %s, snapshot dilewati", ev.alertname, ev.scenario, inc["id"])
                continue
            inc = store.create(ev)
            log.info("INSIDEN BARU %s | %s severity=%s scenario=%s category=%s | %s", inc["id"], ev.alertname, ev.severity, ev.scenario, ev.category, ev.summary)
            needs.append((inc, "firing"))
        elif ev.status == "resolved":
            if not inc:
                log.info("alert %s [%s] resolved, tetapi tidak ada insiden terbuka -> diabaikan", ev.alertname, ev.scenario)
                continue
            store.resolve(inc, ev)
            log.info("INSIDEN SELESAI %s | %s kembali normal", inc["id"], ev.alertname)
            needs.append((inc, "resolved"))
        else:
            log.warning("status alert tidak dikenal %r pada %s", ev.status, ev.alertname)

    if not needs:
        return []

    snap = await asyncio.to_thread(take)
    for inc, phase in needs:
        store.set_snapshot(inc, phase, snap)
    names = ", ".join(f"{i['alertname']}({p})" for i, p in needs)
    log.info("SNAPSHOT untuk %s", names)
    try:
        for line in snapmod.summarize(snap):
            log.info("  %s", line)
    except Exception:  # ringkasan hanya untuk log; snapshot sudah tersimpan
        log.exception("gagal membuat ringkasan snapshot")
    log.info("  detail lengkap: GET /incidents/<id> atau file %s", store.dir)

    acted: set[int] = set()  # pid yang sudah ditindak pada payload ini (insiden berbeda tidak menindak sesi yang sama dua kali)
    for inc, phase in needs:
        if phase == "firing":
            await _handle_firing(inc, snap, store, execute, cfg, acted)
        await send_report(inc, phase, store, cfg, send)
    return [i for i, _ in needs]


async def send_report(inc: dict, phase: str, store: IncidentStore, cfg: Settings = settings,
                      send: Callable[[str, Settings], dict] | None = None) -> dict:
    """Tahap 4: tulis resume report Markdown lalu kirim versi ringkas ke Telegram.
    Gagal di sini hanya dicatat: insiden, diagnosis, dan tindakan sudah tersimpan."""
    send = send or notify.send_telegram  # dicari saat dipanggil, supaya tes bisa menggantinya
    try:
        path = store.save_report(inc, phase, reportmod.markdown(inc, phase, cfg))
        tg = await asyncio.to_thread(send, reportmod.telegram_text(inc, phase, cfg), cfg)
        store.set_report(inc, phase, path, tg)
        log.info("  RESUME REPORT (%s): %s | Telegram %s", phase, path.name, tg["detail"])
        return tg
    except Exception:
        log.exception("resume report gagal untuk insiden %s (%s)", inc["id"], phase)
        return {"sent": False, "detail": "gagal membuat laporan (lihat log agen)"}


async def _handle_firing(inc: dict, snap: dict, store: IncidentStore, execute: Callable, cfg: Settings, acted: set):
    """Diagnosis lalu tindakan. Kegagalan di sini tidak boleh menghilangkan snapshot yang sudah tersimpan."""
    try:
        diag = diagmod.diagnose(inc["category"], snap, cfg)
        store.set_diagnosis(inc, diag)
        for line in diagmod.render(diag):
            log.info("  %s", line)
        proposals = diag["proposed_actions"]
        results: list[dict] = []
        if not proposals:
            log.info("  TINDAKAN: tidak ada yang diusulkan")
        else:
            results = await asyncio.to_thread(execute, proposals, cfg.dry_run, cfg, acted)
            store.set_actions(inc, results, cfg.dry_run)
            for line in actionsmod.render(results, cfg.dry_run):
                log.info(line)
    except Exception:
        log.exception("diagnosis/tindakan gagal untuk insiden %s", inc["id"])
        return
    # Tindakan sudah jalan dulu (cepat); analisis LLM menyusul dan hanya mengganti isi analisis di laporan.
    if cfg.use_llm:
        await _llm_analysis(inc, snap, diag, results, store, cfg)


async def _llm_analysis(inc: dict, snap: dict, diag: dict, results: list[dict], store: IncidentStore, cfg: Settings):
    analyze = llmmod.analyze  # dicari saat dipanggil, supaya tes bisa menggantinya
    try:
        new = await asyncio.to_thread(analyze, inc, snap, diag, results, cfg)
    except llmmod.LLMError as e:
        log.warning("  ANALISIS LLM gagal (%s) -> memakai diagnosis rule-based", e)
        store.set_diagnosis(inc, {**diag, "engine": "rule", "llm_error": str(e)})
        return
    except Exception as e:
        log.exception("  ANALISIS LLM error tak terduga -> memakai diagnosis rule-based")
        store.set_diagnosis(inc, {**diag, "engine": "rule", "llm_error": f"{type(e).__name__}"})
        return
    store.set_diagnosis(inc, new)
    u = new.get("llm") or {}
    log.info("  ANALISIS LLM (%s, %s dtk, input %s / output %s): %s [keyakinan %s]",
             new.get("model"), u.get("seconds"), u.get("input_tokens"), u.get("output_tokens"), new["title"], new["confidence"])
