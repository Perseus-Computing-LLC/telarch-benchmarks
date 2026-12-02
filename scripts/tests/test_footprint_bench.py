"""Unit tests for scripts/footprint_bench.py (tiny sizes for fast CI)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "footprint_bench.py"


def test_footprint_bench_smoke(tmp_path: Path) -> None:
    out = tmp_path / "footprint.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--runs",
            "1",
            "--kibisis-sizes",
            "50",
            "--probes",
            "10",
            "--harpe-turns",
            "20",
            "--harpe-items",
            "30",
            "--argus-events",
            "100",
            "--out",
            str(out),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.exists(), proc.stdout + proc.stderr
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["summary"]["kibisis"]["50"]["put_ms_p50"]["median"] > 0
    assert data["summary"]["kibisis"]["50"]["search_ms_p50"]["median"] > 0
    assert data["summary"]["kibisis"]["50"]["peak_rss_mb"]["median"] > 0
    assert data["summary"]["harpe"]["turn_us_p50"]["median"] > 0
    assert data["summary"]["harpe"]["peak_rss_mb"]["median"] > 0
    assert data["summary"]["argus"]["append_events_per_s"]["median"] > 0
    assert data["summary"]["argus"]["verify_events_per_s"]["median"] > 0
    assert data["summary"]["argus"]["peak_rss_mb"]["median"] > 0
