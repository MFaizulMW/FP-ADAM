"""Penyimpanan insiden: satu file JSON per insiden di <data_dir>/incidents/ (bertahan saat container restart)."""
import json
import logging
import os
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from .alerts import AlertEvent

log = logging.getLogger("agent.store")


def json_default(o):
    if isinstance(o, Decimal):
        return float(o)
    if isinstance(o, (datetime, date)):
        return o.isoformat()
    if isinstance(o, timedelta):
        return o.total_seconds()
    return str(o)


def to_plain(obj):
    """Ubah objek hasil query (Decimal, datetime, ...) menjadi struktur JSON murni."""
    return json.loads(json.dumps(obj, default=json_default))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class IncidentStore:
    def __init__(self, data_dir):
        self.dir = Path(data_dir) / "incidents"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.incidents: dict[str, dict] = {}
        for p in sorted(self.dir.glob("*.json")):
            try:
                inc = json.loads(p.read_text(encoding="utf-8"))
                self.incidents[inc["id"]] = inc
            except (OSError, ValueError, KeyError) as e:
                log.warning("lewati file insiden rusak %s: %s", p.name, e)
        log.info("store dimuat: %d insiden (%d terbuka) dari %s", len(self.incidents), sum(i["status"] == "open" for i in self.incidents.values()), self.dir)

    def _save(self, inc: dict):
        path = self.dir / f"{inc['id']}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(inc, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def find_open(self, fingerprint: str) -> dict | None:
        for inc in self.incidents.values():
            if inc["fingerprint"] == fingerprint and inc["status"] == "open":
                return inc
        return None

    def create(self, ev: AlertEvent) -> dict:
        now = datetime.now(timezone.utc)
        safe_name = re.sub(r"[^A-Za-z0-9_-]", "", ev.alertname)
        inc = {
            "id": f"{now:%Y%m%d-%H%M%S}-{safe_name}-{ev.fingerprint[:8]}",
            "fingerprint": ev.fingerprint,
            "alertname": ev.alertname,
            "scenario": ev.scenario,
            "category": ev.category,
            "severity": ev.severity,
            "status": "open",
            "opened_at": _now(),
            "alert_started_at": ev.starts_at,
            "resolved_at": None,
            "summary": ev.summary,
            "description": ev.description,
            "values": ev.values,
            "generator_url": ev.generator_url,
            "events": [{"ts": _now(), "type": "firing"}],
            "snapshots": {},
            "diagnosis": None,
            "actions": [],
            "duration_s": None,
        }
        self.incidents[inc["id"]] = inc
        self._save(inc)
        return inc

    def add_event(self, inc: dict, type_: str, **extra):
        inc["events"].append({"ts": _now(), "type": type_, **extra})
        self._save(inc)

    def set_snapshot(self, inc: dict, phase: str, snapshot: dict):
        inc["snapshots"][phase] = to_plain(snapshot)
        self._save(inc)

    def set_diagnosis(self, inc: dict, diagnosis: dict):
        inc["diagnosis"] = to_plain(diagnosis)
        self._save(inc)

    def set_actions(self, inc: dict, results: list[dict], dry_run: bool):
        inc["actions"] = to_plain(results)
        inc["actions_dry_run"] = dry_run
        self._save(inc)

    def save_report(self, inc: dict, phase: str, text: str) -> Path:
        """Simpan resume report Markdown ke <data_dir>/reports/<id>-<phase>.md."""
        rdir = self.dir.parent / "reports"
        rdir.mkdir(parents=True, exist_ok=True)
        path = rdir / f"{inc['id']}-{phase}.md"
        path.write_text(text, encoding="utf-8")
        return path

    def set_report(self, inc: dict, phase: str, path: Path, telegram: dict):
        inc.setdefault("reports", {})[phase] = {"ts": _now(), "file": str(path), "telegram": telegram}
        self._save(inc)

    def resolve(self, inc: dict, ev: AlertEvent):
        inc["status"] = "resolved"
        inc["resolved_at"] = ev.ends_at or _now()
        inc["events"].append({"ts": _now(), "type": "resolved"})
        try:  # lama insiden dihitung dari saat agen membukanya sampai alert pulih
            opened = datetime.fromisoformat(inc["opened_at"])
            closed = datetime.now(timezone.utc)
            inc["duration_s"] = round((closed - opened).total_seconds())
        except (ValueError, TypeError):
            pass
        self._save(inc)

    def summaries(self) -> list[dict]:
        keys = ("id", "alertname", "scenario", "category", "severity", "status", "opened_at", "resolved_at", "summary", "duration_s")
        rows = [{k: i.get(k) for k in keys} | {
            "repeats": sum(e["type"] == "repeat" for e in i["events"]),
            "snapshots": list(i["snapshots"]),
            "diagnosis": (i.get("diagnosis") or {}).get("title"),
            "actions": [f"{a['status']}:{a['kind']}:{a['pid']}" for a in i.get("actions", [])],
            "reports": {p: r["telegram"].get("sent") for p, r in (i.get("reports") or {}).items()},
        } for i in self.incidents.values()]
        return sorted(rows, key=lambda r: r["opened_at"], reverse=True)
