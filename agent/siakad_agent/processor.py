"""Alur penanganan alert (tahap 1-2 dari agent/ALUR.md): deduplikasi -> snapshot -> catat insiden.

Tahap diagnosis, follow-up, dan resume report akan dipasang setelah snapshot di `process_events`.
"""
import asyncio
import logging
from typing import Callable

from . import snapshot as snapmod
from .alerts import AlertEvent
from .store import IncidentStore

log = logging.getLogger("agent.processor")


async def process_events(events: list[AlertEvent], store: IncidentStore, take: Callable[[], dict] = snapmod.take_snapshot) -> list[dict]:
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
    return [i for i, _ in needs]
