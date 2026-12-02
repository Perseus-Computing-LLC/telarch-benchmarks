"""Offline tests for --answers-only, reader_elapsed_s, and `telarch-evals judge`."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from telarch_evals import bench_locomo, bench_longmemeval, cli
from telarch_evals.common import Context, OfflineClient
from telarch_evals.llm import Meter
from telarch_evals.memory import NoMemory


class _FakeClient:
    def __init__(self, model: str, replies: list[str]) -> None:
        self.model = model
        self._replies = list(replies)
        self.calls: list[dict] = []

    def describe(self) -> dict:
        return {"model": self.model, "base_url": "fake://local", "temperature": 0.0, "max_tokens": 128}

    def complete(self, messages, *, max_tokens=None, response_format=None):
        self.calls.append({"messages": messages, "max_tokens": max_tokens, "response_format": response_format})
        text = self._replies.pop(0) if self._replies else "yes"
        return SimpleNamespace(
            text=text,
            model=self.model,
            usage={"prompt_tokens": 50, "completion_tokens": 5, "total_tokens": 55},
            cached=False,
        )


class _FakeLmeOfficial:
    reader_template_cot = "History Chats:\n{}\nDate: {}\nQuestion: {}"
    reader_template_plain = "History Chats:\n{}\nDate: {}\nQuestion: {}"

    def judge_model(self, name: str) -> str:
        return name

    def anscheck_prompt(self, qtype: str, question: str, answer: str, hypothesis: str, abstention: bool = False) -> str:
        return f"Q:{question} A:{answer} H:{hypothesis} ABS:{abstention}"


class _FakeLocomoJudge:
    def render(self, question: str, gold: str, answer: str) -> str:
        return f"Q:{question} G:{gold} A:{answer}"

    @staticmethod
    def label(response: str) -> str | None:
        return json.loads(response).get("label")


def test_longmemeval_answers_only_then_judge(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TELARCH_EVALS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(bench_longmemeval, "record", lambda key: {"key": key, "sha256": "0" * 64})
    data = [
        {
            "question_id": "q1",
            "question_type": "single-session-user",
            "question": "What color is the bike?",
            "question_date": "2026/01/02",
            "answer": "blue",
            "answer_session_ids": ["s1"],
            "haystack_session_ids": ["s1"],
            "haystack_dates": ["2026/01/01"],
            "haystack_sessions": [[{"role": "user", "content": "My bike is blue.", "has_answer": True}]],
        },
        {
            "question_id": "q2_abs",
            "question_type": "single-session-user",
            "question": "What color is the boat?",
            "question_date": "2026/01/02",
            "answer": "unknown",
            "answer_session_ids": [],
            "haystack_session_ids": ["s1"],
            "haystack_dates": ["2026/01/01"],
            "haystack_sessions": [[{"role": "user", "content": "My bike is blue."}]],
        },
    ]
    data_path = tmp_path / "lme.json"
    data_path.write_text(json.dumps(data), encoding="utf-8")

    reader = _FakeClient("qwen3-8b", ["blue", "I do not know."])
    ctx = Context(
        runs_root=tmp_path / "runs",
        workdir=tmp_path / "work",
        system=NoMemory(),
        reader=reader,
        judge=OfflineClient("judge"),
        meter=Meter(),
        workers=1,
        answers_only=True,
    )
    ans_dir = bench_longmemeval.run(ctx, data_path=data_path, official=_FakeLmeOfficial())
    ans_summary = json.loads((ans_dir / "summary.json").read_text("utf-8"))
    assert ans_summary["complete"] is True
    assert ans_summary["answers_only"] is True
    assert ans_summary["rows"] == 2
    assert ans_summary["reader_elapsed_s"]["n"] == 2
    assert "answers only" in cli.headline(ans_summary)

    judge = _FakeClient("gpt-4o-2024-08-06", ["yes", "no"])
    jctx = Context(
        runs_root=tmp_path / "runs",
        workdir=ans_dir,
        system=NoMemory(),
        reader=OfflineClient("reader"),
        judge=judge,
        meter=Meter(),
        workers=1,
    )
    judged_dir = bench_longmemeval.judge_run(jctx, ans_dir, official=_FakeLmeOfficial())
    judged_summary = json.loads((judged_dir / "summary.json").read_text("utf-8"))
    assert judged_summary["complete"] is True
    assert judged_summary["overall_accuracy"] == 0.5
    assert judged_summary["judged_from"] == ans_dir.name
    assert judged_summary["reader_elapsed_s"]["n"] == 2
    assert len(judge.calls) == 2


def test_locomo_answers_only_then_judge(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TELARCH_EVALS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(bench_locomo, "record", lambda key: {"key": key, "sha256": "0" * 64})
    data = [
        {
            "sample_id": "conv-1",
            "conversation": {
                "speaker_a": "Alice",
                "speaker_b": "Bob",
                "session_1_date_time": "2026-01-01 10:00",
                "session_1": [{"speaker": "Alice", "dia_id": "D1:1", "text": "I adopted a beagle named Max."}],
            },
            "qa": [
                {"question": "What is the dog's name?", "answer": "Max", "category": 4, "evidence": ["D1:1"]},
                {"question": "What breed is Max?", "answer": "beagle", "category": 1, "evidence": ["D1:1"]},
            ],
        }
    ]
    data_path = tmp_path / "locomo.json"
    data_path.write_text(json.dumps(data), encoding="utf-8")

    reader = _FakeClient("qwen3-8b", ["Max", "beagle"])
    ctx = Context(
        runs_root=tmp_path / "runs",
        workdir=tmp_path / "work",
        system=NoMemory(),
        reader=reader,
        judge=OfflineClient("judge"),
        meter=Meter(),
        workers=1,
        answers_only=True,
    )
    ans_dir = bench_locomo.run(ctx, data_path=data_path, judge_prompt=_FakeLocomoJudge())
    ans_summary = json.loads((ans_dir / "summary.json").read_text("utf-8"))
    assert ans_summary["complete"] is True
    assert ans_summary["answers_only"] is True
    assert ans_summary["rows"] == 2
    assert ans_summary["reader_elapsed_s"]["n"] == 2

    judge = _FakeClient("gpt-4o-mini", ['{"label": "CORRECT"}', '{"label": "WRONG"}'])
    jctx = Context(
        runs_root=tmp_path / "runs",
        workdir=ans_dir,
        system=NoMemory(),
        reader=OfflineClient("reader"),
        judge=judge,
        meter=Meter(),
        workers=1,
    )
    judged_dir = bench_locomo.judge_run(jctx, ans_dir, judge_prompt=_FakeLocomoJudge())
    judged_summary = json.loads((judged_dir / "summary.json").read_text("utf-8"))
    assert judged_summary["complete"] is True
    assert judged_summary["j_overall"] == 0.5
    assert judged_summary["judged_from"] == ans_dir.name
    assert judged_summary["reader_elapsed_s"]["n"] == 2
    assert len(judge.calls) == 2
