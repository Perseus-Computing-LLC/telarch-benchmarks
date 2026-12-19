"""BEAM (Tavakoli et al., 2025): 100 conversations from 100K to 10M tokens, 20 probing questions each.

Ten memory abilities, two questions per ability per conversation. The reader prompt is BEAM's
answer_generation_for_rag; each answer is scored by BEAM's own evaluator for its ability, with
gpt-4.1-mini at temperature 0 as the judge, as in BEAM's src/llm.py. A question's score is
final_score (tau_norm x F1, from BEAM's event_ordering_score) for event ordering and llm_judge_score
for the other abilities; an ability's score is the mean over conversations of each conversation's
mean, and the overall score is the mean of the ability scores. Runs made before final_score scored
event ordering with tau_norm, which gives an answer naming no reference event about 0.25; a scored
run's manifest config says which (beam_event_ordering_score, absent on those earlier runs).

--exclude-ids drops a fixed list of question ids before the run (exclusions.py); off by default.
"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import exclusions, holdout
from .common import (Context, base_config, common_summary, mean, prompt_sha256, screen_row, screen_summary,
                     speaker_share)
from .memory import Unit
from .official import BEAM_ABILITIES, BEAM_EVENT_ORDERING_SCORE, BeamOfficial
from .runlog import RunLog, execute
from .sources import beam_conversations, fetch, record, record_local

OFFICIAL_JUDGE = "gpt-4.1-mini"


def _batches(chat: list) -> list[dict]:
    batches: list[dict] = []
    for element in chat:
        if isinstance(element, dict) and "turns" in element:
            batches.append(element)
        elif isinstance(element, dict):  # the 10M conversations nest their batches under plan names
            for plan, items in element.items():
                for batch in items or []:
                    if isinstance(batch, dict):
                        batches.append({**batch, "plan": plan})
    return batches


BEAM_UNITS = ("turn", "message")  # --beam-unit: what one stored unit is; turn is the default


def units_for(chat: list, *, unit: str = "turn") -> list[Unit]:
    """One unit per turn. BEAM stamps a batch's time_anchor on one turn (the first, in every 100K-10M chat), and
    every turn in the batch takes it as its `date`: the latest anchor at or before the turn, or the batch's first
    anchor for turns before it. Only the turn that carries the anchor shows it (`[anchor]` before its text), so the
    text every arm stores and renders is unchanged; the date reaches the reader only through --resolve-dates.

    With unit="message" (--beam-unit message), one unit per message instead: uid `<batch>:<turn>:<message>`, the
    message index counting the messages the turn unit keeps (empty ones are skipped). Each takes its turn's
    session and date, and its text is the `role: content` line it contributes to the turn unit. The `[anchor]`
    line goes before the first kept message of the turn that shows it, so a turn's message units, joined with a
    newline, give the turn unit's text and what it renders."""
    if unit not in BEAM_UNITS:
        raise ValueError(f"unknown BEAM unit {unit!r}: one of {', '.join(BEAM_UNITS)}")
    units: list[Unit] = []
    for bi, batch in enumerate(_batches(chat)):
        groups: list[tuple[int, list[dict], str]] = []
        for ti, group in enumerate(batch.get("turns") or []):
            messages = [m for m in (group if isinstance(group, list) else [group])
                        if isinstance(m, dict) and str(m.get("content", "")).strip()]
            if messages:
                own = next((str(m["time_anchor"]) for m in messages if m.get("time_anchor")), "")
                groups.append((ti, messages, own))
        anchor = next((own for _, _, own in groups if own), "")
        for ti, messages, own in groups:
            anchor = own or anchor
            text = "\n".join(f"{m.get('role', 'user')}: {str(m['content']).strip()}" for m in messages)
            session = f"{batch.get('plan', '')}/batch-{batch.get('batch_number', bi)}"
            if unit == "message":
                for mi, m in enumerate(messages):
                    line = f"{m.get('role', 'user')}: {str(m['content']).strip()}"
                    units.append(Unit(uid=f"{bi}:{ti}:{mi}", session=session, order=(bi, ti, mi), date=anchor,
                                      text=line, rendered=(f"[{own}]\n" if own and mi == 0 else "") + line,
                                      turns=[{"role": m.get("role", "user"), "content": str(m["content"])}]))
                continue
            units.append(Unit(uid=f"{bi}:{ti}", session=session, order=(bi, ti), date=anchor, text=text,
                              rendered=(f"[{own}]\n" if own else "") + text,
                              turns=[{"role": m.get("role", "user"), "content": str(m["content"])} for m in messages]))
    return units


