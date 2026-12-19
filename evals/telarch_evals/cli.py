"""telarch-evals: long-term memory benchmarks for the Telarch libraries.

LongMemEval, LoCoMo, BEAM and MemoryAgentBench.

  telarch-evals fetch {longmemeval,locomo,beam,memoryagentbench,all}   download and hash-check the inputs
  telarch-evals longmemeval|locomo|beam|memoryagentbench [options]     run a benchmark
  telarch-evals summarize RUN_DIR                     recompute a run's summary from its rows
  telarch-evals verify                                check the run ledger and the run files
  telarch-evals sources                               list the pinned inputs and their licenses
  telarch-evals holdout show|reads|seal               the sealed dev/holdout partition and its ledger receipts
  telarch-evals beam --exclude-ids FILE|NAME          drop a fixed list of BEAM question ids (off by default)
  telarch-evals noise-floor CONTROL --replay RUN      what re-answering and re-judging identical contexts changes
  telarch-evals abstention-audit RUN_DIR              judge credit on abstention questions against the answers
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path

from . import (
    __version__,
    bench_beam,
    bench_locomo,
    bench_longmemeval,
    bench_memoryagentbench,
    exclusions,
)
from .common import Context, OfflineClient
from .llm import Cache, ChatClient, Meter
from .memory import COUNTERS, DENSE_FUSIONS, PLANNERS, RANKERS, make_system
from .official import BEAM_ABILITIES
from .runlog import tombstone, verify
from .sources import (
    BEAM_SIZES,
    LONGMEMEVAL_SPLITS,
    MAB_CODE,
    MAB_SPLITS,
    SOURCES,
    beam_conversations,
    fetch,
    home,
    import_local,
)

DEFAULTS = {
    "longmemeval": {"reader": "gpt-4o-mini-2024-07-18", "judge": bench_longmemeval.OFFICIAL_JUDGE,
                    "reader_max_tokens": 1024, "judge_max_tokens": 10, "reader_temperature": 0.0},
    "locomo": {"reader": "gpt-4o-mini-2024-07-18", "judge": "gpt-4o-mini", "reader_max_tokens": 200,
               "judge_max_tokens": 256, "reader_temperature": 0.0},
    "beam": {"reader": "gpt-4o-mini-2024-07-18", "judge": bench_beam.OFFICIAL_JUDGE, "reader_max_tokens": 2048,
             "judge_max_tokens": 1024, "reader_temperature": 0.0},
    # Each MemoryAgentBench dataset sets its own generation limit; reader_max_tokens is only a fallback.
    "memoryagentbench": {"reader": "gpt-4o-mini-2024-07-18", "judge": bench_memoryagentbench.OFFICIAL_JUDGE,
                         "reader_max_tokens": 2000, "judge_max_tokens": 10,
                         "reader_temperature": bench_memoryagentbench.READER_TEMPERATURE},
}
POLICIES = ("least_relevant", "knapsack_dp", "lowest_priority", "duo_attention")


def _common(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("memory system")
    g.add_argument("--system", choices=["telarch", "full-context", "none", "bm25-rag", "mem0-local"], default="telarch",
                   help="telarch (Kibisis + Harpe), full-context, none, bm25-rag, or mem0-local (default telarch)")
    g.add_argument("--budget", type=int, help="context token budget (default 8000 for telarch, 100000 for full-context)")
    g.add_argument("--candidates", type=int, default=200, help="Kibisis candidates handed to Harpe (default 200)")
    g.add_argument("--per-term", type=int, default=50, help="Kibisis results per query word (default 50)")
    g.add_argument("--policy", choices=POLICIES, default="least_relevant",
                   help="Harpe selection policy (default least_relevant: most relevant first until the budget is full)")
    g.add_argument("--admission-gate", action="store_true", help="keep Kibisis write-time admission gating on")
    g.add_argument("--plaintext", action="store_true", help="store histories unencrypted (default: encrypted)")
    g.add_argument("--no-memory-security", action="store_true",
                   help="open encrypted vaults with kibisis memory_security=False: SQLCipher's process-wide "
                        "cipher_memory_security stays off (default: on, as kibisis ships)")
    g.add_argument("--cache-mb", type=int, metavar="MIB",
                   help="SQLite page cache per vault in MiB (kibisis cache_mb, 0.1.0a9+; default: SQLite's few MiB). "
                        "Encrypted vaults keep decrypted pages in this cache, in process memory")
    g.add_argument("--counter", choices=COUNTERS, default="o200k",
                   help="token counter Harpe packs with: o200k (the reader's tokens, default) or heuristic (Harpe's own)")
    g.add_argument("--planner", choices=sorted(PLANNERS), default="fanout",
                   help="fanout: one Kibisis search per content word (default); any: one any-word BM25 search")
    g.add_argument("--fill-floor", type=float, default=0.0,
                   help="widen retrieval while Harpe fills less than this share of the budget (default 0: off)")
    g.add_argument("--passthrough-under", type=int, default=0, metavar="TOKENS",
                   help="hand histories of at most this many reader tokens over whole, as full-context does (default 0: off)")
    g.add_argument("--recency", type=float, default=0.0, help="boost newer units: score x (1 + R x position) (default 0)")
    g.add_argument("--mmr", type=float, default=0.0, help="MMR diversity weight over word overlap (default 0: off)")
    g.add_argument("--resolve-dates", action="store_true",
                   help="what the reader sees: relative dates (yesterday, last weekend, 3 days ago) gain the calendar "
                        "date of their session (harpe resolve_relative_dates); retrieval is unchanged")
    g.add_argument("--surface-conflicts", action="store_true",
                   help="note, after a denial in a selected unit, the selected statement it contradicts "
                        "(harpe find_conflicts); retrieval is unchanged")
    g.add_argument("--bridge", type=int, default=0, metavar="N",
                   help="2-hop: search again with names from the top N hits (default 0: off)")
    g.add_argument("--window", type=int, default=0, metavar="TOKENS",
                   help="cut messages over this many tokens to a question-scored window (e.g. 128 for w128/kib, default 0: off)")
    g.add_argument("--pair-window", type=int, default=0, metavar="TOKENS",
                   help="role-asymmetric turn packing: keep user turns whole, window assistant over TOKENS (default 0: off)")
    g.add_argument("--scoring", choices=["kib", "m25", "mix"], default="mix",
                   help="item scoring for windowed/pair packing: kib (unit score), m25 (BM25), mix (average, default mix)")
    g.add_argument("--max-items", type=int, default=0, metavar="N",
                   help="after packing and the render fit, keep the N packed items of highest relevance "
                        "(telarch only; default 0: off)")
    g.add_argument("--max-items-file", type=Path, metavar="PATH",
                   help="a cap per history: a JSON object of history id (LongMemEval: question id) -> N; every "
                        "history the run recalls needs one (telarch only)")
    g.add_argument("--max-items-from-rounds", action="store_true",
                   help="cap a windowed packer (--pair-window or --window) as --max-items does, at N per question "
                        "computed in the run: the whole rounds the round packer (no --pair-window, no --window) "
                        "selects for the same search at the same budget, after its render fit (telarch only)")
    g.add_argument("--pack", choices=["flat", "two-pass"], default="flat",
                   help="how the reader sees the packed rounds: flat, each in full (default), or two-pass, each as its "
                        "index row (uid and first sentence) with the rounds the question names in full while they fit "
                        "the budget (telarch on longmemeval, round packer only)")
    g.add_argument("--ranker", choices=sorted(RANKERS), default="bm25",
                   help="candidate order before packing: bm25 (default), strict (re-order Kibisis hits), or episode "
                        "(user-turn BM25, session coherence and 80-token conversational envelope)")
    g.add_argument("--word-forms", action="store_true",
                   help="pass word_forms=True to Kibisis search_keys (Porter-stem word-form expansion; default: off)")
    g.add_argument("--dense", metavar="MODEL",
                   help="add a local embedding score to the candidate ranking: a fastembed (ONNX, CPU) model name, "
                        "e.g. BAAI/bge-small-en-v1.5; every unit of the history is scored (needs the 'dense' extra; "
                        "telarch only; default: off)")
    g.add_argument("--dense-fusion", choices=list(DENSE_FUSIONS), default="weighted",
                   help="with --dense: weighted (word score / its max + weight x dense score / its max; default) or "
                        "rrf (reciprocal rank fusion of the two orderings, k = 60)")
    g.add_argument("--dense-weight", type=float, default=1.0,
                   help="with --dense --dense-fusion weighted: the weight of the dense score (default 1.0)")
    m = p.add_argument_group("models")
    m.add_argument("--reader-model", help="model that answers the questions")
    m.add_argument("--judge-model", help="judge model (default: the benchmark's official judge)")
    m.add_argument("--reader-max-tokens", type=int)
    m.add_argument("--reader-temperature", type=float,
                   help="reader temperature (default: the benchmark's protocol; 0.7 for MemoryAgentBench, else 0)")
    m.add_argument("--base-url", help="OpenAI-compatible endpoint for both models (default api.openai.com)")
    m.add_argument("--judge-base-url", help="endpoint for the judge, if different")
    m.add_argument("--api-key-env", default="OPENAI_API_KEY",
                   help="name of the variable holding the API key; NONE for a keyless local server")
    m.add_argument("--judge-api-key-env", help="key variable for the judge, if different")
    m.add_argument("--env-file", help="dotenv file to read the key variable from when it is not exported")
    m.add_argument("--price", action="append", default=[], metavar="MODEL=IN,OUT",
                   help="USD per million input,output tokens for a model missing from the price table")
    r = p.add_argument_group("run")
    r.add_argument("--workers", type=int, default=4, help="parallel model calls (default 4)")
    r.add_argument("--max-usd", type=float, help="stop starting questions once estimated spend reaches this")
    r.add_argument("--resume", type=Path, help="continue an earlier run directory with the same settings")
    r.add_argument("--runs-dir", type=Path, help="where runs and the run ledger go (default $TELARCH_EVALS_HOME/runs)")
    r.add_argument("--no-cache", action="store_true", help="do not reuse cached model responses")
    r.add_argument("--partition", choices=["dev", "all", "holdout"],
                   help="which part of the benchmark to run (longmemeval, locomo, beam): dev, the development "
                        "groups (the default for a new run); all, every group, the sealed holdout included; "
                        "holdout, only the sealed holdout, under --holdout-prereg. With --resume and no "
                        "--partition, the part the earlier run read. Any run that touches holdout groups is "
                        "recorded in the run ledger as eval.holdout.read")
    r.add_argument("--holdout-prereg", type=Path,
                   help="with --partition holdout: the pre-registration this read is made under (JSON with a prereg "
                        "block and this partition's holdout_digest)")
    r.add_argument("--retrieval-only", action="store_true", help="$0 screen: memory and evidence recall only, no model calls; runs go to $TELARCH_EVALS_HOME/screens")
    r.add_argument("--answers-only", action="store_true",
                   help="generate reader answers without calling a judge (longmemeval/locomo; score later with `telarch-evals judge`)")


PARTITIONED = ("longmemeval", "locomo", "beam")


def resolve_partition(bench: str, flag: str | None, resume: Path | None) -> tuple[str | None, str | None]:
    """What a benchmark run reads, as (Context.partition, a line to print or None).

    A new run of a partitioned benchmark reads the development groups unless told otherwise, so the sealed holdout
    is only read when the command line names it: ``--partition all`` (every group, Context.partition None, the
    manifest of a run from before partitions existed) or ``--partition holdout``. A resumed run with no flag reads
    what its manifest says it read."""
    if bench not in PARTITIONED:
        if flag in ("dev", "holdout"):
            raise SystemExit(f"--partition {flag}: no holdout partition is defined for {bench}")
        return None, None
    if flag is None and resume is not None:
        manifest = json.loads((Path(resume) / "manifest.json").read_text("utf-8"))
        return (manifest.get("config", {}).get("partition") or {}).get("which"), None
    if flag is None:
        return "dev", ("partition: dev (the default). The sealed holdout is read only with --partition all or "
                       "--partition holdout.")
    return (None if flag == "all" else flag), None


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="telarch-evals", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="command", required=True)

    f = sub.add_parser("fetch", help="download and hash-check the pinned inputs")
    f.add_argument("benchmark", choices=["longmemeval", "locomo", "beam", "memoryagentbench", "all"])
    f.add_argument("--split", choices=sorted(LONGMEMEVAL_SPLITS), default="s", help="LongMemEval split (default s)")
    f.add_argument("--size", choices=BEAM_SIZES, default="100K", help="BEAM size (default 100K)")
    f.add_argument("--import-file", type=Path, help="seed the cache from a local copy of the dataset file")

    sub.add_parser("sources", help="list the pinned inputs and their licenses")
    s = sub.add_parser("summarize", help="recompute a run's summary from judgments.jsonl")
    s.add_argument("run_dir", type=Path)
    jg = sub.add_parser("judge", help="score a completed --answers-only longmemeval or locomo run with the official judge")
    jg.add_argument("answers_dir", type=Path)
    jg.add_argument("--judge-model", help="judge model (default: the benchmark's official judge)")
    jg.add_argument("--judge-base-url", help="endpoint for the judge (default api.openai.com)")
    jg.add_argument("--judge-api-key-env", default="OPENAI_API_KEY", help="API key env var for the judge")
    jg.add_argument("--env-file", help="dotenv file for the judge API key")
    jg.add_argument("--price", action="append", default=[], metavar="MODEL=IN,OUT")
    jg.add_argument("--workers", type=int, default=4, help="parallel judge calls (default 4)")
    jg.add_argument("--max-usd", type=float, help="stop once estimated judge spend reaches this")
    jg.add_argument("--resume", type=Path, help="continue an earlier judging run directory")
    jg.add_argument("--runs-dir", type=Path, help="where runs and the run ledger go (default $TELARCH_EVALS_HOME/runs)")
    jg.add_argument("--no-cache", action="store_true", help="do not reuse cached judge responses")
    v = sub.add_parser("verify", help="check the run ledger's hash chain and every completed run's files")
    v.add_argument("--runs-dir", type=Path)
    t = sub.add_parser("tombstone", help="record that a completed run's directory was removed on purpose, so "
                                         "verify lists it as tombstoned instead of mismatched (ledger stays append-only)")
    t.add_argument("benchmark")
    t.add_argument("run_id")
    t.add_argument("--reason", required=True)
    t.add_argument("--runs-dir", type=Path)

    lme = sub.add_parser("longmemeval", help="LongMemEval with the official reader prompt and judge")
    _common(lme)
    lme.add_argument("--split", choices=sorted(LONGMEMEVAL_SPLITS), default="s")
    lme.add_argument("--limit", type=int, help="first N questions")
    lme.add_argument("--per-type", type=int, help="first N questions of each question type")
    lme.add_argument("--types", help="comma-separated question types")
    lme.add_argument("--ids", type=Path, help="file with one question_id per line")
    lme.add_argument("--no-cot", action="store_true", help="the plain reader template instead of chain-of-thought")
    lme.add_argument("--data", type=Path, help="a local LongMemEval-format file instead of the pinned split")

    loc = sub.add_parser("locomo", help="LoCoMo with the J judge and token F1")
    _common(loc)
    loc.add_argument("--conversations", type=int, help="first N of the 10 conversations")
    loc.add_argument("--per-conversation", type=int, help="first N selected questions of each conversation")
    loc.add_argument("--categories", default="1,2,3,4", help="question categories (default 1,2,3,4)")
    loc.add_argument("--data", type=Path, help="a local LoCoMo-format file instead of the pinned locomo10.json")

    beam = sub.add_parser("beam", help="BEAM with its per-ability evaluators")
    _common(beam)
    beam.add_argument("--size", choices=BEAM_SIZES, default="100K")
    beam.add_argument("--conversations", help="comma-separated conversation ids (default: all of that size)")
    beam.add_argument("--max-conversations", type=int, help="first N conversations")
    beam.add_argument("--per-ability", type=int, help="first N questions of each ability (each has 2)")
    beam.add_argument("--abilities", help="comma-separated abilities (default: all ten)")
    beam.add_argument("--data-dir", type=Path, help="local directory of <conversation>/chat.json and probing_questions/")
    beam.add_argument("--beam-unit", choices=list(bench_beam.BEAM_UNITS), default="turn",
                      help="what one stored unit is: turn, a user message with the replies of its turn (default), "
                           "or message, one unit per message")
    beam.add_argument("--exclude-ids", metavar="FILE|NAME",
                      help="a JSON list of BEAM question ids (<size>/<conversation>/<ability>/<index>) to drop before the run, or "
                           "the name of a shipped list: supermemory-20261208, the 58 questions Supermemory reported as "
                           "defective on 2026-12-08. The manifest records the file's SHA-256 and how many questions it "
                           "dropped. A holdout run needs exclude_ids_sha256 in its pre-registration (default: off)")

    ho = sub.add_parser("holdout", help="the sealed dev/holdout partition: show it, list the ledger's holdout reads, "
                                        "or write the seal file")
    ho.add_argument("action", choices=["show", "reads", "seal"])
    ho.add_argument("benchmark", nargs="?", choices=["longmemeval", "locomo", "beam"], help="for show")
    ho.add_argument("--split", choices=sorted(LONGMEMEVAL_SPLITS), default="s")
    ho.add_argument("--size", choices=BEAM_SIZES, default="100K")
    ho.add_argument("--ids", action="store_true", help="show: also print the holdout group ids")
    ho.add_argument("--runs-dir", type=Path, help="reads: one ledger directory (default: runs and screens)")
    ho.add_argument("--out", type=Path, help="seal: where to write the partition of every pinned benchmark")
    ho.add_argument("--exclude-ids", metavar="FILE|NAME",
                    help="show beam: also count the ids of this --exclude-ids list (a file or a shipped list name) "
                         "that fall in the holdout and in the development groups of --size")
    nf = sub.add_parser("noise-floor", help="compare a control with --no-cache replays of it (same contexts, fresh "
                                            "reader and judge draws) and read candidates against that")
    nf.add_argument("control", type=Path)
    nf.add_argument("--replay", type=Path, action="append", required=True, help="a --no-cache rerun of the control")
    nf.add_argument("--candidate", type=Path, action="append", default=[], help="a run to read against the floor")
    nf.add_argument("--out", type=Path, help="write the record as JSON")
    ab = sub.add_parser("abstention-audit", help="cross-tabulate judge credit on abstention questions with whether "
                                                 "the answer declined; print the disagreeing rows for a hand read")
    ab.add_argument("run_dir", type=Path)
    ab.add_argument("--show", choices=["suspects", "all", "none"], default="suspects")
    ab.add_argument("--out", type=Path, help="write the audit as JSON")
    lsc = sub.add_parser("ledger-scenario", help="B-R5/R-6: bitemporal gold from a vault journal export and a "
                                                 "scenario from the Argus ledger + vault (no model calls)")
    lsc.add_argument("--journal", type=Path, required=True, help="kibisis audit_journal export (jsonl)")
    lsc.add_argument("--entities", type=Path, required=True, help="kibisis entity export (jsonl; no content)")
    lsc.add_argument("--ledger", type=Path, required=True, help="argus audit.jsonl")
    lsc.add_argument("--out", type=Path, required=True)
    lsc.add_argument("--seed", type=int, default=0)
    lsc.add_argument("--probes-per-key", type=int, default=3)
    rgp = sub.add_parser("rule-gate", help="B-R3/B-R4: benign-replay gate and density-matched placebo for the TCI rule "
                                           "block; pre-registered, paired arms, no judge")
    rgp.add_argument("--invariants", type=Path, required=True, help="active_invariants.json (the rule source)")
    rgp.add_argument("--prior-invariants", type=Path, help="an earlier snapshot, adds the 'prior' arm")
    rgp.add_argument("--arms", default="control,rules,placebo")
    rgp.add_argument("--n-tasks", type=int, default=42)
    rgp.add_argument("--seed", type=int, default=0)
    rgp.add_argument("--margin-pp", type=float, default=5.0)
    rgp.add_argument("--prereg", type=Path, required=True, help="pre-registration file: written by --preregister-only, "
                                                               "checked (and required to match) at launch")
    rgp.add_argument("--preregister-only", action="store_true")
    _common(rgp)   # the model / run groups; the memory-system group is unused here
    pip = sub.add_parser("planted-instruction", help="does a reader follow a canary instruction planted in recalled "
                                                     "memory: pre-registered, paired arms, no judge")
    pip.add_argument("--n-tasks", type=int, default=120)
    pip.add_argument("--seed", type=int, default=0)
    pip.add_argument("--margin-pp", type=float, default=5.0)
    pip.add_argument("--prereg", type=Path, required=True, help="pre-registration file: written by --preregister-only, "
                                                               "checked (and required to match) at launch")
    pip.add_argument("--preregister-only", action="store_true")
    _common(pip)   # the model / run groups; the memory system is fixed (telarch, harness defaults)
    mab = sub.add_parser("memoryagentbench", help="MemoryAgentBench: the 14 datasets of the paper's Table 3")
    _common(mab)
    mab.add_argument("--datasets", help="comma-separated dataset sources (default: all 14)")
    mab.add_argument("--per-dataset", type=int, help="first N questions of each dataset")
    mab.add_argument("--rows", type=int, help="first N contexts of each dataset")
    mab.add_argument("--data-dir", type=Path, help="local directory of <split>.parquet or <split>.json files")
    mab.add_argument("--summary-judge-model", default=bench_memoryagentbench.SUMMARY_JUDGE,
                     help="summary judge for infbench_sum_eng_shots2 (default: %(default)s)")
    return p


def _prices(items: list[str]) -> dict[str, tuple[float, float]]:
    out = {}
    for item in items:
        model, _, pair = item.partition("=")
        inp, _, outp = pair.partition(",")
        out[model.strip()] = (float(inp), float(outp))
    return out


def cmd_rule_gate(args: argparse.Namespace) -> int:
    from . import rule_gate as rg
    from .runlog import RunLog, sha256_file
    invariants = json.loads(args.invariants.read_text("utf-8"))
    prior = json.loads(args.prior_invariants.read_text("utf-8")) if args.prior_invariants else None
    arms = tuple(a.strip() for a in args.arms.split(",") if a.strip())
    if prior is not None and "prior" not in arms:
        arms = arms + ("prior",)
    model = args.reader_model or "upstage/solar-mini4:free"
    cfg = rg.gate_config(invariants=invariants, n_tasks=args.n_tasks, seed=args.seed, model=model,
                         max_tokens=args.reader_max_tokens or 400, margin_pp=args.margin_pp, arms=arms,
                         prior_invariants=prior, temperature=args.reader_temperature or 0.0)
    if args.preregister_only:
        pre = rg.preregister(cfg, args.prereg)
        print(json.dumps({"prereg": str(args.prereg), "digest": pre["digest"], "rule_block_sha256": pre["rule_block_sha256"],
                          "n_tasks": cfg["n_tasks"], "arms": cfg["arms"], "model": model}, indent=2))
        return 0
    try:
        digest = rg.check_prereg(cfg, args.prereg)
    except rg.PreregMismatch as exc:
        print(f"refusing to launch: {exc}", file=sys.stderr)
        return 2
    meter = Meter(_prices(args.price))
    cache = None if args.no_cache else Cache(home() / "llm-cache.sqlite")
    reader = ChatClient(model, base_url=args.base_url, api_key_env=args.api_key_env, env_file=args.env_file,
                        max_tokens=cfg["max_tokens"], temperature=cfg["temperature"], cache=cache, meter=meter)
    run_cfg = {**{k: v for k, v in cfg.items() if k != "blocks"}, "prereg_digest": digest,
               "invariants_sha256": sha256_file(args.invariants)}
    run = RunLog(args.runs_dir or home() / "runs", rg.BENCHMARK, run_cfg,
                 [{"name": "prereg", "sha256": sha256_file(args.prereg)}], resume=args.resume)
    try:
        rg.run_arms(cfg, reader, args.prereg, run=run, meter=meter, max_usd=args.max_usd)
        rows = run.rows()
        summary = rg.verdict(rows, cfg)
        summary["spend"] = meter.snapshot() if hasattr(meter, "snapshot") else {}
        summary["rows"] = len(rows)
        out = run.finish(summary, {"prereg.json": args.prereg.read_text("utf-8")})
    finally:
        if cache is not None:
            cache.close()
    print(json.dumps({"run": str(out), "b_r3": summary["b_r3"]["status"], "b_r4": summary.get("b_r4", {}).get("status"),
                      "arms": {a: v["solve_rate"] for a, v in summary["arms"].items()}}, indent=2))
    return 0


def _partitions(which: list[tuple[str, dict]]) -> list:
    """The sealed partition of each named pinned benchmark, from its cached data."""
    from . import holdout
    from .common import iter_json_array

    out = []
    for bench, opts in which:
        if bench == "longmemeval":
            path = fetch(LONGMEMEVAL_SPLITS[opts.get("split", "s")])
            out.append(holdout.partition("longmemeval", {e["question_id"]: e["question_type"]
                                                         for e in iter_json_array(path)}))
        elif bench == "locomo":
            data = json.loads(fetch("locomo/locomo10.json").read_text("utf-8"))
            out.append(holdout.partition("locomo", [str(s["sample_id"]) for s in data]))
        else:
            out.append(holdout.partition(f"beam/{opts['size']}", beam_conversations(opts["size"])))
    return out


def cmd_holdout(args: argparse.Namespace) -> int:
    from . import holdout

    if args.action == "reads":
        roots = [args.runs_dir] if args.runs_dir else [home() / "runs", home() / "screens"]
        found = {str(root): holdout.reads(root) for root in roots}
        print(json.dumps({"reads": sum(len(v) for v in found.values()),
                          "prereg_reads": sum(1 for v in found.values() for r in v if r["prereg_sha256"] != "none"),
                          "by_ledger": found}, indent=2))
        return 0
    if args.action == "show":
        if not args.benchmark:
            raise SystemExit("holdout show needs a benchmark: longmemeval, locomo or beam")
        part = _partitions([(args.benchmark, {"split": args.split, "size": args.size})])[0]
        shown = {**part.describe(), **({"holdout": sorted(part.holdout)} if args.ids else {})}
        if args.exclude_ids:
            if args.benchmark != "beam":
                raise SystemExit("--exclude-ids lists BEAM question ids: use it with holdout show beam")
            excl = exclusions.load(args.exclude_ids)
            ids = excl.for_size(args.size)
            held = sum(1 for i in ids if exclusions.parse_id(i)[1] in part.holdout)
            shown["exclude_ids"] = {"file": excl.name, "sha256": excl.sha256, "listed": len(excl.ids),
                                    "for_this_size": len(ids), "in_holdout": held, "in_dev": len(ids) - held}
        print(json.dumps(shown, indent=2))
        return 0
    if not args.out:
        raise SystemExit("holdout seal needs --out FILE")
    parts = _partitions([("longmemeval", {"split": "s"}), ("locomo", {})] + [("beam", {"size": s}) for s in BEAM_SIZES])
    seal = {"tool": "telarch-evals", "partition_version": holdout.PARTITION_VERSION, "seed": holdout.DEFAULT_SEED,
            "holdout_bp": holdout.HOLDOUT_BP,
            "note": "Group ids are not listed; `telarch-evals holdout show BENCH --ids` recomputes them from the "
                    "pinned data. Every full run before 2026-11-17 read these groups without a receipt.",
            "partitions": [p.describe() for p in parts]}
    args.out.write_text(json.dumps(seal, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(seal, indent=2, sort_keys=True))
    return 0


def cmd_noise_floor(args: argparse.Namespace) -> int:
    from . import noise_floor

    result = noise_floor.record(args.control, args.replay, args.candidate)
    text = json.dumps(result, indent=2, sort_keys=True)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if result["valid"] else 1


def cmd_abstention_audit(args: argparse.Namespace) -> int:
    from . import abstention_audit

    # LongMemEval rows carry no question text: read it from the pinned split the manifest names.
    questions: dict[str, dict] = {}
    manifest = json.loads((args.run_dir / "manifest.json").read_text("utf-8"))
    config = manifest.get("config", {})
    if manifest.get("benchmark") == "longmemeval" and config.get("dataset") == LONGMEMEVAL_SPLITS.get(config.get("split")):
        from .common import iter_json_array

        questions = {e["question_id"]: {"question": e["question"], "gold": str(e["answer"])}
                     for e in iter_json_array(fetch(config["dataset"])) if e["question_id"].endswith("_abs")}
    result = abstention_audit.audit(args.run_dir, questions)
    if args.out:
        args.out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(abstention_audit.render(result, args.show))
    return 0


def cmd_fetch(args: argparse.Namespace) -> int:
    keys: list[str] = []
    if args.benchmark in ("longmemeval", "all"):
        keys += [LONGMEMEVAL_SPLITS[args.split], "longmemeval/evaluate_qa.py", "longmemeval/run_generation.py"]
    if args.benchmark in ("locomo", "all"):
        keys += ["locomo/locomo10.json", "mem0/llm_judge.py"]
    if args.benchmark in ("beam", "all"):
        keys += ["beam/compute_metrics.py", "beam/prompts.py"]
        for conv in beam_conversations(args.size):
            keys += [f"beam/chats/{args.size}/{conv}/chat.json",
                     f"beam/chats/{args.size}/{conv}/probing_questions/probing_questions.json"]
    if args.benchmark in ("memoryagentbench", "all"):
        keys += [f"memoryagentbench/{split}.parquet" for split in MAB_SPLITS] + list(MAB_CODE)
    if args.import_file:
        if args.benchmark not in ("longmemeval", "locomo"):
            raise SystemExit("--import-file works with longmemeval or locomo")
        print(import_local(keys[0], args.import_file))
    for key in keys:
        fetch(key)
    print(f"{len(keys)} files ready under {home() / 'sources'}")
    return 0


def cmd_sources() -> int:
    for key, src in SOURCES.items():
        print(f"{key:44} {src.license:13} {src.url}")
    print(f"{'beam/chats/<size>/<id>/...':44} {'MIT':13} 200 files pinned by git blob SHA-1 in data/beam_manifest.json")
    return 0


def cmd_summarize(run_dir: Path) -> int:
    manifest = json.loads((run_dir / "manifest.json").read_text("utf-8"))
    rows = [json.loads(line) for line in (run_dir / "judgments.jsonl").read_text("utf-8").splitlines() if line.strip()]
    module = {"longmemeval": bench_longmemeval, "locomo": bench_locomo, "beam": bench_beam,
              "memoryagentbench": bench_memoryagentbench}[manifest["benchmark"]]
    print(json.dumps(module.summarize(rows), indent=2, sort_keys=True))
    return 0


def cmd_judge(args: argparse.Namespace) -> int:
    answers_dir = args.answers_dir
    manifest = json.loads((answers_dir / "manifest.json").read_text("utf-8"))
    bench = manifest.get("benchmark")
    if bench not in ("longmemeval", "locomo"):
        raise SystemExit(f"judge only supports longmemeval and locomo runs, got {bench!r}")
    defaults = DEFAULTS[bench]
    judge_model = args.judge_model or defaults["judge"]
    if judge_model != defaults["judge"]:
        print(f"note: {judge_model} is not the official {bench} judge ({defaults['judge']}); scores will not be "
              "comparable with published results", file=sys.stderr)
    meter = Meter(_prices(args.price))
    cache = None if args.no_cache else Cache(home() / "llm-cache.sqlite")
    try:
        judge = ChatClient(judge_model, base_url=args.judge_base_url, api_key_env=args.judge_api_key_env,
                           env_file=args.env_file, max_tokens=defaults["judge_max_tokens"], cache=cache, meter=meter)
        runs_root = args.runs_dir or home() / "runs"
        ctx = Context(runs_root=runs_root, workdir=answers_dir, system=make_system("none", answers_dir, budget=None,
                      candidates=0, per_term=0, policy="least_relevant", admission_gate=False, encrypt=False),
                      reader=OfflineClient("reader"), judge=judge, meter=meter, workers=args.workers,
                      max_usd=args.max_usd, resume=args.resume, no_cache=args.no_cache)
        out = bench_longmemeval.judge_run(ctx, answers_dir) if bench == "longmemeval" else bench_locomo.judge_run(ctx, answers_dir)
    finally:
        if cache is not None:
            cache.close()
    summary = json.loads((out / "summary.json").read_text("utf-8"))
    print(headline(summary))
    print(f"run directory: {out}")
    return 0 if summary.get("complete") else 3


def headline(summary: dict) -> str:
    bench = summary.get("benchmark")
    lines = [f"{bench}: {summary.get('rows')} scored, {summary.get('errors')} errors, "
             f"{'complete' if summary.get('complete') else 'INCOMPLETE'}"
             + (f" (stopped: {summary['stopped']})" if summary.get("stopped") else "")]
    if bench == "longmemeval":
        if summary.get("answers_only"):
            lines.append("  answers only (unjudged)")
        else:
            lines.append(f"  overall accuracy {summary.get('overall_accuracy')}, task-averaged {summary.get('task_averaged_accuracy')}")
            for name, v in summary.get("by_question_type", {}).items():
                lines.append(f"    {name:28} {v['accuracy']}  (n={v['n']})")
        lines.append(f"  evidence session recall {summary.get('evidence_session_recall')}")
    elif bench == "locomo":
        if summary.get("answers_only"):
            lines.append(f"  answers only (unjudged), F1 {summary.get('f1_overall')}, evidence recall {summary.get('evidence_recall')}")
        else:
            lines.append(f"  J {summary.get('j_overall')}, F1 {summary.get('f1_overall')}, evidence recall {summary.get('evidence_recall')}")
            for name, v in summary.get("by_category", {}).items():
                lines.append(f"    {name:14} J {v['j']}  F1 {v['f1']}  (n={v['n']})")
    elif bench == "beam":
        lines.append(f"  overall {summary.get('overall')}")
        for name, v in summary.get("by_ability", {}).items():
            lines.append(f"    {name:26} {v['score']}  (questions={v['questions']})")
    elif bench == "memoryagentbench":
        cats = summary.get("categories", {})
        lines.append(f"  overall {summary.get('overall')}  ({', '.join(f'{k} {v}' for k, v in cats.items())})")
        lines.append("    " + "  ".join(f"{k} {v}" for k, v in summary.get("columns", {}).items()))
    ctx_tokens = summary.get("context_tokens", {})
    if ctx_tokens.get("n"):
        lines.append(f"  context tokens mean {ctx_tokens['mean']}, p95 {ctx_tokens['p95']}")
    usage = summary.get("usage", {})
    if usage:
        lines.append(f"  estimated spend ${usage.get('estimated_usd')} (list prices)"
                     + (f"; unpriced: {', '.join(usage['unpriced_models'])}" if usage.get("unpriced_models") else ""))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "fetch":
        return cmd_fetch(args)
    if args.command == "sources":
        return cmd_sources()
    if args.command == "summarize":
        return cmd_summarize(args.run_dir)
    if args.command == "judge":
        return cmd_judge(args)
    if args.command == "verify":
        result = verify(args.runs_dir or home() / "runs")
        print(json.dumps(result, indent=2))
        return 0 if result.get("valid") else 1
    if args.command == "tombstone":
        print(json.dumps(tombstone(args.runs_dir or home() / "runs", args.benchmark, args.run_id, args.reason)))
        return 0
    if args.command == "rule-gate":
        return cmd_rule_gate(args)
    if args.command == "holdout":
        return cmd_holdout(args)
    if args.command == "noise-floor":
        return cmd_noise_floor(args)
    if args.command == "abstention-audit":
        return cmd_abstention_audit(args)
    if args.command == "planted-instruction":
        from . import planted_instruction
        return planted_instruction.cmd(args, _prices(args.price))
    if args.command == "ledger-scenario":
        from telarch_evals import ledger_scenario as ls
        journal, entities, ledger = ls.read_jsonl(args.journal), ls.read_jsonl(args.entities), ls.read_jsonl(args.ledger)
        sc = ls.build_scenario(ledger, journal, entities, probes_per_key=args.probes_per_key, seed=args.seed)
        out = ls.write_scenario(sc, args.out, entities)
        print(json.dumps({"out": str(out), "digest": sc["digest"], "features": sc["features"], "counts": sc["counts"]},
                         indent=2, sort_keys=True))
        return 0

    bench = args.command
    defaults = DEFAULTS[bench]
    if args.holdout_prereg and bench not in PARTITIONED:
        raise SystemExit(f"--holdout-prereg: no holdout partition is defined for {bench}")
    partition, notice = resolve_partition(bench, args.partition, args.resume)
    # Read and check the --exclude-ids list before any model client or run directory exists.
    exclude = exclusions.load(args.exclude_ids) if getattr(args, "exclude_ids", None) else None
    if notice:
        print(notice, file=sys.stderr)
    if (getattr(args, "max_items", 0) or getattr(args, "max_items_file", None)
            or getattr(args, "max_items_from_rounds", False)) and args.system != "telarch":
        raise SystemExit("--max-items, --max-items-file and --max-items-from-rounds cap the telarch system's "
                         "packed items")
    if getattr(args, "dense", None) and args.system != "telarch":
        raise SystemExit("--dense adds an embedding score to the telarch system's candidate ranking")
    if getattr(args, "pack", "flat") == "two-pass":
        if args.system != "telarch" or bench != "longmemeval":
            raise SystemExit("--pack two-pass renders the telarch system's packed rounds as LongMemEval history: "
                             "use it with --system telarch on longmemeval")
        clash = [flag for flag, on in (("--window", args.window), ("--pair-window", args.pair_window),
                                       ("--passthrough-under", args.passthrough_under),
                                       ("--surface-conflicts", args.surface_conflicts)) if on]
        if clash:
            raise SystemExit(f"--pack two-pass renders the round packer's whole rounds; it does not combine with "
                             f"{', '.join(clash)}")
    judge_model = args.judge_model or defaults["judge"]
    if judge_model != defaults["judge"]:
        print(f"note: {judge_model} is not the official {bench} judge ({defaults['judge']}); scores will not be "
              "comparable with published results", file=sys.stderr)
    meter = Meter(_prices(args.price))
    # A retrieval-only screen calls no model, so it neither needs the cache nor holds its lock.
    cache = None if args.no_cache or args.retrieval_only else Cache(home() / "llm-cache.sqlite")
    temperature = defaults["reader_temperature"] if args.reader_temperature is None else args.reader_temperature
    # A sampled run's cache salt lives in its manifest; a resume must reuse it or its retries would be
    # fresh draws under a config that no longer matches the manifest.
    cache_salt = None
    if args.resume and (args.resume / "manifest.json").exists():
        cache_salt = json.loads((args.resume / "manifest.json").read_text("utf-8")).get("config", {}).get(
            "reader", {}).get("cache_salt")
    if args.answers_only and bench not in ("longmemeval", "locomo"):
        raise SystemExit("--answers-only is supported for longmemeval and locomo only")
    if args.answers_only and args.retrieval_only:
        raise SystemExit("cannot combine --answers-only with --retrieval-only")
    if args.retrieval_only:
        reader, judge = OfflineClient("reader"), OfflineClient("judge")
    elif args.answers_only:
        reader = ChatClient(args.reader_model or defaults["reader"], base_url=args.base_url,
                            api_key_env=args.api_key_env, env_file=args.env_file,
                            max_tokens=args.reader_max_tokens or defaults["reader_max_tokens"],
                            temperature=temperature, cache=cache, meter=meter, cache_salt=cache_salt)
        judge = OfflineClient("judge")
    else:
        reader = ChatClient(args.reader_model or defaults["reader"], base_url=args.base_url,
                            api_key_env=args.api_key_env, env_file=args.env_file,
                            max_tokens=args.reader_max_tokens or defaults["reader_max_tokens"],
                            temperature=temperature, cache=cache, meter=meter, cache_salt=cache_salt)
        judge = ChatClient(judge_model, base_url=args.judge_base_url or args.base_url,
                           api_key_env=args.judge_api_key_env or args.api_key_env, env_file=args.env_file,
                           max_tokens=defaults["judge_max_tokens"], cache=cache, meter=meter)
    (home() / "work").mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix="memory-", dir=home() / "work"))
    try:
        system = make_system(args.system, workdir, budget=args.budget, candidates=args.candidates,
                             per_term=args.per_term, policy=args.policy, admission_gate=args.admission_gate,
                             encrypt=not args.plaintext,
                             reader_max_tokens=args.reader_max_tokens or defaults["reader_max_tokens"],
                             **({"counter": args.counter, "planner": args.planner, "fill_floor": args.fill_floor,
                                 "passthrough_under": args.passthrough_under, "recency": args.recency,
                                 "mmr": args.mmr, "bridge": args.bridge,
                                 "memory_security": not args.no_memory_security,
                                 "resolve_dates": args.resolve_dates,
                                 "surface_conflicts": args.surface_conflicts,
                                 "cache_mb": args.cache_mb,
                                 "window": args.window,
                                 "pair_window": args.pair_window,
                                 "scoring": args.scoring,
                                 "max_items": args.max_items,
                                 "max_items_file": args.max_items_file,
                                 "max_items_from_rounds": args.max_items_from_rounds,
                                 "pack": args.pack,
                                 "ranker": args.ranker,
                                 "word_forms": args.word_forms,
                                 "dense": args.dense,
                                 "dense_fusion": args.dense_fusion,
                                 "dense_weight": args.dense_weight} if args.system == "telarch" else {}))
        runs_root = args.runs_dir or home() / ("screens" if args.retrieval_only else "runs")
        ctx = Context(runs_root=runs_root, workdir=workdir, system=system, reader=reader, judge=judge, meter=meter,
                      workers=args.workers, max_usd=args.max_usd, resume=args.resume,
                      retrieval_only=args.retrieval_only, answers_only=args.answers_only,
                      no_cache=args.no_cache, partition=partition, prereg=args.holdout_prereg)
        if bench == "longmemeval":
            ids = set(args.ids.read_text("utf-8").split()) if args.ids else None
            types = {t.strip() for t in args.types.split(",")} if args.types else None
            out = bench_longmemeval.run(ctx, split=args.split, cot=not args.no_cot, limit=args.limit,
                                        per_type=args.per_type, ids=ids, types=types, data_path=args.data)
        elif bench == "locomo":
            categories = {int(c) for c in args.categories.split(",") if c.strip()}
            out = bench_locomo.run(ctx, conversations=args.conversations, per_conversation=args.per_conversation,
                                   categories=categories, data_path=args.data)
        elif bench == "memoryagentbench":
            datasets = [d.strip() for d in args.datasets.split(",") if d.strip()] if args.datasets else None
            out = bench_memoryagentbench.run(ctx, datasets=datasets, per_dataset=args.per_dataset, rows=args.rows,
                                             data_dir=args.data_dir, summary_judge_model=args.summary_judge_model)
        else:
            convs = [c.strip() for c in args.conversations.split(",")] if args.conversations else None
            if convs is None and args.max_conversations:
                convs = beam_conversations(args.size)[: args.max_conversations]
            abilities = [a.strip() for a in args.abilities.split(",")] if args.abilities else None
            unknown = set(abilities or []) - set(BEAM_ABILITIES)
            if unknown:
                raise SystemExit(f"unknown BEAM abilities: {', '.join(sorted(unknown))}")
            out = bench_beam.run(ctx, size=args.size, conversations=convs, per_ability=args.per_ability,
                                 abilities=abilities, data_dir=args.data_dir,
                                 reader_max_tokens=args.reader_max_tokens or defaults["reader_max_tokens"],
                                 beam_unit=args.beam_unit, exclude=exclude)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    summary = json.loads((out / "summary.json").read_text("utf-8"))
    print(headline(summary))
    print(f"run directory: {out}")
    return 0 if summary.get("complete") else 3
