"""--exclude-ids: drop a pre-registered list of BEAM question ids before a run, and record which list.

The shipped list is the 58 BEAM questions Supermemory reported as defective on 2026-12-08
(https://supermemory.ai/blog/beam-benchmark-bugs/): ids, ability and defect kind only. The option is off by default;
a run that uses it records the file's SHA-256 and how many of its questions were dropped, so a run with the list
and one without it are told apart and do not resume into each other.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from telarch_evals import bench_beam, exclusions, holdout
from telarch_evals.cli import main
from telarch_evals.memory import TelarchMemory
from test_offline import FakeBeam, FakeClient, _ctx


def test_the_shipped_list_is_the_58_supermemory_ids_and_nothing_else():
    path = exclusions.shipped_path(exclusions.SUPERMEMORY_20261208)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == exclusions.SHIPPED_SHA256[exclusions.SUPERMEMORY_20261208]
    doc = json.loads(path.read_text("utf-8"))
    assert len(doc["items"]) == 58 and len({i["id"] for i in doc["items"]}) == 58
    assert all(set(i) == {"id", "ability", "group", "subtype"} for i in doc["items"])   # no question or chat text
    loaded = exclusions.load(exclusions.SUPERMEMORY_20261208)
    assert len(loaded.ids) == 58 and loaded.sha256 == exclusions.SHIPPED_SHA256[exclusions.SUPERMEMORY_20261208]
    assert exclusions.load(path).sha256 == loaded.sha256                             # by name or by path


def _data(tmp_path: Path) -> Path:
    turns = [[{"role": "user", "content": "I am moving to Lisbon in July.", "time_anchor": "March-15-2024"},
              {"role": "assistant", "content": "Lisbon is lovely in summer."}]]
    for conv in ("1", "2"):
        d = tmp_path / "beam" / conv
        (d / "probing_questions").mkdir(parents=True, exist_ok=True)
        (d / "chat.json").write_text(json.dumps([{"batch_number": 1, "turns": turns}]))
        (d / "probing_questions" / "probing_questions.json").write_text(json.dumps({
            "information_extraction": [{"question": "Where am I moving?", "rubric": ["Lisbon"]},
                                       {"question": "When am I moving?", "rubric": ["July"]}],
            "abstention": [{"question": "What is my dog called?", "rubric": ["no information"]},
                           {"question": "What is my cat called?", "rubric": ["no information"]}]}))
    return tmp_path / "beam"


def _ids_file(tmp_path: Path, ids, name: str = "exclude.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps({"items": [{"id": i} for i in ids]}) if isinstance(ids, list) else ids)
    return path


def _run(tmp_path: Path, **kw):
    ctx = _ctx(tmp_path, TelarchMemory(tmp_path / "work"), FakeClient("reader", "Lisbon"),
               FakeClient("gpt-4.1-mini", "{}"))
    ctx.partition = kw.pop("partition", None)
    ctx.prereg = kw.pop("prereg", None)
    out = bench_beam.run(ctx, data_dir=_data(tmp_path), official=FakeBeam(), **kw)
    rows = [json.loads(line) for line in (out / "judgments.jsonl").read_text().splitlines()]
    return ctx, out, rows


def test_exclude_ids_drops_exactly_the_listed_ids_and_records_the_file(tmp_path: Path):
    listed = ["100K/1/abstention/0", "100K/2/information_extraction/1",
              "500K/1/abstention/1", "100K/9/abstention/0"]          # other sizes and absent conversations: no effect
    path = _ids_file(tmp_path, listed)
    _, out, rows = _run(tmp_path, exclude=exclusions.load(path))
    every = {f"100K/{c}/{a}/{i}" for c in ("1", "2") for a in ("information_extraction", "abstention") for i in (0, 1)}
    assert {r["id"] for r in rows} == every - set(listed) and len(rows) == 6
    config = json.loads((out / "manifest.json").read_text())["config"]
    assert config["exclude_ids"] == {"file": "exclude.json", "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                                     "listed": 4, "excluded": 2}
    summary = json.loads((out / "summary.json").read_text())
    assert summary["rows"] == 6 and summary["complete"] and summary["excluded_ids"] == 2


def test_without_the_option_nothing_is_dropped_or_recorded(tmp_path: Path):
    _, out, rows = _run(tmp_path)
    assert len(rows) == 8
    assert "exclude_ids" not in json.loads((out / "manifest.json").read_text())["config"]


def test_a_run_with_the_list_does_not_resume_without_it(tmp_path: Path):
    ctx, out, _ = _run(tmp_path, exclude=exclusions.load(_ids_file(tmp_path, ["100K/1/abstention/0"])))
    ctx.resume = out
    with pytest.raises(SystemExit, match="settings differ.*exclude_ids"):
        bench_beam.run(ctx, data_dir=_data(tmp_path), official=FakeBeam())


@pytest.mark.parametrize("content", [
    ["100K/1/abstention"],                       # no index
    ["100K/1/abstention/zero"],                  # index not a number
    ["2M/1/abstention/0"],                       # not a BEAM size
    ["100K/1/not_an_ability/0"],                 # not a BEAM ability
    ["100K//abstention/0"],                      # no conversation
    [" 100K/1/abstention/0"],                    # stray whitespace
    ["100K/1/abstention/0", "100K/1/abstention/0"],  # listed twice
    [],                                          # empty
    "100K/1/abstention/0\n",                     # not JSON
    '{"ids": ["100K/1/abstention/0"]}',          # no items list
    '{"items": [{"ability": "abstention"}]}',    # an item without an id
    '{"items": [7]}',                            # an item that is not an object
], ids=["no-index", "bad-index", "bad-size", "bad-ability", "no-conversation", "whitespace", "duplicate", "empty",
        "not-json", "no-items", "no-id", "not-object"])
def test_a_malformed_id_file_is_refused(tmp_path: Path, content):
    with pytest.raises(SystemExit, match="--exclude-ids"):
        exclusions.load(_ids_file(tmp_path, content))


def test_an_unknown_name_or_missing_file_is_refused(tmp_path: Path):
    with pytest.raises(SystemExit, match="--exclude-ids"):
        exclusions.load(tmp_path / "nope.json")
    with pytest.raises(SystemExit, match="--exclude-ids"):
        exclusions.load("supermemory-20991231")


def test_a_plain_list_of_ids_is_accepted(tmp_path: Path):
    path = tmp_path / "plain.json"
    path.write_text(json.dumps(["100K/1/abstention/0", "1M/3/knowledge_update/1"]))
    assert exclusions.load(path).ids == frozenset({"100K/1/abstention/0", "1M/3/knowledge_update/1"})


def test_a_holdout_run_uses_a_list_only_if_its_preregistration_names_it(tmp_path: Path):
    part = holdout.partition("beam/100K/beam", ["1", "2"])
    (held,) = part.holdout
    excl_path = _ids_file(tmp_path, [f"100K/{held}/abstention/0"])
    excl = exclusions.load(excl_path)

    def prereg(name: str, **extra) -> Path:
        path = tmp_path / name
        path.write_text(json.dumps({"prereg": {"primary_metric": "overall", "threshold": "interval excludes 0"},
                                    "holdout_digest": part.digest, **extra}))
        return path

    with pytest.raises(SystemExit, match="exclude_ids_sha256"):
        _run(tmp_path / "a", partition="holdout", prereg=prereg("plain.json"), exclude=excl)
    with pytest.raises(SystemExit, match="exclude_ids_sha256"):
        _run(tmp_path / "b", partition="holdout", prereg=prereg("other.json", exclude_ids_sha256="0" * 64),
             exclude=excl)
    with pytest.raises(SystemExit, match="exclude_ids_sha256"):     # named in the prereg, missing from the run
        _run(tmp_path / "c", partition="holdout", prereg=prereg("named.json", exclude_ids_sha256=excl.sha256))
    _, out, rows = _run(tmp_path / "d", partition="holdout", prereg=prereg("named2.json", exclude_ids_sha256=excl.sha256),
                        exclude=excl)
    assert {r["id"] for r in rows} == {f"100K/{held}/{a}/{i}" for a in ("information_extraction", "abstention")
                                       for i in (0, 1)} - {f"100K/{held}/abstention/0"}


def test_the_beam_command_takes_the_option(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("TELARCH_EVALS_HOME", str(tmp_path / "home"))
    path = _ids_file(tmp_path, ["100K/1/abstention/0", "100K/2/abstention/1"])
    monkeypatch.setattr(bench_beam, "BeamOfficial", FakeBeam)
    code = main(["beam", "--system", "full-context", "--data-dir", str(_data(tmp_path)), "--partition", "all",
                 "--retrieval-only", "--runs-dir", str(tmp_path / "screens"), "--exclude-ids", str(path)])
    assert code == 0
    (run_dir,) = [p for p in (tmp_path / "screens" / "beam").iterdir() if p.is_dir()]
    manifest = json.loads((run_dir / "manifest.json").read_text())
    assert manifest["config"]["exclude_ids"]["excluded"] == 2
    assert "beam_event_ordering_score" not in manifest["config"]             # a screen scores nothing
    assert len((run_dir / "judgments.jsonl").read_text().splitlines()) == 6


def test_holdout_show_counts_the_listed_ids_on_each_side(capsys):
    assert main(["holdout", "show", "beam", "--size", "1M", "--exclude-ids", "supermemory-20261208"]) == 0
    shown = json.loads(capsys.readouterr().out)["exclude_ids"]
    assert shown["sha256"] == exclusions.SHIPPED_SHA256[exclusions.SUPERMEMORY_20261208]
    assert shown["listed"] == 58 and shown["for_this_size"] == 22
    assert shown["in_holdout"] + shown["in_dev"] == 22
