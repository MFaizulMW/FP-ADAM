"""Tes terhadap PostgreSQL sungguhan. Dilewati kecuali AGENT_TEST_DSN diisi, mis.
   AGENT_TEST_DSN=postgresql://agent:agent@localhost:5432/siakad pytest tests/test_snapshot_db.py
"""
import os

import pytest

from siakad_agent import snapshot

DSN = os.environ.get("AGENT_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="AGENT_TEST_DSN tidak diisi")


def test_semua_bagian_snapshot_berhasil():
    snap = snapshot.take_snapshot(DSN)
    assert snap["error"] is None, snap["error"]
    assert snap["section_errors"] == {}, snap["section_errors"]
    assert snap["database"][0]["max_connections"] > 0
    assert snapshot.summarize(snap)


def test_ping_menunjukkan_hak_role_agent():
    p = snapshot.ping(DSN)
    assert p["ok"] and p["pg_monitor"] and p["pg_signal_backend"] and p["pg_use_reserved_connections"]
