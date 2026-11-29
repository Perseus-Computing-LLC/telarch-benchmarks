"""--beam-unit: BEAM stored one unit per turn (the default, unchanged) or one unit per message.

No network and no model: a synthetic chat, the loader as it was before the option, and retrieval-only screens of
that chat in a temporary directory.
"""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest
from telarch_evals import bench_beam, cli
from telarch_evals.common import Context, OfflineClient, prompt_sha256, speaker_share
from telarch_evals.llm import Meter
from telarch_evals.memory import FullContextMemory, TelarchMemory, Unit
from test_offline import FakeBeam


def _units_for_81ccec7(chat: list) -> list[Unit]:
    """bench_beam.units_for before --beam-unit, verbatim: one unit per turn."""
    units: list[Unit] = []
    for bi, batch in enumerate(bench_beam._batches(chat)):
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
            units.append(Unit(uid=f"{bi}:{ti}", session=session, order=(bi, ti), date=anchor, text=text,
                              rendered=(f"[{own}]\n" if own else "") + text,
                              turns=[{"role": m.get("role", "user"), "content": str(m["content"])} for m in messages]))
    return units


CHAT = [
    {"batch_number": 1, "turns": [
        # two messages, the batch's time anchor on the first
        [{"role": "user", "content": "I start at the new firm tomorrow.", "time_anchor": "March-15-2024"},
         {"role": "assistant", "content": "Good luck at the firm!"}],
        # two messages, no anchor of its own, white space around the content and a blank line inside it
        [{"role": "user", "content": "  Yesterday I signed the contract.\n"},
         {"role": "assistant", "content": "Congratulations on the contract.\n\nWhat comes next?"}],
        # an empty message between two kept ones: the reply after it is message 1
        [{"role": "user", "content": "I planted tomatoes in the garden."}, {"role": "assistant", "content": "   "},
         {"role": "assistant", "content": "Tomatoes like sun."}],
        # nothing kept: no unit, and the turn index is not reused
        [{"role": "user", "content": ""}],
        # an empty first message and the time anchor on a later one
        [{"role": "user", "content": ""}, {"role": "assistant", "content": "Noted."},
         {"role": "user", "content": "Last week I moved flats.", "time_anchor": "April-02-2024"}],
        # a turn that is one message, not a list, and names no role
        {"content": "The movers came back."}]},
    # the 10M layout: batches nested under plan names
    {"plan-1": [{"batch_number": 1, "turns": [
                    [{"role": "user", "content": "Plan one begins with a budget.", "time_anchor": "May-01-2024"},
                     {"role": "assistant", "content": "Understood."}]]},
                {"batch_number": 2, "turns": [[{"role": "user", "content": "No date in this batch."}]]}],
     "plan-2": [{"turns": [[{"role": "user", "content": "Plan two begins with a survey."},
                            {"role": "assistant", "content": "Go on."}]]}]},
]
TURN_UIDS = ["0:0", "0:1", "0:2", "0:4", "0:5", "1:0", "2:0", "3:0"]
MESSAGE_UIDS = ["0:0:0", "0:0:1", "0:1:0", "0:1:1", "0:2:0", "0:2:1", "0:4:0", "0:4:1", "0:5:0",
                "1:0:0", "1:0:1", "2:0:0", "3:0:0", "3:0:1"]

QUESTIONS = {"information_extraction": [{"question": "What did I plant in the garden?", "rubric": ["tomatoes"]},
                                        {"question": "When did I sign the contract?", "rubric": ["14 March 2024"]}],
             "temporal_reasoning": [{"question": "When did I move flats?", "rubric": ["late March 2024"]}]}


def _fields(u: Unit) -> tuple:
    return u.uid, u.session, u.order, u.date, u.text, u.rendered, u.turns, u.timestamp, u.meta, u.index_row


def _by_turn(units: list[Unit]) -> dict[str, list[Unit]]:
    """Message units under the uid of the turn they were cut from, in the order given."""
    out: dict[str, list[Unit]] = {}
    for u in units:
        out.setdefault(u.uid.rsplit(":", 1)[0], []).append(u)
    return out


