"""Membaca keluaran EXPLAIN (format teks) menjadi data terstruktur: Seq Scan besar dan node berat."""
import re

# 'Seq Scan on mahasiswa m  (cost=0.00..1234.00 rows=5 width=40)' -> tabel, biaya akhir, estimasi baris
_SEQ_RE = re.compile(r"Seq Scan on (\S+)(?:\s+(?!\()\S+)?\s+\(cost=[\d.]+\.\.([\d.]+) rows=(\d+)")
_NODE_RE = re.compile(r"(Sort|HashAggregate|GroupAggregate|Hash Join|Merge Join|Nested Loop|WindowAgg)\s+\(cost=[\d.]+\.\.([\d.]+) rows=(\d+)")
_FILTER_RE = re.compile(r"^\s*Filter:\s*(.*)")
_CAST_RE = re.compile(r"::[a-z_]+(?: varying| precision)?")
_COND_RE = re.compile(r"\(*([a-z_][a-z0-9_]*)\)* (=|~~\*|~~|<=|>=|<>|<|>) ")


def parse_plan(lines: list[str]) -> dict:
    seq, heavy = [], []
    for i, line in enumerate(lines):
        m = _SEQ_RE.search(line)
        if m:
            filt = None
            for nxt in lines[i + 1 : i + 4]:
                if "(cost=" in nxt:
                    break
                fm = _FILTER_RE.match(nxt)
                if fm:
                    filt = fm.group(1)
                    break
            seq.append({"table": m.group(1), "cost_end": float(m.group(2)), "rows": int(m.group(3)), "filter": filt})
            continue
        n = _NODE_RE.search(line)
        if n:
            heavy.append({"node": n.group(1), "cost_end": float(n.group(2)), "rows": int(n.group(3))})
    return {"seq_scans": seq, "heavy_nodes": heavy}


def filter_columns(filter_text: str | None) -> list[tuple[str, str]]:
    """Kolom dan operator yang dipakai filter, mis. '((nim)::text = ($1)::text)' -> [('nim', '=')]."""
    if not filter_text:
        return []
    cleaned = _CAST_RE.sub("", filter_text)
    out = []
    for col, op in _COND_RE.findall(cleaned):
        if col not in ("and", "or", "not", "any", "all") and (col, op) not in out:
            out.append((col, op))
    return out
