"""Jembatan ke Grafana & agen untuk halaman /uji — butuh header X-Admin-Token.

Browser hanya berbicara dengan aplikasi (:8000); aplikasi yang memanggil Grafana dan agen lewat network compose.
Dengan begitu tidak ada masalah CORS dan password Grafana tidak pernah dikirim ke browser.
"""
import asyncio
import base64
import json
import urllib.error
import urllib.parse
import urllib.request

from fastapi import APIRouter, Depends, Query
from fastapi.responses import PlainTextResponse

from ..config import settings
from ..deps import require_admin
from ..services import DomainError

router = APIRouter(prefix="/admin/monitor", tags=["admin / monitor"], dependencies=[Depends(require_admin)])

TIMEOUT_S = 5


def _fetch(url: str, headers: dict | None = None, method: str = "GET", timeout: float = TIMEOUT_S) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


async def _get(url: str, headers: dict | None = None, what: str = "layanan") -> bytes:
    try:
        status, body = await asyncio.to_thread(_fetch, url, headers)
    except (urllib.error.URLError, OSError) as e:
        raise DomainError(502, f"{what} tidak bisa dihubungi: {getattr(e, 'reason', e)}") from e
    if status == 401 and what == "Grafana":
        raise DomainError(502, "Grafana menolak login: samakan GRAFANA_ADMIN_PASSWORD di .env dengan password Grafana")
    if status >= 400:
        raise DomainError(status if status in (404, 409) else 502, f"{what} membalas HTTP {status}: {body[:200].decode(errors='replace')}")
    return body


@router.get("/alerts", summary="Status semua alert rule Grafana (normal / pending / firing)")
async def alerts():
    auth = base64.b64encode(f"{settings.grafana_user}:{settings.grafana_password}".encode()).decode()
    body = await _get(f"{settings.grafana_url}/api/prometheus/grafana/api/v1/rules",
                      {"Authorization": f"Basic {auth}"}, "Grafana")
    rows = []
    for g in json.loads(body)["data"]["groups"]:
        for r in g["rules"]:
            labels = r.get("labels") or {}
            active = [a for a in r.get("alerts") or [] if str(a.get("state", "")).lower().startswith(("alerting", "firing", "pending"))]
            rows.append({
                "name": r["name"],
                "state": "normal" if str(r.get("state", "")).lower() in ("inactive", "normal") else str(r.get("state")).lower(),
                "scenario": labels.get("scenario"),
                "severity": labels.get("severity"),
                "summary": "; ".join(filter(None, ((a.get("annotations") or {}).get("summary") for a in active[:2]))),
                "since": min((a.get("activeAt") for a in active if a.get("activeAt")), default=None),
            })
    order = {"firing": 0, "pending": 1}
    return sorted(rows, key=lambda x: (order.get(x["state"], 2), x["name"]))


@router.get("/agent", summary="Status agen (dry-run, Telegram)")
async def agent_health():
    return json.loads(await _get(f"{settings.agent_url}/health", what="Agen"))


@router.get("/incidents", summary="Daftar insiden agen")
async def incidents():
    return json.loads(await _get(f"{settings.agent_url}/incidents", what="Agen"))


@router.get("/incidents/{incident_id}/report", response_class=PlainTextResponse, summary="Resume report Markdown dari agen")
async def report(incident_id: str, phase: str | None = Query(default=None, pattern="^(firing|resolved)$")):
    q = f"?phase={phase}" if phase else ""
    body = await _get(f"{settings.agent_url}/incidents/{urllib.parse.quote(incident_id)}/report{q}", what="Agen")
    return PlainTextResponse(body.decode("utf-8", errors="replace"), media_type="text/markdown; charset=utf-8")


@router.post("/llm-test", summary="Uji analisis LLM agen pada insiden tersimpan (tanpa Telegram)")
async def llm_test(incident: str | None = None):
    """Diteruskan ke agen POST /debug/llm-test. Bisa 10-60 dtk; memakai kuota Claude API."""
    q = f"?incident={urllib.parse.quote(incident)}" if incident else ""
    try:
        status, body = await asyncio.to_thread(_fetch, f"{settings.agent_url}/debug/llm-test{q}", None, "POST", 200)
    except (urllib.error.URLError, OSError) as e:
        raise DomainError(502, f"Agen tidak bisa dihubungi: {getattr(e, 'reason', e)}") from e
    try:
        data = json.loads(body)
    except ValueError:
        raise DomainError(502, f"Agen membalas HTTP {status}: {body[:200].decode(errors='replace')}")
    if status == 404:
        raise DomainError(404, data.get("detail") or "insiden tidak ditemukan")
    return data  # {"ok": false, "error": ...} juga diteruskan apa adanya supaya halaman bisa menampilkan alasannya