def test_default_units_are_the_units_before_the_option():
    before = _units_for_81ccec7(CHAT)
    for units in (bench_beam.units_for(CHAT), bench_beam.units_for(CHAT, unit="turn")):
        assert [_fields(u) for u in units] == [_fields(u) for u in before]
        assert units == before
    # the synthetic chat covers what it says it covers
    by_uid = {u.uid: u for u in before}
    assert list(by_uid) == TURN_UIDS
    assert len(by_uid["0:0"].turns) == 2 and by_uid["0:0"].rendered.startswith("[March-15-2024]\nuser: ")
    assert by_uid["0:1"].text == ("user: Yesterday I signed the contract.\n"
                                  "assistant: Congratulations on the contract.\n\nWhat comes next?")
    assert [t["content"] for t in by_uid["0:2"].turns] == ["I planted tomatoes in the garden.", "Tomatoes like sun."]
    assert by_uid["0:4"].rendered == "[April-02-2024]\nassistant: Noted.\nuser: Last week I moved flats."
    assert by_uid["0:5"].text == "user: The movers came back." and by_uid["0:5"].date == "April-02-2024"
    assert [by_uid[k].session for k in ("0:0", "1:0", "2:0", "3:0")] == [
        "/batch-1", "plan-1/batch-1", "plan-1/batch-2", "plan-2/batch-3"]


def test_message_units_have_the_documented_shape():
    units = bench_beam.units_for(CHAT, unit="message")
    by_uid = {u.uid: u for u in units}
    assert [u.uid for u in units] == MESSAGE_UIDS
    first = by_uid["0:0:0"]
    assert _fields(first) == ("0:0:0", "/batch-1", (0, 0, 0), "March-15-2024", "user: I start at the new firm tomorrow.",
                              "[March-15-2024]\nuser: I start at the new firm tomorrow.",
                              [{"role": "user", "content": "I start at the new firm tomorrow."}], 0.0, {}, None)
    assert by_uid["0:0:1"].rendered == "assistant: Good luck at the firm!"  # the anchor line is shown once per turn
    # text is stripped, the stored turn keeps the content as the dataset gives it
    assert by_uid["0:1:0"].text == "user: Yesterday I signed the contract."
    assert by_uid["0:1:0"].turns == [{"role": "user", "content": "  Yesterday I signed the contract.\n"}]
    assert by_uid["0:1:0"].date == "March-15-2024" and by_uid["0:1:0"].rendered == by_uid["0:1:0"].text
    # the message index counts kept messages
    assert by_uid["0:2:1"].text == "assistant: Tomatoes like sun." and "0:2:2" not in by_uid
    assert not any(uid.startswith("0:3:") for uid in by_uid)
    # the anchor line goes before the first kept message of its turn, whichever message carries the anchor
    assert by_uid["0:4:0"].rendered == "[April-02-2024]\nassistant: Noted."
    assert by_uid["0:4:1"].rendered == "user: Last week I moved flats."
    assert by_uid["0:4:0"].date == by_uid["0:4:1"].date == "April-02-2024"
    assert by_uid["0:5:0"].turns == [{"role": "user", "content": "The movers came back."}]
    assert by_uid["3:0:1"].session == "plan-2/batch-3" and by_uid["3:0:1"].order == (3, 0, 1)
    assert all(len(u.turns) == 1 for u in units)


def test_message_units_of_a_turn_join_back_to_the_turn_unit():
    turns = bench_beam.units_for(CHAT)
    grouped = _by_turn(bench_beam.units_for(CHAT, unit="message"))
    assert list(grouped) == [t.uid for t in turns]  # every turn, no other, in the same order
    for turn in turns:
        parts = grouped[turn.uid]
        assert "\n".join(p.text for p in parts) == turn.text
        assert "\n".join(p.rendered for p in parts) == turn.rendered
        assert [t for p in parts for t in p.turns] == turn.turns
        assert [p.uid for p in parts] == [f"{turn.uid}:{mi}" for mi in range(len(parts))]
        assert [p.order for p in parts] == [(*turn.order, mi) for mi in range(len(parts))]
        assert {(p.session, p.date) for p in parts} == {(turn.session, turn.date)}


def test_message_uids_are_unique_and_order_is_conversation_order():
    units = bench_beam.units_for(CHAT, unit="message")
    assert len({u.uid for u in units}) == len(units) == len(MESSAGE_UIDS)
    assert len({u.order for u in units}) == len(units)
    shuffled = list(units)
    random.Random(7).shuffle(shuffled)
    assert shuffled != units
    assert sorted(shuffled, key=lambda u: u.order) == units
    # conversation order: the messages one after the other, as the turn units hold them
    said = [t for u in sorted(shuffled, key=lambda u: u.order) for t in u.turns]
    assert said == [t for u in bench_beam.units_for(CHAT) for t in u.turns]
    assert bench_beam.render(shuffled) == "\n\n".join(u.rendered for u in units)