def render(units: list[Unit]) -> str:
    return "\n\n".join(u.rendered for u in sorted(units, key=lambda u: u.order))


def load_questions(size: str, conversation: str, data_dir: Path | None) -> dict:
    if data_dir:
        path = Path(data_dir) / conversation / "probing_questions" / "probing_questions.json"
    else:
        path = fetch(f"beam/chats/{size}/{conversation}/probing_questions/probing_questions.json")
    return json.loads(path.read_text("utf-8"))


def load_chat(size: str, conversation: str, data_dir: Path | None) -> list:
    path = Path(data_dir) / conversation / "chat.json" if data_dir else fetch(f"beam/chats/{size}/{conversation}/chat.json")
    return json.loads(path.read_text("utf-8"))


def _clean(value: Any) -> Any:
    if isinstance(value, float) and math.isnan(value):
        return None
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


def run(ctx: Context, *, size: str = "100K", conversations: list[str] | None = None, per_ability: int | None = None,
        abilities: list[str] | None = None, data_dir: Path | None = None, official: BeamOfficial | None = None,
        reader_max_tokens: int = 2048, beam_unit: str = "turn", exclude: exclusions.Exclusion | None = None) -> Path:
    if beam_unit not in BEAM_UNITS:
        raise ValueError(f"unknown BEAM unit {beam_unit!r}: one of {', '.join(BEAM_UNITS)}")
    official = official or BeamOfficial()
    abilities = abilities or list(BEAM_ABILITIES)
    every = sorted(p.name for p in Path(data_dir).iterdir() if p.is_dir()) if data_dir else beam_conversations(size)
    conv_ids = conversations or every
    # The sealed holdout (holdout.py): whole conversations of this size.
    part = holdout.partition(f"beam/{size}/{Path(data_dir).name}" if data_dir else f"beam/{size}", every)
    read = holdout.plan(part, ctx.partition, ctx.prereg)
    exclusions.check_prereg(ctx.prereg, ctx.partition, exclude)
    if ctx.partition:
        conv_ids = [c for c in conv_ids if c in read.selected]
    # The questions to run, with the --exclude-ids list dropped: known before the run starts, so the manifest
    # can say how many the list removed.
    dropped = exclude.for_size(size) if exclude else frozenset()
    expected = 0
    excluded = 0
    plan: list[tuple[str, list[tuple[str, int, dict]]]] = []
    for conv in conv_ids:
        probing = load_questions(size, conv, data_dir)
        items = [(a, i, q) for a in abilities for i, q in enumerate((probing.get(a) or [])[:per_ability])]
        kept = [(a, i, q) for a, i, q in items if f"{size}/{conv}/{a}/{i}" not in dropped]
        excluded += len(items) - len(kept)
        expected += len(kept)
        plan.append((conv, kept))
    config = base_config(ctx, {"benchmark": "beam", "size": size, "conversations": conv_ids,
                               "per_ability": per_ability, "abilities": abilities, "reader_max_tokens": reader_max_tokens})
    if beam_unit != "turn":  # absent otherwise, so earlier runs' configs and their resumes are unchanged
        config["beam_unit"] = beam_unit
    if not ctx.retrieval_only:  # a scored run says how event ordering was scored; a run without it used tau_norm
        config["beam_event_ordering_score"] = BEAM_EVENT_ORDERING_SCORE
    if exclude is not None:
        config["exclude_ids"] = exclude.config(excluded)
    sources = [record("beam/compute_metrics.py"), record("beam/prompts.py")]
    for conv in conv_ids:
        for name in ("chat.json", "probing_questions/probing_questions.json"):
            if data_dir:
                sources.append(record_local(Path(data_dir) / conv / name, f"{conv}/{name}"))
            else:
                sources.append(record(f"beam/chats/{size}/{conv}/{name}"))
    if ctx.partition:
        config["partition"] = read.config()
        sources += read.sources()
    log = RunLog(ctx.runs_root, "beam", config, sources, ctx.resume)
    holdout.record_read(log, read, conv_ids, expected, resumed=bool(ctx.resume))

    def jobs() -> Iterator[tuple[str, Any]]:
        for conv, items in plan:
            todo = [(a, i, q) for a, i, q in items if f"{size}/{conv}/{a}/{i}" not in log.done]
            if not todo:
                continue
            chat = load_chat(size, conv, data_dir)
            # The default call stays units_for(chat), as before --beam-unit.
            units = units_for(chat) if beam_unit == "turn" else units_for(chat, unit=beam_unit)
            del chat
            history_id = f"{size}/{conv}"
            ingest = ctx.system.open(history_id, units)
            try:
                for ability, i, q in todo:
                    recall = ctx.system.recall(history_id, str(q["question"]), render)
                    prompt = official.answer(render(recall.units), str(q["question"]))
                    yield f"{size}/{conv}/{ability}/{i}", (conv, ability, i, q, prompt, {
                        **ingest, **recall.stats, **speaker_share(recall.units, units)})
            finally:
                ctx.system.close(history_id)

    def work(job_id: str, payload: Any) -> dict:
        conv, ability, i, q, prompt, memory = payload
        reply = ctx.reader.complete(prompt, max_tokens=reader_max_tokens)
        result = _clean(official.evaluate(ability, q["rubric"], reply.text, str(q["question"]), ctx.judge))
        try:
            score = official.score(ability, result)
        except (TypeError, ValueError, KeyError):
            score = None
        return {"id": job_id, "size": size, "conversation": conv, "ability": ability, "index": i,
                "question": q["question"], "answer": reply.text, "score": score, "score_was_nan": score is None,
                "evaluation": result, "reader_model": reply.model, "reader_usage": reply.usage, "memory": memory,
                "prompt_sha256": prompt_sha256(prompt)}  # the prompt the reader received, as a screen row digests it

    if ctx.retrieval_only:  # a $0 screen: memory and evidence recall only, no reader or judge calls
        def screen(job_id: str, payload: Any) -> dict:
            conv, ability, i, q, prompt, memory = payload
            return screen_row(job_id, ability, memory, None, prompt)

        stop = execute(log, jobs(), screen, workers=ctx.workers, meter=ctx.meter, max_usd=None)
        return log.finish(_excluded(screen_summary(log.rows(), stop, expected, "beam", ()), exclude, excluded))

    stop = execute(log, jobs(), work, workers=ctx.workers, meter=ctx.meter, max_usd=ctx.max_usd)
    return log.finish(_excluded(summarize(log.rows(), ctx.meter, stop, expected), exclude, excluded))


