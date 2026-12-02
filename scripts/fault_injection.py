#!/usr/bin/env python3
"""Integrity-under-fault harness for Argus (linear SHA-256 hash chain) and Kibisis (encrypted vault).

Runs completely offline at $0 against the released/vendored library versions:
1. Argus tamper trials across 5 tamper classes (byte_edit, delete, insert, reorder, truncate):
   - Reports detection rate per class, whether the broken sequence position was reported and matched,
     and the rule-of-three 95% upper bound on undetected tamper rate when 0 misses occur (3 / N).
   - For truncate, tests both unanchored mid-line byte truncation (truncate_midline) and whole-line
     tail truncation verified against a saved ChainAnchor (truncate_tail_anchored), and records the
     expected unanchored clean-prefix behavior explicitly.
2. Kibisis fault trials:
   - SIGKILL (kill -9) during active encrypted writes for N trials: verifies vault reopens cleanly,
     SQLCipher PRAGMA integrity_check passes, audit chain verifies, 0 pre-committed baseline entries
     are lost, and 0 acknowledged post-put() writes are lost.
   - Wrong passphrase refusal across N distinct wrong passphrases.
   - Planted canary string absence from raw vault + sidecar (-wal/-shm) bytes on disk.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import random
import secrets
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import bench_env  # noqa: E402

ROOT = Path(SCRIPT_DIR).parent


def rule_of_three_upper_bound(n: int, failures: int) -> float | None:
    """95% upper confidence bound on true failure rate when 0 failures occur in n trials (3 / n)."""
    if n <= 0 or failures != 0:
        return None
    return round(3.0 / n, 6)


def _check_versions() -> dict[str, Any]:
    import argus_ledger
    import kibisis

    vendored = bench_env.crate_versions()
    installed = {
        "argus-ledger": getattr(argus_ledger, "__version__", None),
        "kibisis": getattr(kibisis, "__version__", None),
    }
    for name, inst in installed.items():
        expected = bench_env.pep440(vendored[name])
        if inst != expected:
            raise SystemExit(
                f"{name} {inst} does not match vendored {vendored[name]} ({expected})"
            )
    return {"vendored": vendored, "installed": installed}


def run_argus_tamper_trials(
    *, trials_per_class: int = 200, ledger_events: int = 200, seed: int = 20261202
) -> dict[str, Any]:
    from argus_ledger import AppendOnlyLedger, ChainAnchor

    rng = random.Random(seed)
    with tempfile.TemporaryDirectory(prefix="argus-fault-") as tmp:
        base_path = Path(tmp) / "base.jsonl"
        ledger = AppendOnlyLedger(str(base_path))
        for i in range(ledger_events):
            ledger.append(
                "fault.trial.event",
                "fault-harness",
                {"index": i, "tag": f"payload-{i:04d}-marker"},
            )
        clean_report = ledger.verify_chain()
        if not clean_report.valid or clean_report.total_events != ledger_events:
            raise RuntimeError(f"baseline Argus ledger failed clean verify: {clean_report}")
        anchor = ChainAnchor(sequence=clean_report.total_events, event_hash=clean_report.head_hash)
        orig_bytes = base_path.read_bytes()
        orig_lines = orig_bytes.splitlines(keepends=True)

        classes = (
            "byte_edit",
            "delete",
            "insert",
            "reorder",
            "truncate_midline",
            "truncate_tail_anchored",
        )
        results: dict[str, Any] = {}
        trial_path = Path(tmp) / "trial.jsonl"

        for cls in classes:
            detected = 0
            pos_reported = 0
            pos_exact = 0
            sample_errors: list[dict[str, Any]] = []

            for t in range(trials_per_class):
                use_anchor = False
                if cls == "byte_edit":
                    idx = rng.randrange(0, ledger_events)
                    expected_seq = idx + 1
                    line = bytearray(orig_lines[idx])
                    marker = b"payload-"
                    pos = line.find(marker)
                    if pos == -1:
                        pos = len(line) // 2
                    target = pos + len(marker)
                    line[target] = ord("9") if line[target] != ord("9") else ord("8")
                    tampered = b"".join(orig_lines[:idx] + [bytes(line)] + orig_lines[idx + 1 :])
                elif cls == "delete":
                    # Delete any interior line (1..N-1); deleting the final line is tail truncation.
                    idx = rng.randrange(0, ledger_events - 1)
                    expected_seq = idx + 1
                    tampered = b"".join(orig_lines[:idx] + orig_lines[idx + 1 :])
                elif cls == "insert":
                    idx = rng.randrange(0, ledger_events)
                    src = rng.randrange(0, ledger_events)
                    # Inserted line sits at 1-based position idx + 1 (unless identical to expected seq at idx,
                    # in which case the duplicate shifts the next line at idx + 2).
                    expected_seq = idx + 2 if src == idx else idx + 1
                    tampered = b"".join(orig_lines[:idx] + [orig_lines[src]] + orig_lines[idx:])
                elif cls == "reorder":
                    i = rng.randrange(0, ledger_events - 1)
                    j = rng.randrange(i + 1, ledger_events)
                    expected_seq = i + 1
                    mut = list(orig_lines)
                    mut[i], mut[j] = mut[j], mut[i]
                    tampered = b"".join(mut)
                elif cls == "truncate_midline":
                    idx = rng.randrange(0, ledger_events)
                    expected_seq = idx + 1
                    prefix = b"".join(orig_lines[:idx])
                    cut = rng.randrange(1, max(2, len(orig_lines[idx]) - 2))
                    tampered = prefix + orig_lines[idx][:cut]
                elif cls == "truncate_tail_anchored":
                    keep = rng.randrange(1, ledger_events)
                    expected_seq = ledger_events
                    use_anchor = True
                    tampered = b"".join(orig_lines[:keep])
                else:
                    raise AssertionError(cls)

                trial_path.write_bytes(tampered)
                is_detected = False
                reported_seq = None
                err_text = None
                try:
                    rep = AppendOnlyLedger(str(trial_path)).verify_chain(anchor=anchor if use_anchor else None)
                    if not rep.valid:
                        is_detected = True
                        reported_seq = rep.first_broken_sequence
                        err_text = rep.error_detail
                except Exception as exc:  # noqa: BLE001
                    is_detected = True
                    err_text = f"{type(exc).__name__}: {exc}"

                if is_detected:
                    detected += 1
                if reported_seq is not None:
                    pos_reported += 1
                    if reported_seq == expected_seq:
                        pos_exact += 1
                if len(sample_errors) < 3:
                    sample_errors.append(
                        {
                            "trial": t,
                            "expected_seq": expected_seq,
                            "reported_seq": reported_seq,
                            "detected": is_detected,
                            "detail": (err_text or "")[:160],
                        }
                    )

            misses = trials_per_class - detected
            results[cls] = {
                "trials": trials_per_class,
                "detected": detected,
                "missed": misses,
                "detection_rate": round(detected / trials_per_class, 6),
                "position_reported": pos_reported,
                "position_exact_match": pos_exact,
                "position_exact_rate": round(pos_exact / trials_per_class, 6),
                "anchored": cls == "truncate_tail_anchored",
                "rule_of_three_95_upper_bound_miss_rate": rule_of_three_upper_bound(trials_per_class, misses),
                "samples": sample_errors,
            }

        # Document unanchored whole-line tail truncation explicitly (valid prefix by construction).
        unanchored_path = Path(tmp) / "unanchored_tail.jsonl"
        unanchored_path.write_bytes(b"".join(orig_lines[: ledger_events - 1]))
        unanchored_rep = AppendOnlyLedger(str(unanchored_path)).verify_chain()

    total_trials = trials_per_class * len(classes)
    total_detected = sum(v["detected"] for v in results.values())
    total_misses = total_trials - total_detected
    return {
        "ledger_shape": "Argus is a linear SHA-256 hash chain.",
        "ledger_events_per_trial": ledger_events,
        "seed": seed,
        "total_trials": total_trials,
        "total_detected": total_detected,
        "total_missed": total_misses,
        "overall_detection_rate": round(total_detected / total_trials, 6),
        "overall_rule_of_three_95_upper_bound_miss_rate": rule_of_three_upper_bound(total_trials, total_misses),
        "classes": results,
        "unanchored_clean_tail_truncation_note": (
            "Without a saved ChainAnchor, cleanly removing complete trailing lines leaves a valid prefix "
            f"(verified valid={unanchored_rep.valid}, total_events={unanchored_rep.total_events}); "
            "tail truncation detection requires a saved ChainAnchor (tested in truncate_tail_anchored)."
        ),
    }


def _kill9_writer_child(db_path: str, passphrase: str) -> None:
    import kibisis

    vault = kibisis.SQLiteMemoryVault(db_path, passphrase=passphrase, auto_gate=False)
    print("READY", flush=True)
    i = 0
    while True:
        key = f"live_{i:06d}"
        vault.put("stress", key, f"active write payload {i} " + ("x" * 128))
        print(f"COMMITTED {key}", flush=True)
        i += 1


def run_kibisis_kill9_trials(*, trials: int = 100, baseline_entries: int = 25, seed: int = 20261202) -> dict[str, Any]:
    import kibisis

    rng = random.Random(seed + 1)
    passphrase = "fault-injection-kibisis-passphrase-2026"
    integrity_passed = 0
    audit_chain_passed = 0
    zero_baseline_loss = 0
    zero_committed_loss = 0
    total_baseline_checked = 0
    total_baseline_lost = 0
    total_committed_acked = 0
    total_committed_lost = 0
    total_unacked_present = 0
    failures: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="kibisis-kill9-") as tmp:
        for t in range(trials):
            db_path = os.path.join(tmp, f"vault_{t:04d}.sqlite")
            v = kibisis.SQLiteMemoryVault(db_path, passphrase=passphrase, auto_gate=False)
            for b in range(baseline_entries):
                v.put("base", f"base_{b:04d}", f"baseline record {b} immutable content")
            v.close()

            proc = subprocess.Popen(
                [sys.executable, __file__, "--kill9-child", db_path, passphrase],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
            assert proc.stdout is not None
            ready = proc.stdout.readline().strip()
            if ready != "READY":
                proc.kill()
                proc.wait()
                raise RuntimeError(f"kill9 child failed to start on trial {t}: got {ready!r}")

            # Let the child commit a random small number of entries, then sleep a random few ms mid-write
            # and deliver SIGKILL.
            target_commits = rng.randint(1, 8)
            acked: list[str] = []
            for _ in range(target_commits):
                line = proc.stdout.readline().strip()
                if line.startswith("COMMITTED "):
                    acked.append(line.split(" ", 1)[1])
            time.sleep(rng.uniform(0.001, 0.015))
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait()
            # Drain any already-buffered COMMITTED lines emitted before SIGKILL.
            for rem in proc.stdout.read().splitlines():
                if rem.startswith("COMMITTED "):
                    acked.append(rem.split(" ", 1)[1])
            proc.stdout.close()

            opened_ok = False
            pragma_ok = False
            audit_ok = False
            base_lost = baseline_entries
            acked_lost = len(acked)
            extra_live = 0
            err_msg = None
            try:
                v2 = kibisis.SQLiteMemoryVault(db_path, passphrase=passphrase, auto_gate=False)
                opened_ok = True
                row = v2._conn.execute("PRAGMA integrity_check").fetchone()
                pragma_ok = bool(row and str(row[0]).lower() == "ok")
                audit_ok = bool(v2.verify_audit_chain())
                base_lost = 0
                for b in range(baseline_entries):
                    ent = v2.get("base", f"base_{b:04d}")
                    if ent is None or f"baseline record {b}" not in ent.content:
                        base_lost += 1
                acked_lost = 0
                for k in acked:
                    ent = v2.get("stress", k)
                    if ent is None:
                        acked_lost += 1
                all_live = v2.list_entities(category="stress", limit=10000)
                extra_live = max(0, len(all_live) - (len(acked) - acked_lost))
                v2.close()
            except Exception as exc:  # noqa: BLE001
                err_msg = f"{type(exc).__name__}: {exc}"

            if opened_ok and pragma_ok:
                integrity_passed += 1
            if audit_ok:
                audit_chain_passed += 1
            if base_lost == 0:
                zero_baseline_loss += 1
            if acked_lost == 0:
                zero_committed_loss += 1
            total_baseline_checked += baseline_entries
            total_baseline_lost += base_lost
            total_committed_acked += len(acked)
            total_committed_lost += acked_lost
            total_unacked_present += extra_live

            if not (opened_ok and pragma_ok and audit_ok and base_lost == 0 and acked_lost == 0):
                failures.append(
                    {
                        "trial": t,
                        "opened_ok": opened_ok,
                        "pragma_ok": pragma_ok,
                        "audit_ok": audit_ok,
                        "base_lost": base_lost,
                        "acked": len(acked),
                        "acked_lost": acked_lost,
                        "error": err_msg,
                    }
                )

            for ext in ("", "-wal", "-shm"):
                p = db_path + ext
                if os.path.exists(p):
                    os.unlink(p)

    integrity_fails = trials - integrity_passed
    audit_fails = trials - audit_chain_passed
    data_loss_trials = trials - min(zero_baseline_loss, zero_committed_loss)
    return {
        "trials": trials,
        "baseline_entries_per_trial": baseline_entries,
        "integrity_check_passed": integrity_passed,
        "integrity_check_rate": round(integrity_passed / trials, 6),
        "audit_chain_valid": audit_chain_passed,
        "audit_chain_rate": round(audit_chain_passed / trials, 6),
        "zero_baseline_loss_trials": zero_baseline_loss,
        "zero_committed_loss_trials": zero_committed_loss,
        "total_baseline_checked": total_baseline_checked,
        "total_baseline_lost": total_baseline_lost,
        "total_committed_acked": total_committed_acked,
        "total_committed_lost": total_committed_lost,
        "total_unacked_committed_before_kill": total_unacked_present,
        "rule_of_three_95_upper_bound_corruption_rate": rule_of_three_upper_bound(trials, integrity_fails),
        "rule_of_three_95_upper_bound_audit_fail_rate": rule_of_three_upper_bound(trials, audit_fails),
        "rule_of_three_95_upper_bound_data_loss_rate": rule_of_three_upper_bound(trials, data_loss_trials),
        "failures": failures[:5],
    }


def run_kibisis_passphrase_and_canary_trials(
    *, passphrase_trials: int = 100, canary_count: int = 100, seed: int = 20261202
) -> dict[str, Any]:
    import kibisis

    rng = random.Random(seed + 2)
    correct_pass = "correct-passphrase-alpha-9f8e7d6c!"
    canaries = [f"CANARY_{i:04d}_{secrets.token_hex(12)}" for i in range(canary_count)]

    with tempfile.TemporaryDirectory(prefix="kibisis-crypto-") as tmp:
        db_path = os.path.join(tmp, "encrypted.sqlite")
        vault = kibisis.SQLiteMemoryVault(db_path, passphrase=correct_pass, auto_gate=False)
        for i, token in enumerate(canaries):
            vault.put(
                "secrets",
                f"canary_key_{i:04d}_{token[:16]}",
                f"Sensitive mission note containing planted token {token} end.",
                metadata={"canary_tag": token},
            )
        vault.close()

        # Scan all vault files on disk (.sqlite plus any -wal / -shm sidecars).
        scanned_files = []
        raw_blob = bytearray()
        for ext in ("", "-wal", "-shm"):
            p = Path(db_path + ext)
            if p.exists():
                b = p.read_bytes()
                scanned_files.append({"name": p.name, "bytes": len(b)})
                raw_blob.extend(b)
        raw_bytes = bytes(raw_blob)
        raw_lower = raw_bytes.lower()

        canaries_found = 0
        for token in canaries:
            needles = (
                token.encode("utf-8"),
                token.encode("utf-16le"),
                base64.b64encode(token.encode("utf-8")),
            )
            if any(n in raw_bytes for n in needles) or token.lower().encode("utf-8") in raw_lower:
                canaries_found += 1

        # Wrong passphrase refusal trials.
        wrong_passes: list[str] = [
            "",
            " ",
            correct_pass[:-1],
            correct_pass + "x",
            correct_pass.upper(),
            correct_pass.replace("!", "?"),
            correct_pass[1:],
        ]
        alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!@#$%^&*()-_"
        while len(wrong_passes) < passphrase_trials:
            cand = "".join(rng.choice(alphabet) for _ in range(rng.randint(4, 40)))
            if cand != correct_pass and cand not in wrong_passes:
                wrong_passes.append(cand)
        wrong_passes = wrong_passes[:passphrase_trials]

        refused = 0
        accepted_wrong: list[str] = []
        for wp in wrong_passes:
            try:
                bad = kibisis.SQLiteMemoryVault(db_path, passphrase=wp, auto_gate=False)
                bad.list_entities(limit=1)
                bad.close()
                accepted_wrong.append(f"len={len(wp)}")
            except Exception:  # noqa: BLE001
                refused += 1

        # Positive control: correct passphrase still opens and finds all canaries.
        v_ok = kibisis.SQLiteMemoryVault(db_path, passphrase=correct_pass, auto_gate=False)
        recovered = sum(
            1
            for i, token in enumerate(canaries)
            if (ent := v_ok.get("secrets", f"canary_key_{i:04d}_{token[:16]}")) is not None and token in ent.content
        )
        v_ok.close()

    return {
        "wrong_passphrase": {
            "trials": passphrase_trials,
            "refused": refused,
            "accepted": passphrase_trials - refused,
            "refusal_rate": round(refused / passphrase_trials, 6),
            "rule_of_three_95_upper_bound_bypass_rate": rule_of_three_upper_bound(
                passphrase_trials, passphrase_trials - refused
            ),
            "accepted_samples": accepted_wrong[:5],
        },
        "canary_absence_on_disk": {
            "canaries_planted": canary_count,
            "canaries_found_plaintext": canaries_found,
            "canaries_absent": canary_count - canaries_found,
            "absence_rate": round((canary_count - canaries_found) / canary_count, 6),
            "positive_control_recovered": recovered,
            "scanned_files": scanned_files,
            "encodings_checked": ["utf-8", "utf-16le", "lowercase-utf-8", "base64"],
            "rule_of_three_95_upper_bound_leak_rate": rule_of_three_upper_bound(canary_count, canaries_found),
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--argus-trials", type=int, default=200)
    parser.add_argument("--argus-events", type=int, default=200)
    parser.add_argument("--kill-trials", type=int, default=100)
    parser.add_argument("--baseline-entries", type=int, default=25)
    parser.add_argument("--passphrase-trials", type=int, default=100)
    parser.add_argument("--canary-count", type=int, default=100)
    parser.add_argument("--seed", type=int, default=20261202)
    parser.add_argument("--out", type=Path, default=ROOT / "reports" / "fault_injection.json")
    parser.add_argument("--kill9-child", nargs=2, metavar=("DB_PATH", "PASSPHRASE"), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.kill9_child:
        _kill9_writer_child(args.kill9_child[0], args.kill9_child[1])
        return 0

    versions = _check_versions()
    started = bench_env.utc_now()
    t0 = time.perf_counter()
    argus_res = run_argus_tamper_trials(
        trials_per_class=args.argus_trials, ledger_events=args.argus_events, seed=args.seed
    )
    kill9_res = run_kibisis_kill9_trials(
        trials=args.kill_trials, baseline_entries=args.baseline_entries, seed=args.seed
    )
    crypto_res = run_kibisis_passphrase_and_canary_trials(
        passphrase_trials=args.passphrase_trials, canary_count=args.canary_count, seed=args.seed
    )
    elapsed_s = round(time.perf_counter() - t0, 3)

    report = {
        "schema": "telarch.fault_injection.v1",
        "caveat": "Synthetic workloads; real agent workloads will differ.",
        "ledger_shape": "Argus is a linear SHA-256 hash chain.",
        "started_utc": started,
        "finished_utc": bench_env.utc_now(),
        "elapsed_s": elapsed_s,
        "commit": bench_env.commit(full=True),
        "hardware": bench_env.hardware(),
        "loadavg": bench_env.loadavg(),
        "python": sys.version.split()[0],
        "versions": versions,
        "argus_tamper": argus_res,
        "kibisis_kill9": kill9_res,
        "kibisis_crypto": crypto_res,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(
        f"fault_injection: argus {argus_res['total_detected']}/{argus_res['total_trials']} detected; "
        f"kibisis kill9 integrity {kill9_res['integrity_check_passed']}/{kill9_res['trials']} "
        f"(baseline lost={kill9_res['total_baseline_lost']}, acked lost={kill9_res['total_committed_lost']}); "
        f"wrong_pass refused {crypto_res['wrong_passphrase']['refused']}/{crypto_res['wrong_passphrase']['trials']}; "
        f"canaries absent {crypto_res['canary_absence_on_disk']['canaries_absent']}/{crypto_res['canary_absence_on_disk']['canaries_planted']} "
        f"({elapsed_s}s) -> {args.out}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
