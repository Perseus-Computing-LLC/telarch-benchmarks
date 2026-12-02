#!/usr/bin/env python3
"""Small-footprint benchmark for Telarch libraries (designed for 2-vCPU ARM / edge hosts, offline).

Measures each library in an isolated fresh subprocess so peak resident set size (VmHWM / ru_maxrss)
is uncontaminated by the other libraries:
  - Kibisis (encrypted SQLCipher + AES-256-GCM): put and search p50/p95 at 10K and 100K entries,
    disk size, and peak RAM.
  - Harpe (ContextBudgetEngine.synthesize): latency per turn (p50/p95/mean µs) and peak RAM.
  - Argus (AppendOnlyLedger on disk): append rate (events/s), verify_chain rate (events/s),
    and peak RAM.

Follows `make bench` / bench_env.py conventions: records hardware, commit, crate versions, loadavg,
runs an odd number of iterations (default 3) and reports median + [min, max] across runs.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import resource
import statistics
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


def peak_rss_mb() -> float:
    """Process peak RSS in MiB: prefers Linux /proc/self/status VmHWM, falls back to ru_maxrss."""
    try:
        with open("/proc/self/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmHWM:"):
                    kb = int(line.split()[1])
                    return round(kb / 1024.0, 3)
    except (OSError, ValueError, IndexError):
        pass
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # On Linux ru_maxrss is KiB; on macOS it is bytes.
    div = 1024.0 * 1024.0 if sys.platform == "darwin" else 1024.0
    return round(rss / div, 3)


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, math.ceil(p * len(s)) - 1))
    return round(s[idx], 4)


def _check_versions() -> dict[str, Any]:
    import argus_ledger
    import harpe
    import kibisis

    vendored = bench_env.crate_versions()
    installed = {
        "argus-ledger": getattr(argus_ledger, "__version__", None),
        "harpe": getattr(harpe, "__version__", None),
        "kibisis": getattr(kibisis, "__version__", None),
    }
    for name, inst in installed.items():
        expected = bench_env.pep440(vendored[name])
        if inst != expected:
            raise SystemExit(f"{name} {inst} does not match vendored {vendored[name]} ({expected})")
    return {"vendored": vendored, "installed": installed}


def _worker_kibisis(size: int, probes: int) -> dict[str, Any]:
    import kibisis

    topics = [f"topic_{i:03d}" for i in range(200)]
    tags = [f"sector_{i:02d}" for i in range(50)]
    with tempfile.TemporaryDirectory(prefix=f"kibisis-fp-{size}-") as tmp:
        db_path = os.path.join(tmp, "vault.sqlite")
        vault = kibisis.SQLiteMemoryVault(
            db_path,
            passphrase="footprint-bench-passphrase-2026",
            auto_gate=False,
        )
        t_load0 = time.perf_counter()
        chunk_size = 1000
        for start in range(0, size, chunk_size):
            end = min(size, start + chunk_size)
            batch = [
                {
                    "category": "mission",
                    "key": f"entry_{i:06d}",
                    "content": (
                        f"Record {i} covering {topics[i % len(topics)]} and {tags[i % len(tags)]} "
                        f"with operational status code {i % 13} and summary payload text."
                    ),
                }
                for i in range(start, end)
            ]
            vault.put_batch(batch)
        load_s = round(time.perf_counter() - t_load0, 4)

        put_ms: list[float] = []
        for i in range(probes):
            t0 = time.perf_counter()
            vault.put(
                "mission",
                f"probe_{i:04d}",
                f"Probe record {i} covering {topics[i % len(topics)]} and {tags[i % len(tags)]} operational update.",
            )
            put_ms.append((time.perf_counter() - t0) * 1000.0)

        search_ms: list[float] = []
        hit_counts: list[int] = []
        for i in range(probes):
            q = f"{topics[i % len(topics)]} {tags[i % len(tags)]}"
            t0 = time.perf_counter()
            hits = vault.search(q, limit=10, include_unverified=True)
            search_ms.append((time.perf_counter() - t0) * 1000.0)
            hit_counts.append(len(hits))

        vault.close()
        disk_bytes = sum(
            os.path.getsize(db_path + ext)
            for ext in ("", "-wal", "-shm")
            if os.path.exists(db_path + ext)
        )
    return {
        "entries": size,
        "probes": probes,
        "encrypted": True,
        "bulk_load_s": load_s,
        "bulk_load_entries_per_s": round(size / load_s, 2) if load_s > 0 else 0.0,
        "put_ms_p50": percentile(put_ms, 0.50),
        "put_ms_p95": percentile(put_ms, 0.95),
        "put_ms_mean": round(statistics.fmean(put_ms), 4),
        "search_ms_p50": percentile(search_ms, 0.50),
        "search_ms_p95": percentile(search_ms, 0.95),
        "search_ms_mean": round(statistics.fmean(search_ms), 4),
        "search_mean_hits": round(statistics.fmean(hit_counts), 2),
        "disk_bytes": disk_bytes,
        "disk_mb": round(disk_bytes / (1024.0 * 1024.0), 3),
        "peak_rss_mb": peak_rss_mb(),
    }


def _worker_harpe(turns: int, items_per_turn: int) -> dict[str, Any]:
    import harpe

    engine = harpe.ContextBudgetEngine(token_counter=harpe.HeuristicTokenCounter())
    budget = harpe.TokenBudget(total_budget=8000, reserved_completion=1024)
    # Build deterministic synthetic turn items once; synthesize per turn.
    items = [
        harpe.ContextItem(
            id=f"item_{i:03d}",
            role="context",
            content=(
                f"Session turn {i}: operator reported sensor readings and logistics status for "
                f"corridor {i % 19} with reference timestamp 2026-12-01T{i % 24:02d}:00:00Z. " * 3
            ),
            priority=(i * 17) % 100,
            metadata={"relevance": round(((i * 31) % 100) / 100.0, 2)},
        )
        for i in range(items_per_turn)
    ]
    # Warm up
    for _ in range(10):
        engine.synthesize(items, budget, policy=harpe.PrunePolicy.LEAST_RELEVANT)

    turn_us: list[float] = []
    included_counts: list[int] = []
    overruns = 0
    for _ in range(turns):
        t0 = time.perf_counter()
        rep = engine.synthesize(items, budget, policy=harpe.PrunePolicy.LEAST_RELEVANT)
        turn_us.append((time.perf_counter() - t0) * 1e6)
        included_counts.append(len(rep.included_items))
        if rep.over_budget or rep.consumed_tokens > budget.total_budget - budget.reserved_completion:
            overruns += 1

    return {
        "turns": turns,
        "items_per_turn": items_per_turn,
        "budget_tokens": budget.total_budget,
        "reserved_completion": budget.reserved_completion,
        "policy": "least_relevant",
        "counter": "HeuristicTokenCounter",
        "turn_us_p50": percentile(turn_us, 0.50),
        "turn_us_p95": percentile(turn_us, 0.95),
        "turn_us_mean": round(statistics.fmean(turn_us), 3),
        "mean_included_items": round(statistics.fmean(included_counts), 2),
        "budget_overruns": overruns,
        "peak_rss_mb": peak_rss_mb(),
    }


def _worker_argus(events: int) -> dict[str, Any]:
    from argus_ledger import AppendOnlyLedger

    with tempfile.TemporaryDirectory(prefix="argus-fp-") as tmp:
        path = os.path.join(tmp, "ledger.jsonl")
        ledger = AppendOnlyLedger(path)
        t0 = time.perf_counter()
        for i in range(events):
            ledger.append("agent.turn", "footprint-bench", {"turn": i, "tokens": 120 + (i % 64)})
        append_s = time.perf_counter() - t0

        t1 = time.perf_counter()
        report = ledger.verify_chain()
        verify_s = time.perf_counter() - t1
        if not report.valid or report.total_events != events:
            raise RuntimeError(f"Argus verify failed: {report}")
        disk_bytes = os.path.getsize(path)

    return {
        "events": events,
        "ledger_shape": "Argus is a linear SHA-256 hash chain.",
        "append_s": round(append_s, 4),
        "append_events_per_s": round(events / append_s, 2) if append_s > 0 else 0.0,
        "append_us_per_event": round((append_s * 1e6) / events, 3),
        "verify_s": round(verify_s, 4),
        "verify_events_per_s": round(events / verify_s, 2) if verify_s > 0 else 0.0,
        "verify_us_per_event": round((verify_s * 1e6) / events, 3),
        "disk_bytes": disk_bytes,
        "disk_mb": round(disk_bytes / (1024.0 * 1024.0), 3),
        "peak_rss_mb": peak_rss_mb(),
    }


def _run_isolated(task: str, *extra: str) -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, __file__, "--worker-task", task, *extra],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def _wait_idle(max_load1: float, pause_s: float = 10.0, max_wait_s: float = 300.0) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    deadline = time.monotonic() + max_wait_s
    consecutive = 0
    while True:
        la = bench_env.loadavg()
        checks.append(la)
        load1 = la.get("load1_x100", 0) / 100.0
        if load1 <= max_load1:
            consecutive += 1
            if consecutive >= 2:
                return checks
        else:
            consecutive = 0
        if time.monotonic() >= deadline:
            raise SystemExit(f"host did not become idle (load1 <= {max_load1}) within {max_wait_s}s; last={la}")
        time.sleep(pause_s)


def _aggregate(run_list: list[dict[str, Any]], keys: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k in keys:
        vals = [r[k] for r in run_list]
        out[k] = {
            "median": round(statistics.median(vals), 4),
            "min": round(min(vals), 4),
            "max": round(max(vals), 4),
            "runs": vals,
        }
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=3, help="number of full runs (odd recommended, default 3)")
    parser.add_argument("--kibisis-sizes", default="10000,100000", help="comma-separated entry counts")
    parser.add_argument("--probes", type=int, default=200, help="put & search probes per Kibisis size")
    parser.add_argument("--harpe-turns", type=int, default=1000)
    parser.add_argument("--harpe-items", type=int, default=100)
    parser.add_argument("--argus-events", type=int, default=10000)
    parser.add_argument("--wait-idle", type=float, default=None, help="wait for two load1 checks <= this threshold")
    parser.add_argument("--out", type=Path, default=ROOT / "reports" / "footprint_bench.json")
    parser.add_argument("--worker-task", nargs="+", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.worker_task:
        task = args.worker_task[0]
        if task == "kibisis":
            res = _worker_kibisis(int(args.worker_task[1]), int(args.worker_task[2]))
        elif task == "harpe":
            res = _worker_harpe(int(args.worker_task[1]), int(args.worker_task[2]))
        elif task == "argus":
            res = _worker_argus(int(args.worker_task[1]))
        else:
            raise SystemExit(f"unknown worker task {task!r}")
        print(json.dumps(res))
        return 0

    versions = _check_versions()
    sizes = [int(s.strip()) for s in args.kibisis_sizes.split(",") if s.strip()]
    idle_checks = _wait_idle(args.wait_idle) if args.wait_idle is not None else []
    started = bench_env.utc_now()
    t0 = time.perf_counter()

    runs: list[dict[str, Any]] = []
    for r_idx in range(args.runs):
        run_load = bench_env.loadavg()
        kib_runs = {str(sz): _run_isolated("kibisis", str(sz), str(args.probes)) for sz in sizes}
        harpe_run = _run_isolated("harpe", str(args.harpe_turns), str(args.harpe_items))
        argus_run = _run_isolated("argus", str(args.argus_events))
        runs.append(
            {
                "run": r_idx + 1,
                "loadavg": run_load,
                "kibisis": kib_runs,
                "harpe": harpe_run,
                "argus": argus_run,
            }
        )

    elapsed_s = round(time.perf_counter() - t0, 3)
    summary: dict[str, Any] = {
        "kibisis": {
            str(sz): _aggregate(
                [r["kibisis"][str(sz)] for r in runs],
                [
                    "put_ms_p50",
                    "put_ms_p95",
                    "search_ms_p50",
                    "search_ms_p95",
                    "bulk_load_entries_per_s",
                    "disk_mb",
                    "peak_rss_mb",
                ],
            )
            for sz in sizes
        },
        "harpe": _aggregate(
            [r["harpe"] for r in runs],
            ["turn_us_p50", "turn_us_p95", "turn_us_mean", "peak_rss_mb"],
        ),
        "argus": _aggregate(
            [r["argus"] for r in runs],
            ["append_events_per_s", "append_us_per_event", "verify_events_per_s", "verify_us_per_event", "peak_rss_mb"],
        ),
    }

    report = {
        "schema": "telarch.footprint_bench.v1",
        "caveat": "Synthetic workloads; real agent workloads will differ.",
        "ledger_shape": "Argus is a linear SHA-256 hash chain.",
        "rule": "value = median across runs; range = [min, max] across runs; each library runs in an isolated subprocess for peak RSS",
        "started_utc": started,
        "finished_utc": bench_env.utc_now(),
        "elapsed_s": elapsed_s,
        "commit": bench_env.commit(full=True),
        "hardware": bench_env.hardware(),
        "idle_checks": idle_checks,
        "python": sys.version.split()[0],
        "versions": versions,
        "config": {
            "runs": args.runs,
            "kibisis_sizes": sizes,
            "probes": args.probes,
            "harpe_turns": args.harpe_turns,
            "harpe_items": args.harpe_items,
            "argus_events": args.argus_events,
        },
        "summary": summary,
        "runs": runs,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"footprint_bench: {args.runs} runs finished in {elapsed_s}s -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