def _excluded(summary: dict, exclude: exclusions.Exclusion | None, excluded: int) -> dict:
    if exclude is not None:  # absent otherwise, so summaries of runs without a list are unchanged
        summary["excluded_ids"] = excluded
        summary["exclude_ids_sha256"] = exclude.sha256
    return summary


def summarize(rows: list[dict], meter=None, stop: str | None = None, expected: int | None = None) -> dict:
    ok = [r for r in rows if r.get("status") == "ok"]
    per_conv: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    nan_scores = 0
    for r in ok:
        if r["score"] is None:
            nan_scores += 1  # an undefined Kendall tau counts as 0, the lowest score
        per_conv[r["ability"]][r["conversation"]].append(r["score"] or 0.0)
    ability_scores = {a: {"score": mean([sum(v) / len(v) for v in convs.values()]),
                          "conversations": len(convs), "questions": sum(len(v) for v in convs.values())}
                      for a, convs in sorted(per_conv.items())}
    summary = common_summary(rows, meter, stop, expected if expected is not None else len(rows))
    summary.update({
        "benchmark": "beam",
        "overall": mean([s["score"] for s in ability_scores.values() if s["score"] is not None]),
        "by_ability": ability_scores,
        "undefined_scores_counted_as_zero": nan_scores,
    })
    return summary
