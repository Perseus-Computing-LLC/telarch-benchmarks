"""BEAM event ordering is scored with final_score (tau_norm x F1), the score BEAM's event_ordering_score defines.

Before this change BeamOfficial.score returned tau_norm. tau_norm ranks every item of the union of the reference
and the answer, so an answer with none of the reference events still gets a rank correlation: an empty answer
scored about 0.25 on average over BEAM's event-ordering questions. final_score multiplies by the F1 of the matched
events, so an answer that names none of them scores 0.

These tests run BEAM's own evaluator (the pinned compute_metrics.py, copied unchanged under beam_upstream/) through
BeamOfficial with a stub judge: no network and no model calls.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from telarch_evals import bench_beam, official
from telarch_evals.memory import TelarchMemory
from telarch_evals.sources import SOURCES
from test_offline import FakeClient, _ctx

UPSTREAM = Path(__file__).parent / "beam_upstream" / "compute_metrics.py"
RUBRIC = ["I sold my car", "I signed the lease in Lisbon", "I moved to Lisbon"]
QUESTION = "In what order did I sell my car, sign the lease and move?"

# Stand-ins for the two prompts BeamOfficial reads from BEAM's prompts.py; only the markers matter here.
PROMPTS = '''unified_llm_judge_base_prompt = """Rubric item: <rubric_item>
Response: <llm_response>
Reply with JSON {"score": 0, 0.5 or 1, "reason": "..."}."""

answer_generation_for_rag = """<context>

Question: <question>"""
'''


class StubJudge:
    """Answers BEAM's two judge calls: llm_equivalence (a message list, YES/NO) and the rubric judge (JSON)."""

    model = "stub-judge"

    def __init__(self) -> None:
        self.calls = 0

    def describe(self) -> dict:
        return {"model": self.model}

    def invoke(self, prompt):
        self.calls += 1
        if isinstance(prompt, list):
            text = prompt[-1]["content"]
            match = re.search(r"First snippet:(.*?)Second snippet:(.*)", text, re.DOTALL)
            first, second = (" ".join(g.split()).lower() for g in match.groups())
            return SimpleNamespace(content="YES" if first and first == second else "NO")
        return SimpleNamespace(content='{"score": 0, "reason": "stub"}')


@pytest.fixture
def beam(monkeypatch, tmp_path) -> official.BeamOfficial:
    digest = hashlib.sha256(UPSTREAM.read_bytes()).hexdigest()
    assert digest == SOURCES["beam/compute_metrics.py"].sha256, "beam_upstream/compute_metrics.py is not the pinned file"
    prompts = tmp_path / "prompts.py"
    prompts.write_text(PROMPTS, encoding="utf-8")
    files = {"beam/compute_metrics.py": UPSTREAM, "beam/prompts.py": prompts}

    def offline_fetch(key: str, **_kw) -> Path:
        if key not in files:
            raise AssertionError(f"unexpected fetch of {key}")
        return files[key]

    monkeypatch.setattr(official, "fetch", offline_fetch)
    return official.BeamOfficial()


def _score(beam: official.BeamOfficial, answer: str) -> tuple[float, dict]:
    result = beam.evaluate("event_ordering", RUBRIC, answer, QUESTION, StubJudge())
    raw = beam.score("event_ordering", result)
    # bench_beam stores the result with NaN cleaned to None and scores that, so check both give the same score.
    assert beam.score("event_ordering", bench_beam._clean(result)) == raw
    return raw, result


@pytest.mark.parametrize("answer", ["", "I don't have enough information to answer that.", "\n\n\n"],
                         ids=["empty", "refusal", "blank-lines"])
def test_an_answer_that_names_no_event_scores_zero(beam, answer):
    score, result = _score(beam, answer)
    assert result["f1"] == 0
    assert score == 0.0


def test_tau_norm_alone_gave_non_answers_credit(beam):
    # The defect the change removes: the stored tau_norm of an answer with no reference event is well above 0.
    # With 3 reference events each is ranked above the answer's one line in the reference and below it in the
    # answer: tau_b = -3/sqrt(18), tau_norm = (1 - 1/sqrt(2)) / 2 = 0.146 (about 0.25 on average over BEAM).
    for answer in ("", "I don't have enough information to answer that.", "\n\n\n"):
        _, result = _score(beam, answer)
        assert result["tau_norm"] == pytest.approx((1 - 2 ** -0.5) / 2)


def test_a_perfect_ordered_answer_scores_above_zero(beam):
    score, result = _score(beam, "\n".join(RUBRIC))
    assert result["f1"] == 1 and result["tau_norm"] == 1
    assert score == result["final_score"] == 1.0


def test_a_partial_answer_scores_tau_norm_times_f1(beam):
    score, result = _score(beam, "\n".join(RUBRIC[:2]))
    assert 0 < result["f1"] < 1
    assert score == pytest.approx(result["tau_norm"] * result["f1"]) and 0 < score < result["tau_norm"]


def test_other_abilities_still_score_llm_judge_score():
    assert official.BeamOfficial.score("abstention", {"llm_judge_score": 0.5, "final_score": 0.1}) == 0.5


def _data(tmp_path: Path) -> Path:
    turns = [[{"role": "user", "content": "I sold my car.", "time_anchor": "March-15-2024"},
              {"role": "assistant", "content": "Noted."}],
             [{"role": "user", "content": "I signed the lease in Lisbon and then moved to Lisbon."},
              {"role": "assistant", "content": "Congratulations."}]]
    conv = tmp_path / "beam" / "1"
    (conv / "probing_questions").mkdir(parents=True, exist_ok=True)
    (conv / "chat.json").write_text(json.dumps([{"batch_number": 1, "turns": turns}]))
    (conv / "probing_questions" / "probing_questions.json").write_text(json.dumps({
        "event_ordering": [{"question": QUESTION, "rubric": RUBRIC}]}))
    return tmp_path / "beam"


def test_a_run_scores_event_ordering_with_final_score_and_says_so(beam, tmp_path: Path):
    ctx = _ctx(tmp_path, TelarchMemory(tmp_path / "work"), FakeClient("reader", ""), StubJudge())
    out = bench_beam.run(ctx, data_dir=_data(tmp_path), official=beam, abilities=["event_ordering"])
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["config"]["beam_event_ordering_score"] == "final_score"
    (row,) = [json.loads(line) for line in (out / "judgments.jsonl").read_text().splitlines()]
    assert row["score"] == 0.0 and row["evaluation"]["tau_norm"] > 0.1       # tau_norm is still stored
    assert json.loads((out / "summary.json").read_text())["overall"] == 0.0


def test_a_run_started_with_tau_norm_does_not_resume_under_final_score(beam, tmp_path: Path):
    ctx = _ctx(tmp_path, TelarchMemory(tmp_path / "work"), FakeClient("reader", ""), StubJudge())
    out = bench_beam.run(ctx, data_dir=_data(tmp_path), official=beam, abilities=["event_ordering"])
    path = out / "manifest.json"
    manifest = json.loads(path.read_text())
    del manifest["config"]["beam_event_ordering_score"]                     # what a run from before the change has
    path.write_text(json.dumps(manifest))
    ctx.resume = out
    with pytest.raises(SystemExit, match="settings differ.*beam_event_ordering_score"):
        bench_beam.run(ctx, data_dir=_data(tmp_path), official=beam, abilities=["event_ordering"])