def test_unknown_unit_is_refused(tmp_path: Path):
    with pytest.raises(ValueError, match="unknown BEAM unit 'sentence'"):
        bench_beam.units_for(CHAT, unit="sentence")
    ctx = Context(runs_root=tmp_path / "screens", workdir=tmp_path / "work", system=FullContextMemory(budget=100_000),
                  reader=OfflineClient("reader"), judge=OfflineClient("judge"), meter=Meter(), retrieval_only=True)
    with pytest.raises(ValueError, match="unknown BEAM unit 'sentence'"):
        bench_beam.run(ctx, data_dir=tmp_path, official=FakeBeam(), beam_unit="sentence")
    assert not (tmp_path / "screens").exists()  # refused before a run directory is made


def test_speaker_share_counts_the_same_characters_for_both_units():
    turns, messages = bench_beam.units_for(CHAT), bench_beam.units_for(CHAT, unit="message")
    assert speaker_share(messages, messages) == speaker_share(turns, turns)
    by_uid = {u.uid: u for u in messages}
    one = speaker_share([by_uid["0:1:0"]], messages)
    # a packed user message counts for the user alone: the characters of its content, white space included
    assert one["speaker_chars"] == {"user": len("  Yesterday I signed the contract.\n")}
    assert one["speaker_share_bp"] == {"user": 10000}
    assert one["history_speaker_share_bp"] == speaker_share(turns, turns)["history_speaker_share_bp"]


def _data(tmp_path: Path) -> Path:
    data = tmp_path / "beam"
    if not data.exists():
        (data / "1" / "probing_questions").mkdir(parents=True)
        (data / "1" / "chat.json").write_text(json.dumps(CHAT))
        (data / "1" / "probing_questions" / "probing_questions.json").write_text(json.dumps(QUESTIONS))
    return data


def _screen(tmp_path: Path, tag: str, system, **kwargs) -> tuple[Path, dict, dict[str, dict]]:
    """A --retrieval-only BEAM screen of CHAT: the run directory, the manifest's config and the rows by id."""
    ctx = Context(runs_root=tmp_path / tag / "screens", workdir=tmp_path / tag / "work", system=system,
                  reader=OfflineClient("reader"), judge=OfflineClient("judge"), meter=Meter(), workers=1,
                  retrieval_only=True, resume=kwargs.pop("resume", None))
    out = bench_beam.run(ctx, data_dir=_data(tmp_path), official=FakeBeam(), abilities=sorted(QUESTIONS), **kwargs)
    rows = [json.loads(line) for line in (out / "judgments.jsonl").read_text().splitlines()]
    assert len(rows) == 3 and all(r["status"] == "ok" for r in rows)
    return out, json.loads((out / "manifest.json").read_text())["config"], {r["id"]: r for r in rows}


# The top-level keys of a retrieval-only BEAM run's config at 81ccec7, the commit before --beam-unit.
CONFIG_KEYS_BEFORE = {"system", "memory", "reader", "judge", "retrieval_only", "benchmark", "size", "conversations",
                      "per_ability", "abilities", "reader_max_tokens"}


def test_config_names_the_unit_only_when_it_is_message(tmp_path: Path):
    _, default, _ = _screen(tmp_path, "default", FullContextMemory(budget=100_000))
    _, turn, _ = _screen(tmp_path, "turn", FullContextMemory(budget=100_000), beam_unit="turn")
    _, message, _ = _screen(tmp_path, "message", FullContextMemory(budget=100_000), beam_unit="message")
    assert "beam_unit" not in default and set(default) == CONFIG_KEYS_BEFORE
    assert json.dumps(turn, sort_keys=True) == json.dumps(default, sort_keys=True)
    assert message["beam_unit"] == "message"
    rest = {k: v for k, v in message.items() if k != "beam_unit"}
    assert json.dumps(rest, sort_keys=True) == json.dumps(default, sort_keys=True)


