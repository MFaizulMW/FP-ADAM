"""Membaca payload webhook Grafana menjadi daftar AlertEvent.

Parser sengaja longgar: webhook HARUS dibalas 2xx, jadi field yang hilang diberi nilai bawaan,
bukan menolak payload.
"""
import hashlib
import json
from dataclasses import asdict, dataclass, field


@dataclass
class AlertEvent:
    status: str  # firing | resolved
    alertname: str
    scenario: str
    category: str
    severity: str
    fingerprint: str
    starts_at: str
    ends_at: str | None
    summary: str
    description: str
    values: dict = field(default_factory=dict)
    labels: dict = field(default_factory=dict)
    generator_url: str = ""

    def to_dict(self):
        return asdict(self)


def _fingerprint(labels: dict) -> str:
    return hashlib.sha1(json.dumps(labels, sort_keys=True).encode()).hexdigest()[:16]


def parse_payload(payload: dict) -> list[AlertEvent]:
    events = []
    group_status = payload.get("status", "firing")
    for a in payload.get("alerts") or []:
        labels = a.get("labels") or {}
        ann = a.get("annotations") or {}
        ends = a.get("endsAt")
        if ends and ends.startswith("0001-01-01"):  # Grafana: belum berakhir
            ends = None
        events.append(
            AlertEvent(
                status=a.get("status", group_status),
                alertname=labels.get("alertname", "unknown"),
                scenario=labels.get("scenario", "umum"),
                category=labels.get("category", "unknown"),
                severity=labels.get("severity", "warning"),
                fingerprint=a.get("fingerprint") or _fingerprint(labels),
                starts_at=a.get("startsAt", ""),
                ends_at=ends,
                summary=ann.get("summary", ""),
                description=ann.get("description", ""),
                values=a.get("values") or {},
                labels=labels,
                generator_url=a.get("generatorURL", ""),
            )
        )
    return events
