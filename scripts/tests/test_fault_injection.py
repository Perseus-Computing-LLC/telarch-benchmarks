"""Unit tests for scripts/fault_injection.py (small trial counts for fast CI)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "fault_injection.py"


def test_fault_injection_smoke(tmp_path: Path) -> None:
    out = tmp_path / "fault.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--argus-trials",
            "5",
            "--argus-events",
            "20",
            "--kill-trials",
            "3",
            "--baseline-entries",
            "5",
            "--passphrase-trials",
            "5",
            "--canary-count",
            "5",
            "--out",
            str(out),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.exists(), proc.stdout + proc.stderr
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["argus_tamper"]["total_missed"] == 0
    assert data["argus_tamper"]["total_trials"] == 30
    for cls, row in data["argus_tamper"]["classes"].items():
        assert row["detection_rate"] == 1.0, cls
        assert row["position_exact_rate"] == 1.0, cls
    assert data["kibisis_kill9"]["integrity_check_passed"] == 3
    assert data["kibisis_kill9"]["audit_chain_valid"] == 3
    assert data["kibisis_kill9"]["total_baseline_lost"] == 0
    assert data["kibisis_kill9"]["total_committed_lost"] == 0
    assert data["kibisis_crypto"]["wrong_passphrase"]["refused"] == 5
    assert data["kibisis_crypto"]["canary_absence_on_disk"]["canaries_found_plaintext"] == 0
    assert data["kibisis_crypto"]["canary_absence_on_disk"]["positive_control_recovered"] == 5
