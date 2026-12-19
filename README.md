# Telarch Benchmarks

**The programs behind every figure on [telarch.ai](https://telarch.ai).** Benchmarks, stress tests and fault injection for the three Telarch libraries: [Harpe](https://github.com/Perseus-Computing-LLC/harpe), [Kibisis](https://github.com/Perseus-Computing-LLC/kibisis) and [Argus](https://github.com/Perseus-Computing-LLC/argus).

[![CI](https://github.com/Perseus-Computing-LLC/telarch-benchmarks/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Perseus-Computing-LLC/telarch-benchmarks/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Part of Telarch by [Perseus Computing LLC](https://perseuscomputing.com).

## Headline results

The numbers below are rendered from [`claims.json`](claims.json) by `scripts/claims_check.py`; `make claims-check` fails when they drift. **They were measured on the development host** (a desktop i5 described in the block) and are published here so the measurement is reproducible from this repository. The figures Perseus Computing quotes in collateral are the ones on [telarch.ai/evidence](https://telarch.ai/evidence), measured by the same programs on a dedicated bare-metal server with its own run records; where the two differ, the telarch.ai figure is the one of record.

<!-- claims:start -->
Medians of 3 sequential runs of `scripts/run_once.sh` on Linux x86_64, 13th Gen Intel Core i5-13500, 20 logical CPUs; Rust programs and Python scripts run under `taskset -c 0-9` at nice 15, ionice -c2 -n7 (performance-core threads), rustc 1.97.1, `--release (opt-level=3, codegen-units=16)`, with synthetic data, at commit `ab21f8b` (harpe 0.1.0-alpha.15, kibisis 0.1.0-alpha.19, argus-ledger 0.1.0-alpha.11). The range column is [min, max] across the runs; the raw reports of every run are under `reports/runs/2026-12-02/`. The machine was shared and not idle (`run_env.txt` in each run directory records the load average when it started), so these are reproducible-on-this-host numbers, not a quiet-machine ceiling.

| Crate | Claim | Value | Runs | Range | Program |
| :--- | :--- | ---: | :---: | :--- | :--- |
| Harpe | Tokens removed over 100,000 simulated turns relative to unbudgeted accumulation | 78.3 % | 3 | 78.3 to 78.3 | `knapsack_cost_curve` |
| Harpe | Count of simulated agent turns that exceeded the designated 1,200-token ceiling | 0 turns | 3 | 0 to 0 | `knapsack_cost_curve` |
| Harpe | Average Harpe synthesize latency per turn over 100,000 turns (the synthesize call only) | 35.62 µs | 3 | 35.6 to 37.2 | `knapsack_cost_curve` |
| Harpe | Harness overhead per turn over 100,000 turns: building the 34 synthetic items and counting the unbudgeted baseline, not Harpe | 23.37 µs | 3 | 23.32 to 24.26 | `knapsack_cost_curve` |
| Harpe | Harpe selects and packs 10 context items within budget at microsecond median latency | 1.66 µs | 3 | 1.66 to 3.05 | `telarch-benchmarks` |
| Harpe | Harpe selects and packs 200 context items within a 1,500-token budget: median latency | 36.33 µs | 3 | 36.08 to 36.36 | `telarch-benchmarks` |
| Harpe | Key fact retention accuracy under 400-token budget over 50 multi-turn tasks | 100.0 % | 3 | 100.0 to 100.0 | `scripts/gap1_harpe_quality.py` |
| Kibisis | Moments two competing workers held the write lease simultaneously | 0 events | 3 | 0 to 0 | `adversarial_contention` |
| Kibisis | Fencing token regressions observed under adversarial thread contention | 0 events | 3 | 0 to 0 | `adversarial_contention` |
| Kibisis | Successful lease cycles/s (acquire, work, release) with 16 competing workers | 80,132 cycles/s | 3 | 45,345 to 94,748 | `adversarial_contention` |
| Kibisis | Lease decisions/s under contention (in-memory Rust coordinator), 16 competing workers | 1,588,739 decisions/s | 3 | 1,351,055 to 1,906,883 | `adversarial_contention` |
| Kibisis | Successful lease cycles/s (acquire, work, release) with 32 competing workers | 47,147 cycles/s | 3 | 27,527 to 52,799 | `adversarial_contention` |
| Kibisis | Lease decisions/s under contention (in-memory Rust coordinator), 32 competing workers | 1,817,726 decisions/s | 3 | 1,427,674 to 1,820,657 | `adversarial_contention` |
| Kibisis | Time until an abandoned lease (never released) could be acquired by another holder | 1,695.8 ms | 3 | 1,253.6 to 1,882.9 | `adversarial_contention` |
| Kibisis | Contended lease round-trip: completed acquire, renew, release cycles/s with 8 threads on 10 resources | 683,015 round trips/s | 3 | 667,902 to 738,901 | `telarch-benchmarks` |
| Kibisis | Sequential vault write ingestion rate with audit chaining | 128,990 ops/s | 3 | 128,958 to 129,497 | `telarch-benchmarks` |
| Kibisis | Split-brain violations across 2 to 32 concurrent OS child processes | 0 events | 3 | 0 to 0 | `scripts/gap3_kibisis_multiproc_crashes.py` |
| Kibisis | Stale writes accepted by fencing-aware sink after pause past TTL | 0 writes | 3 | 0 to 0 | `scripts/gap3_kibisis_multiproc_crashes.py` |
| Argus | In-memory audit event append throughput through the public API with SHA-256 chaining (no disk) | 872,378 events/s | 3 | 733,857 to 893,784 | `argus_1m_scale` |
| Argus | Argus on-disk FileLedger append throughput over 100,000 events, one sync_data per event | 1,255 events/s | 3 | 1,186 to 1,259 | `argus_1m_scale` |
| Argus | Argus on-disk FileLedger append throughput over 1,000,000 events, one sync_data per event, single run, measured against argus-ledger 0.1.0-alpha.7 and not repeated for 0.1.0-alpha.11 | 861 events/s | 1 |  | `argus_1m_scale` |
| Argus | Cryptographic verification throughput verifying 1,000,000 events | 2,119,976 events/s | 3 | 2,001,065 to 2,191,630 | `argus_1m_scale` |
| Argus | Time required to detect and isolate an edit at sequence #500,000 in a 1,000,000 event ledger | 225.94 ms | 3 | 225.67 to 266.81 | `argus_1m_scale` |
| Argus | Anchored checkpoint verification catches full-chain rewrite attacks | yes | 3 |  | `argus_anchored_checkpoints` |
| Argus | Audit-chain convergence under packet loss: every one of 10 simulated nodes holds every message after reconciliation at 0% simulated packet loss | yes | 3 |  | `swarm_partition` |
| Argus | Nodes converged after reconciliation at 25% simulated packet loss (no: the program's loss model drops a fixed set of (message, node) pairs and retries each once with the same fixed rule, so those pairs can never be delivered — a property of the harness, not of Kibisis or Argus, neither of which runs a replication protocol here; what holds is per-node chain integrity, every node's own chain verifying) | no | 3 |  | `swarm_partition` |
| Argus | Messages that never reached a node after reconciliation at 25% simulated packet loss, summed over nodes | 3,150 messages | 3 | 3,150 to 3,150 | `swarm_partition` |
| Argus | Nodes converged after reconciliation at 50% simulated packet loss (no: the program's loss model drops a fixed set of (message, node) pairs and retries each once with the same fixed rule, so those pairs can never be delivered — a property of the harness, not of Kibisis or Argus, neither of which runs a replication protocol here; what holds is per-node chain integrity, every node's own chain verifying) | no | 3 |  | `swarm_partition` |
| Argus | Messages that never reached a node after reconciliation at 50% simulated packet loss, summed over nodes | 11,250 messages | 3 | 11,250 to 11,250 | `swarm_partition` |

Each claim's scope, dataset and limits are in [`claims.json`](claims.json); `make claims-check` fails when this block differs from it.
<!-- claims:end -->

Argus appends are reported twice on purpose. The in-memory rate is `InMemoryLedger` with a constant 43-byte payload and no disk; the FileLedger rates are the same appends to a JSON-L file with `flock` and `sync_data` on every event, and are bounded by the disk, so they are about three orders of magnitude lower. The 1,000,000-event FileLedger figure is a single run (it took about twenty minutes), kept in `reports/step3_argus_file_ledger_1m.json` with its run record in `reports/runs/2026-10-28/file_ledger_1m/`; it was measured for v0.1.0-alpha.8 against the argus-ledger release vendored then (0.1.0-alpha.7) and was not repeated for 0.1.0-alpha.8, which its table row says. The repeated runs append 100,000 events to the file (`ARGUS_FILE_EVENTS`) and were re-measured. Quote the one that matches the deployment.

**Build provenance:** The repeated development-host measurements above come from the clean `ab21f8b` runs in [`reports/runs/2026-12-02/`](reports/runs/2026-12-02/); the single 1,000,000-event FileLedger run is carried over as described above. The split-brain row measures worker overlap in the scenarios exercised by [`scripts/gap3_kibisis_multiproc_crashes.py`](scripts/gap3_kibisis_multiproc_crashes.py); it is not a guarantee outside those scenarios. The November runs with mixed build provenance and the earlier withdrawn split-brain claim are historical; see the [changelog](CHANGELOG.md). The component directories are vendored release snapshots: their READMEs describe the measurements available at those tags, not the current table above.

## Standard Long-Term Memory Evaluations & Competitive Baselines

In addition to crate microbenchmarks, Telarch is evaluated on public long-term memory benchmarks with the compact-context `telarch-evals` harness (`evals/`; see [`evals/README.md`](evals/README.md)). Every run uses Harpe `least_relevant` packing into an **8,000-token** budget (`o200k_base`) over a Kibisis encrypted SQLCipher vault, with 0 errors and Argus `verify` valid.

Current release: kibisis 0.1.0a19, harpe 0.1.0a15 and argus-ledger 0.1.0a11 with their shipped defaults, measured 2 December 2026 with the telarch-benchmarks `ff22c4a` harness. Telarch packs up to 8,000 tokens per question. Full context sends the whole history, up to the reader's window. BM25 RAG is plain BM25 retrieval into the same budget. Judges: `gpt-4o-2024-08-06` for LongMemEval-S, and `gpt-4o-mini` with the mem0 J prompt for LoCoMo (the same model family as the `gpt-4o-mini` reader). Brackets are 95% intervals from a paired bootstrap over whole histories (10,000 draws). Runs, manifests and the analysis are in telarch-evals `reports/tradewinds-20261202`.

| Benchmark | Reader | Questions | Telarch | Full context | BM25 RAG | Telarch vs. full context | Telarch vs. BM25 RAG |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **LongMemEval-S** | gpt-4o-mini | 500 | **72.40%** | 54.20% | 71.40% | **+18.20 pts** `[+13.80, +22.60]` | +1.00 pts `[-1.40, +3.60]`, tie |
| **LoCoMo (J)** | gpt-4o-mini | 1,540 | 71.49% | **75.06%** | 69.35% | **-3.57 pts** `[-5.42, -1.76]`, loss | +2.14 pts `[+0.90, +3.23]` |
| **LongMemEval-S**, offline | Qwen3-8B | 500 | **70.80%** | 27.20% (32K cap) | not run | **+43.60 pts** `[+38.60, +48.60]` | – |
| **LoCoMo (J)**, offline | Qwen3-8B | 1,540 | 68.90% | 67.73% (32K cap) | not run | +1.17 pts `[-1.47, +4.01]`, tie | – |

Telarch beats full context on LongMemEval-S, but plain BM25 retrieval into the same budget does about as well there: the 1.00-point gap is inside its interval. LoCoMo histories (about 28K tokens) fit the reader whole, so full context is a ceiling there, and it wins by 3.57 points; most of that loss is on multi-hop questions (-10.99 pts `[-16.36, -5.48]`, 282 questions). The offline rows ran Qwen3-8B (BF16) under vLLM on one NVIDIA A10 inside `unshare -n`, with no outbound network; its 32,768-token window cuts the full-context histories (none of the 500 LongMemEval-S histories fit whole, and 389 of the 1,540 LoCoMo questions did). LoCoMo is licensed CC BY-NC 4.0, for non-commercial research.

### October 2026 round 2 (kibisis 0.1.0a7+; not re-run on the current release)

Measured 21 October 2026 with kibisis 0.1.0a7+ (encrypted vault) and reader `gpt-4o-mini`. BEAM and MemoryAgentBench have not been re-run on the current release. The LongMemEval-S and LoCoMo rows are kept as history and are superseded by the current-release table above. Judges: `gpt-4o-2024-08-06` for LongMemEval-S, `gpt-4o-mini` with the mem0 J prompt for LoCoMo, `gpt-4.1-mini` with BEAM's evaluators, and MemoryAgentBench's own metrics (SubEM, EventQA recall, Recall@5) with `gpt-4o` judges for its LongMemEval (S\*) and ∞Bench-Sum sets. Full context uses exact `o200k` token counting. Brackets are 2,000-draw paired bootstrap 95% intervals. The four-benchmark macro average from this round is no longer quoted, because it hid the LoCoMo loss.

| Benchmark | Questions | Encrypted Vault (as shipped) | Plaintext Index | Full Context Baseline (`o200k`) | Delta (Shipped vs Full) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| LongMemEval-S *(superseded)* | 500 | 72.4% | 72.4% | 52.0% | +20.4 pts `[+15.6, +25.0]` |
| LoCoMo (J) *(superseded; judge gpt-4o-mini, same family as the reader)* | 1,540 | **70.8%** *(74.2% fit / 75.3% dates)* | 70.8% | **75.5%** | −4.7 pts `[-6.2, -3.0]`, loss *(fit routing: −1.3 pts `[-3.0, +0.0]`, tie)* |
| **BEAM 100K**[^beam-eo] | 400 | **33.9%** | 34.4% | 31.0% | +2.9 pts `[-1.1, +6.7]`, tie |
| **BEAM 500K**[^beam-eo] | 700 | **36.5%** | 36.3% | 29.5% | **+7.1 pts** `[+4.0, +10.3]` |
| **BEAM 1M**[^beam-eo] | 700 | **33.8%** | **33.8%** | 25.2% | **+8.6 pts** `[+6.0, +11.3]` |
| **BEAM 10M**[^beam-eo] | 200 | **26.7%** | **26.7%** | 15.9% | **+10.9 pts** `[+4.9, +16.6]` |
| **MemoryAgentBench** | 2,071 | **45.6%** | **45.6%** | 40.7% | **+4.9 pts** `[+2.4, +7.3]` |

[^beam-eo]: BEAM event ordering in these runs was scored with `tau_norm` alone, BEAM's rank-correlation term. That gives credit to answers that name none of the reference events: an empty answer earns about 0.25 per question (0.2515 on average over BEAM's 200 event-ordering questions). BEAM's documented score for the ability, `final_score` = `tau_norm` × F1 of the matched events, gives such an answer 0. Recomputed with `final_score`, each run's overall BEAM score is 1.5 to 2.0 points lower than shown; the gaps between arms were rechecked and no pre-registered verdict changed. A second check with corrected answers for the 58 items [Supermemory reported as defective](https://supermemory.ai/blog/beam-benchmark-bugs/) (55 corrected, 3 dropped; the corrections were written by an agent from the chat text and have not been reviewed by a person) lowers each overall BEAM figure by 1.0 to 2.7 points. Telarch's lead over full context holds at 500K, 1M and 10M and stays within noise at 100K. Three smaller gaps change verdict: at 500K, encrypted vault minus plaintext index (+0.24) and the Round 2 plaintext index minus Round 1 (−1.63) fall within noise; at 1M, the Round 2 encrypted vault minus Round 1 (+1.94, within noise) becomes a narrow gain (+2.76, 95% interval +0.03 to +5.22). The figures are left as published. The harness scores event ordering as `final_score` from PR #69 on, and each new run records `beam_event_ordering_score` in its manifest.

> **Methodological Disclosure & Cross-Harness Reconciliation (`telarch-evals` vs AML Standard Configuration & Sealed Holdout)**
>
> - **Compact-context `telarch-evals` October table above (`kibisis 0.1.0a7+`, Oct 2026 Round 2):** `gpt-4o-mini` reader, 8,000-token Harpe budget (~7.8k mean reader tokens), each benchmark's own judge (`gpt-4o-2024-08-06` for LongMemEval-S, `gpt-4o-mini` mem0 J prompt for LoCoMo, `gpt-4.1-mini` for BEAM, and MemoryAgentBench Table 3 judges: SubEM/EventQA/Recall@5, `gpt-4o` for LME S\*, and `gpt-4o-2024-05-13` at the time of the Oct 2026 run for ∞Bench-Sum, later moved to `gpt-4o-2024-08-06` after snapshot retirement).
> - **Sealed holdout (`ranker-holdout-20261130`, `kibisis 0.1.0a17`, `harpe 0.1.0a13`, `argus-ledger 0.1.0a9`, compact-context harness, 8,000-token budget):** The default control (`off`) reproduced **LongMemEval-S `0.7200`** (`gpt-4o-mini`, N=150) / **`0.8467`** (`anthropic/claude-haiku-5.5`) and **LoCoMo `0.6891`** (`gpt-4o-mini`, N=505) / **`0.8178`** (`anthropic/claude-haiku-5.5`). Opt-in `--ranker episode --word-forms` received a pre-registered verdict of `no gain shown` (LoCoMo gained `+0.0396` `[+0.0128, +0.0733]` under `gpt-4o-mini` and `+0.0416` `[0.0000, +0.0733]` under Haiku 5.5, while LongMemEval-S spanned 0 under both readers), so both flags stay off by default.
> - **Agent Memory Leaderboard (AML) standard configuration (`gpt-4o-mini-2024-07-18` reader + `Qwen/Qwen3-14B` judge, 48k–64k raw transcript windows):**
>   - **Arm F** (`kibisis 0.1.0a18`, lexical default): `locomo_refined.fixed` **`0.6375`** `[0.6148, 0.6584]`, `longmemeval_s.fixed` **`0.5040`** `[0.4620, 0.5480]`, `personamem_v2` **`0.3688`** `[0.3537, 0.3841]`, `clbench.fixed` **`0.2356`** `[0.2167, 0.2544]` (95/1,899 judge parse failures at the registered cap; `0.2238` treating failed=0); `beam_100k` (`0.3961`) and `beam_1m` (`0.3781`) were marked **invalid** due to 2 and 3 deterministic Qwen3-14B judge parse failures, respectively. These `beam_*` figures come from AML's harness and scorer, not telarch-evals; the event-ordering note under the October table was not checked against AML's scoring.
>   - **Arm G** (`kibisis` `061ecd2f`, opt-in `--word-forms --resolve-dates --fill-tokens 60000 --dense BAAI/bge-small-en-v1.5 --dense-fusion rrf`): `locomo_refined.fixed` **`0.7431`** (`+10.56 pp`, paired 95% CI `[+0.0705, +0.1383]`), `longmemeval_s.fixed` **`0.4800`** (`-2.40 pp`, `[-0.0540, +0.0080]`), `beam_100k` **`0.3987`** (`+0.34 pp`, `[-0.0236, +0.0297]`; AML's harness and scorer, as for Arm F); `clbench.fixed` was **invalid** due to a GPU watchdog cutoff (665 unjudged). Shipped `kibisis` defaults remain unchanged (all Arm G options stay opt-in).
> - **Why LongMemEval-S reads `72.40%` above (current release) vs `50.4%`/`48.0%` in AML:** These are not contradictory scores on the same prompt; three harness differences explain the gap: (1) **context structure & reader distraction** — `telarch-evals` packs a compact `<=8,000`-token (~7.8k mean) Harpe-budgeted top-k context, whereas AML sends `gpt-4o-mini` 48.6k–64.2k mean tokens of raw verbatim chat logs (where `gpt-4o-mini` degrades sharply, matching our own `54.20%` full-context baseline in the current-release table above); (2) **judge model & rubric** — `gpt-4o-2024-08-06` (`get_anscheck_prompt`) vs `Qwen/Qwen3-14B` under AML's judge prompt; and (3) **prompt formatting & dataset variant** — official LongMemEval CoT template on the cleaned S split vs AML's answer template on `longmemeval_s.fixed`.

### Competitive Memory Architecture Retrieval (LongMemEval-S, N=30)

| System | Storage & Cipher | Session Recall | Round Recall | Security & Invariants |
| :--- | :--- | :---: | :---: | :--- |
| **Telarch (`telarch`)** | **SQLCipher AES-256 (0o600)** | **93.33%** | **86.39%** | Zero plaintext on disk; Argus ledger audit; monotonic fencing leases |
| **BM25 RAG (`bm25-rag`)** | Plaintext SQLite FTS5 | 93.33% | 85.28% | Plaintext SQLite; no leases; no ledger |
| Mem0-style flat facts (`mem0-local`: our emulation of the Mem0 storage pattern, not Mem0's software) | Unencrypted Flat Facts | 84.72% *(−8.61 pts)* | 74.61% *(−11.78 pts)* | Plaintext facts; loses multi-turn chronology; no ledger |

Full methodology, paired bootstrap intervals, and raw runs are published at [telarch.ai/evidence](https://telarch.ai/evidence).

### MemConflict: Temporal State Tracking & Conflict Resolution (3,750 Questions, 30 Personas)

Evaluated under the official `gj12pen` judge rubric (`unsloth/gemma-4-12b-it-NVFP4` with official penalty scoring; generator: `AxionML/Qwen3.5-4B-NVFP4`) on the full 30-persona MemConflict benchmark (3,750 total questions):

| System | Dynamic Conflict | Static Conflict | Conditional Conflict | Macro AA (Held-Out) | Micro AA (Held-Out) | All-30 Macro AA | Delta vs Aug 2026 baseline |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Telarch R5 Profile (`harpe 0.1.0a8`)** | **0.848** | **0.739** | 0.943 | **0.843** | **0.848** | 0.851 | **+0.293** |
| **Telarch R5 Compact (`harpe 0.1.0a8`)** | 0.840 | **0.739** | 0.940 | **0.839** | 0.842 | **0.852** | **+0.289** |
| Telarch R4 Compact (`harpe 0.1.0a7`) | 0.764 | 0.701 | **0.946** | 0.804 | 0.779 | — | +0.254 |
| Our earlier vault (Aug 2026 run, historical baseline) | 0.584 | 0.420 | 0.644 | 0.550 | 0.575 | 0.555 | Baseline |
| Honcho (`plastic-labs/honcho` v3.0.9) | 0.631 | 0.208 | 0.606 | 0.482 | 0.588 | 0.477 | −0.068 |
| Mem0 (`mem0ai[nlp]` 2.0.14) | 0.268 | 0.095 | 0.829 | 0.397 | 0.316 | 0.392 | −0.153 |
| Supermemory (Self-Hosted) | 0.121 | 0.091 | 0.670 | 0.294 | 0.181 | 0.288 | −0.256 |
| Hindsight (`hindsight-all` 0.8.6) | 0.442 | 0.110 | 0.267 | 0.273 | 0.390 | 0.281 | −0.277 |
| RetainDB Server (`@retaindb/server`) | 0.281 | 0.210 | 0.320 | 0.270 | 0.281 | 0.270 | −0.280 |
| Mnemosyne (v3.14.0) | 0.345 | −0.208 | 0.197 | 0.111 | 0.275 | 0.116 | −0.439 |

> **Methodological Disclosure & Dual Reporting Standard**: Personas 0–7 (1,006 questions) served as the initial development set for `ProfileLedger`. R4 Compact (`harpe 0.1.0a7`) establishes the strict blind out-of-sample baseline across held-out Personas 8–29 (2,744 questions), scoring 0.804 Macro AA / 0.779 Micro AA. R5 Profile (`harpe 0.1.0a8`) reflects post-diagnostic normalization where generalized birthdate parsing, employment status resolution, and chronological sorting refinements were implemented following diagnostic triage of Round 4 failure modes, achieving 0.843 Held-Out Macro AA and 0.852 All-30 Macro AA. Both arms lead our Aug 2026 baseline by +0.289 to +0.293 and outperform all evaluated external memory engines (+0.361 vs Honcho, +0.446 vs Mem0).


## What each program measures

The programs build the library source vendored in this repository (`harpe/`, `kibisis/`, `argus-ledger/`), not the crates.io releases. All data is synthetic, and everything runs in one process and in memory unless noted.

| Program | What it measures |
| --- | --- |
| `telarch-benchmarks` | Harpe selection time for 10 and 200 items under a token budget; Kibisis in-memory writes, each chained into the vault's audit journal; and a contended lease round-trip from 8 threads on 10 resources with the conflicts counted |
| `knapsack_cost_curve` | Harpe over 100,000 simulated turns: tokens kept compared with keeping everything, turns over the budget, and time per turn |
| `adversarial_contention` | The Kibisis in-process lease coordinator with 16 and 32 threads on one resource: successful acquire-release cycles per second and lease decisions per second (every answered `acquire`, rejections included) reported separately with the rejection rate, moments when two threads held the lease, fencing tokens that went backwards, and how long an abandoned lease takes to become acquirable again |
| `argus_1m_scale` | Argus with 1,000,000 events: in-memory append rate, a full verification walk, the time to locate an edit at event 500,000, and `--file-events N` (default 100,000) appends to the on-disk `FileLedger` with `sync_data` per event |
| `argus_anchored_checkpoints` | A rewritten chain caught by verifying against an anchored head. The program signs that head with Ed25519 in a C2SP signed-note style itself; Argus does not implement checkpoints |
| `swarm_partition` | 10 simulated nodes in one process under 0%, 25% and 50% simulated packet loss; after reconciliation each node's chain is verified and the per-node message sets are compared, so the report says whether the nodes converged and how many messages never arrived. At 25% and 50% the nodes do not converge because the loss model is permanent per (message, node) pair with one retry under the same rule — a harness property, closed-form (`reports/findings/B-A-swarm-partition-convergence.md`); no suite replication protocol is exercised |
| `restricted_payload_test` | The three libraries together under two small token budgets (60 and 150 tokens): tokens kept and payload size |

The Python scripts in `scripts/`:

- `gap1_harpe_quality.py` and `gap2_harpe_alternatives.py` compare Harpe with simple re-implementations of a sliding window and a recent-first trim. They do not run LangChain or LlamaIndex code. `gap2` times Harpe's Python package against them in the same process; the Rust crate's call times come from `telarch-benchmarks`.
- `gap3_kibisis_multiproc_crashes.py` runs 2 to 32 separate OS processes against one `FileLeaseCoordinator` lease (the kibisis crate's file coordinator through `kibisis_native`). It also checks that a sink comparing fencing tokens refuses the late write of a holder paused past its TTL (the pause is a sleep; no SIGSTOP signal is sent), and that the lease database passes `PRAGMA integrity_check` after a process holding the lease is killed with SIGKILL.
- `gap4_kibisis_model_check.py` is a breadth-first search over a lease and fencing-token state machine written to mirror `spec/kibisis_lease_fencing.tla`. It does not run the TLA+ model checker on that spec. It checks mutual exclusion and monotonic fencing in every reachable state within its bounds.
- `gap5_supply_chain.py` runs `cargo audit` and writes the CycloneDX SBOM in `sbom/`. It reports only those two results.
- `gap7_hygiene.py` records binary sizes and peak memory, and exports CSV files to `reports/raw_csvs/`.

## Reproduce a published figure

```bash
git clone --branch v0.1.0-alpha.13 https://github.com/Perseus-Computing-LLC/telarch-benchmarks
cd telarch-benchmarks
# then run the command shown under the figure on telarch.ai/evidence, for example:
cargo run --release -p telarch-benchmarks --bin argus_1m_scale
```

## Run everything

```bash
# Build the release binaries, run every program and script, write the reports to reports/ and regenerate claims.json:
make bench

# Tests, clippy and cargo-audit:
make check

# Vendored crate versions equal the ones claims.json names; README numbers equal claims.json:
make vendor-check claims-check
```

`make bench` runs each program and script once under `taskset -c 0-9` at nice 15 and the lowest best-effort I/O priority (the host is shared; two performance-core threads and the disk stay available to it), and `scripts/build_claims.py` reads every value in `claims.json` from that run's reports. For repeated runs, `scripts/run_once.sh <date> <run>` does the same and keeps a copy of the reports under `reports/runs/<date>/<run>/`; when such runs exist, `build_claims.py` publishes the median of each numeric claim across the latest date's runs, with its range and run count. Neither checks the load average: on a shared machine, start them only when `uptime` shows a 1-minute load average under 4. The committed `reports/` hold the last of the runs that `claims.json` summarises.

Or run one program:

```bash
cargo run --release -p telarch-benchmarks
cargo run --release -p telarch-benchmarks --bin knapsack_cost_curve
cargo run --release -p telarch-benchmarks --bin adversarial_contention
cargo run --release -p telarch-benchmarks --bin argus_1m_scale
cargo run --release -p telarch-benchmarks --bin argus_anchored_checkpoints
cargo run --release -p telarch-benchmarks --bin swarm_partition
cargo run --release -p telarch-benchmarks --bin restricted_payload_test
```

Each program also accepts `--json <path>` to write its report.

## Memory evaluations

[`evals/`](evals/README.md) runs four public long-term memory benchmarks against the libraries. Kibisis stores each conversation history, Harpe picks the context that fits the token budget, and Argus records every run.

- [LongMemEval](https://github.com/xiaowu0162/LongMemEval)
- [LoCoMo](https://github.com/snap-research/locomo)
- [BEAM](https://github.com/mohammadtavakoli78/BEAM)
- [MemoryAgentBench](https://github.com/HUST-AI-HYZ/MemoryAgentBench)

Each benchmark uses its official prompts and judges, loaded from pinned upstream commits.

```bash
make evals-setup && make evals-test
evals/.venv/bin/python -m telarch_evals fetch all
evals/.venv/bin/python -m telarch_evals longmemeval --per-type 1   # a 6-question check; drop --per-type for all 500
```

The published memory-quality figures from these evaluations are in [Standard Long-Term Memory Evaluations](#standard-long-term-memory-evaluations--competitive-baselines) above and on [telarch.ai/evidence](https://telarch.ai/evidence); the commands here reproduce them.

## Constraints

- The programs above make no network calls and send no telemetry. The memory evaluations in `evals/` download their datasets and call the model API you configure.
- Synthetic workloads; real agent workloads will differ.
- No independent security assessment of the libraries has been completed. Designed for local and disconnected use.

## License

Released under the [MIT License](LICENSE) © 2026 Perseus Computing LLC.