def test_resume_keeps_to_the_unit_the_run_started_with(tmp_path: Path):
    out, config, _ = _screen(tmp_path, "run", FullContextMemory(budget=100_000))
    again, config_again, _ = _screen(tmp_path, "run", FullContextMemory(budget=100_000), resume=out)
    assert again == out and config_again == config
    with pytest.raises(SystemExit, match=r"settings differ \(beam_unit\)"):
        _screen(tmp_path, "run", FullContextMemory(budget=100_000), resume=out, beam_unit="message")
    started, _, _ = _screen(tmp_path, "run-message", FullContextMemory(budget=100_000), beam_unit="message")
    with pytest.raises(SystemExit, match=r"settings differ \(beam_unit\)"):
        _screen(tmp_path, "run-message", FullContextMemory(budget=100_000), resume=started)


ARMS = {"full-context": lambda work: FullContextMemory(budget=100_000),
        "telarch-encrypted": lambda work: TelarchMemory(work, budget=400),
        "telarch-plaintext-episode": lambda work: TelarchMemory(work, budget=400, encrypt=False, ranker="episode")}


@pytest.mark.parametrize("arm", sorted(ARMS))
def test_default_run_builds_the_prompts_of_the_loader_before_the_option(tmp_path: Path, monkeypatch, arm: str):
    _, _, new = _screen(tmp_path, "new", ARMS[arm](tmp_path / "w-new"))
    monkeypatch.setattr(bench_beam, "units_for", _units_for_81ccec7)  # one argument: the default call passes no more
    _, _, before = _screen(tmp_path, "before", ARMS[arm](tmp_path / "w-before"))
    assert {k: r["prompt_sha256"] for k, r in new.items()} == {k: r["prompt_sha256"] for k, r in before.items()}
    assert {k: r["memory"]["selected"] for k, r in new.items()} == {k: r["memory"]["selected"] for k, r in before.items()}
    assert all(r["memory"]["units"] == len(TURN_UIDS) for r in new.values())


@pytest.mark.parametrize("arm", sorted(ARMS))
def test_message_run_stores_and_renders_message_units(tmp_path: Path, arm: str):
    _, _, rows = _screen(tmp_path, "message", ARMS[arm](tmp_path / "w-message"), beam_unit="message")
    assert all(r["memory"]["units"] == len(MESSAGE_UIDS) for r in rows.values())
    assert all(r["memory"]["ingest_errors"] == 0 for r in rows.values() if "ingest_errors" in r["memory"])
    assert all(sum(r["memory"]["speaker_chars"].values()) > 0 for r in rows.values())
    if arm == "full-context":  # everything fits: the prompt is every message unit, in conversation order
        context = bench_beam.render(bench_beam.units_for(CHAT, unit="message"))
        for ability, items in QUESTIONS.items():
            for i, q in enumerate(items):
                row = rows[f"100K/1/{ability}/{i}"]
                assert row["prompt_sha256"] == prompt_sha256(FakeBeam().answer(context, q["question"]))
                whole = speaker_share(bench_beam.units_for(CHAT), bench_beam.units_for(CHAT))
                assert row["memory"]["speaker_chars"] == whole["speaker_chars"]
                assert row["memory"]["history_speaker_share_bp"] == whole["history_speaker_share_bp"]


def test_cli_option_default_choices_and_pass_through(tmp_path: Path, monkeypatch, capsys):
    parser = cli.build_parser()
    assert parser.parse_args(["beam"]).beam_unit == "turn"
    assert parser.parse_args(["beam", "--beam-unit", "turn"]).beam_unit == "turn"
    assert parser.parse_args(["beam", "--beam-unit", "message"]).beam_unit == "message"
    with pytest.raises(SystemExit) as refused:
        parser.parse_args(["beam", "--beam-unit", "sentence"])
    assert refused.value.code == 2 and "invalid choice: 'sentence'" in capsys.readouterr().err
    with pytest.raises(SystemExit):  # a BEAM option only
        parser.parse_args(["locomo", "--beam-unit", "message"])

    class Stop(Exception):
        pass

    seen: list[dict] = []

    def spy(ctx, **kwargs):
        seen.append(kwargs)
        raise Stop

    monkeypatch.setenv("TELARCH_EVALS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(cli.bench_beam, "run", spy)
    base = ["beam", "--retrieval-only", "--partition", "dev", "--data-dir", str(_data(tmp_path)),
            "--runs-dir", str(tmp_path / "screens")]
    for extra in ([], ["--beam-unit", "message"]):
        with pytest.raises(Stop):
            cli.main(base + extra)
    assert [kwargs["beam_unit"] for kwargs in seen] == ["turn", "message"]
