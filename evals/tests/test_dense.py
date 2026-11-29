"""--dense: an off-by-default local embedding score in the telarch system's candidate ranking.

The embedder here is a small fake with fastembed's two methods, so these tests need neither fastembed nor the
network; the embedding cache goes to the test's own temporary directory.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

import telarch_evals
from telarch_evals.cli import build_parser, main
from telarch_evals.memory import DENSE_FUSIONS, MAX_CANDIDATES, MAX_WIDEN, TelarchMemory, Unit

np = pytest.importorskip("numpy")  # a dependency of scipy, which the harness requires

# TelarchMemory(workdir).config() at ad5a0b14, the commit before --dense: its keys, in order.
CONFIG_KEYS_BEFORE_DENSE = [
    "system", "budget_tokens", "budget_scope", "candidates", "per_term_limit", "harpe_policy", "harpe_token_counter",
    "kibisis_encrypted", "kibisis_memory_security", "kibisis_cache_mb", "kibisis_search", "kibisis_env_passphrase",
    "kibisis_admission_gate", "query_planner", "stopwords_sha256", "fill_floor", "passthrough_under_tokens",
    "recency", "mmr", "bridge", "resolve_relative_dates", "surface_conflicts",
]
CONCEPTS = [
    {"furniture", "table", "sofa", "chair"},
    {"bicycle", "bicycles", "cycling"},
    {"pottery", "kiln", "glaze"},
    {"dentist", "appointment"},
]


class FakeEmbedder:
    """Counts of a few concept words per text: "furniture" and "coffee table" land on the same axis, the way an
    embedding model places them near each other. Counts its calls."""

    def __init__(self) -> None:
        self.passages = 0
        self.queries = 0

    @staticmethod
    def _vector(text: str):
        words = re.findall(r"[a-z]+", text.lower())
        return np.array([sum(w in c for w in words) for c in CONCEPTS] + [0.05], dtype=np.float32)

    def passage_embed(self, texts, **kwargs):
        for text in texts:
            self.passages += 1
            yield self._vector(text)

    def query_embed(self, query, **kwargs):
        for text in [query] if isinstance(query, str) else query:
            self.queries += 1
            yield self._vector(text)


def _round(uid: str, idx: int, user_txt: str, asst_txt: str = "Noted.") -> Unit:
    txt = f"user: {user_txt}\nassistant: {asst_txt}"
    return Unit(uid=uid, session=f"s{idx}", order=(idx, 0), date="2026-01-01", text=txt, rendered=txt,
                turns=[{"role": "user", "content": user_txt}, {"role": "assistant", "content": asst_txt}])


def _render(units: list[Unit]) -> str:
    return "\n\n".join(u.rendered for u in units)


def _memory(tmp_path: Path, name: str, embedder: FakeEmbedder | None = None, **kwargs) -> TelarchMemory:
    if "dense" in kwargs:
        kwargs = {"dense_embedder": embedder or FakeEmbedder(), "dense_cache": tmp_path / "embed-cache", **kwargs}
    return TelarchMemory(tmp_path / name, encrypt=False, **kwargs)


HISTORY = [
    _round("gold", 1, "I picked up a coffee table on Saturday."),
    _round("garage1", 2, "The garage holds three bicycles."),
    _round("garage2", 3, "My sister keeps a pottery kiln in her garage."),
    _round("other", 4, "The weather was mild all week."),
]
QUESTION = "Which furniture is in the garage?"  # shares "garage" with two units and no word with the gold unit


def test_dense_off_leaves_config_and_recall_unchanged(tmp_path: Path) -> None:
    mem = _memory(tmp_path, "off")
    cfg = mem.config()
    assert list(cfg) == CONFIG_KEYS_BEFORE_DENSE
    assert "dense" not in cfg
    explicit = TelarchMemory(tmp_path / "explicit", encrypt=False, dense=None, dense_fusion="weighted",
                             dense_weight=1.0)
    assert explicit.config() == cfg
    ingest = mem.open("h", HISTORY)
    try:
        rec = mem.recall("h", QUESTION, _render)
        # Word search alone cannot reach the unit that shares no word with the question.
        assert {u.uid for u in rec.units} == {"garage1", "garage2"}
        assert not [k for k in {**ingest, **rec.stats} if k.startswith("dense")]
        # A question whose words match no unit: nothing is recalled.
        assert mem.recall("h", "What about it?", _render).units == []
    finally:
        mem.close("h")
    assert not (tmp_path / "embed-cache").exists()


def test_dense_off_never_imports_the_dense_module(tmp_path: Path) -> None:
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from telarch_evals.memory import TelarchMemory, Unit\n"
        "import telarch_evals.cli\n"
        "mem = TelarchMemory(Path(sys.argv[1]), encrypt=False)\n"
        "unit = Unit('u', 's', (0,), '', 'user: I keep a kiln.', 'user: I keep a kiln.',\n"
        "            [{'role': 'user', 'content': 'I keep a kiln.'}])\n"
        "mem.open('h', [unit])\n"
        "assert [u.uid for u in mem.recall('h', 'Where is the kiln?').units] == ['u']\n"
        "mem.close('h')\n"
        "assert 'telarch_evals.dense' not in sys.modules\n"
        "assert 'fastembed' not in sys.modules\n"
    )
    # The child imports the same telarch_evals package as this test run.
    package_root = str(Path(telarch_evals.__file__).resolve().parents[1])
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [package_root, os.environ.get("PYTHONPATH")]))}
    done = subprocess.run([sys.executable, "-c", code, str(tmp_path / "m")], capture_output=True, text=True, env=env)
    assert done.returncode == 0, done.stderr


def test_pieces_one_per_turn_and_200_word_windows() -> None:
    from telarch_evals.dense import PIECE_WORDS, pieces

    assert PIECE_WORDS == 200
    long_turn = " ".join(f"w{i}" for i in range(450))
    unit = Unit("u", "s", (0,), "", "text", "text",
                turns=[{"role": "user", "content": "  short question  "}, {"role": "assistant", "content": long_turn},
                       {"role": "user", "content": "   "}])
    got = pieces(unit)
    assert got[0] == "short question"
    assert [len(p.split()) for p in got] == [2, 200, 200, 50]
    assert " ".join(got[1:]) == long_turn
    exact = Unit("e", "s", (1,), "", "t", "t", turns=[{"role": "user", "content": " ".join(["w"] * 200)}])
    assert [len(p.split()) for p in pieces(exact)] == [200]
    # A unit without turns (a MemoryAgentBench passage) is embedded as its stored text.
    assert pieces(Unit("p", "s", (2,), "", " a passage ", " a passage ")) == ["a passage"]


def test_fuse_weighted_and_rrf_arithmetic() -> None:
    from telarch_evals.dense import RRF_K, fuse

    assert RRF_K == 60
    word = {"a": 4.0, "b": 2.0}
    dense = {"a": 0.2, "b": 0.8, "c": 0.4, "d": 0.0}
    order = {"a": (0,), "b": (1,), "c": (2,), "d": (3,)}
    got = fuse(word, dense, order, "weighted", 2.0)
    assert got == pytest.approx({"a": 1.0 + 2.0 * 0.25, "b": 0.5 + 2.0 * 1.0, "c": 2.0 * 0.5, "d": 0.0})
    # No word score at all: the dense score alone ranks.
    assert fuse({}, dense, order, "weighted", 1.0) == pytest.approx({"a": 0.25, "b": 1.0, "c": 0.5, "d": 0.0})
    got = fuse(word, dense, order, "rrf", 1.0)
    assert got == pytest.approx({"a": 1 / 61 + 1 / 63, "b": 1 / 62 + 1 / 61, "c": 1 / 62, "d": 1 / 64})
    # Ties in an ordering go to the earlier unit, as everywhere in the ranker.
    tied = fuse({"a": 1.0, "b": 1.0}, {"a": 0.5, "b": 0.5}, {"a": (1,), "b": (0,)}, "rrf", 1.0)
    assert tied["b"] > tied["a"]
    with pytest.raises(ValueError, match="dense fusion"):
        fuse(word, dense, order, "sum", 1.0)


@pytest.mark.parametrize("fusion", DENSE_FUSIONS)
def test_dense_brings_in_a_unit_that_shares_no_word_with_the_question(tmp_path: Path, fusion: str) -> None:
    mem = _memory(tmp_path, fusion, dense="fake/model", dense_fusion=fusion)
    ingest = mem.open("h", HISTORY)
    try:
        assert ingest["dense_pieces"] == 8 and ingest["dense_embedded"] == 5  # "Noted." four times, embedded once
        rec = mem.recall("h", QUESTION, _render)
        assert {u.uid for u in rec.units} == {"gold", "garage1", "garage2", "other"}
        assert rec.stats["dense_ms"] >= 0
        ranked = mem._rank("h", {"garage1": 1.0, "garage2": 1.0}, mem._open["h"][2], 10, ["garage"], QUESTION)
        assert [uid for uid, _ in ranked][-1] == "other"  # no shared word, no shared concept
        assert ranked[0][1] == 1.0 and all(0.0 <= s <= 1.0 for _, s in ranked)
        # No word hit at all: the dense score still ranks the history.
        assert mem.recall("h", "What about it?", _render).units
        with pytest.raises(ValueError, match="question"):
            mem._rank("h", {"garage1": 1.0}, mem._open["h"][2], 10, ["garage"])
    finally:
        mem.close("h")


def test_dense_weight_reorders_units_the_word_search_found(tmp_path: Path) -> None:
    units = [
        _round("words", 1, "The garage door sticks, the garage roof leaks, and the garage is cold."),
        _round("meaning", 2, "A sofa, a chair and a table sit in the garage."),
    ]
    question = QUESTION
    order = {}
    for name, weight in (("light", 0.01), ("heavy", 5.0)):
        mem = _memory(tmp_path, name, dense="fake/model", dense_weight=weight)
        mem.open("h", units)
        try:
            scores: dict[str, float] = {}
            mem._search(mem._open["h"][0], mem._open["h"][2], ["garage"], 50, 50, scores)
            assert scores["words"] > 1.1 * scores["meaning"] > 0
            order[name] = [uid for uid, _ in mem._rank("h", scores, mem._open["h"][2], 10, ["garage"], question)]
        finally:
            mem.close("h")
    assert order == {"light": ["words", "meaning"], "heavy": ["meaning", "words"]}


def test_dense_with_the_episode_ranker_scores_every_unit(tmp_path: Path) -> None:
    mem = _memory(tmp_path, "episode", dense="fake/model", ranker="episode")
    mem.open("h", HISTORY)
    try:
        by_uid = mem._open["h"][2]
        ranked = mem._rank("h", {"garage1": 2.0}, by_uid, 10, ["garage"], QUESTION)
        assert {uid for uid, _ in ranked} == set(by_uid)  # every unit of the history
        assert {u.uid for u in mem.recall("h", QUESTION, _render).units} >= {"gold", "garage1", "garage2"}
        assert mem.recall("h", "What about it?", _render).units  # no word hit: the dense score still ranks
    finally:
        mem.close("h")


def test_candidate_cut_applies_after_fusion(tmp_path: Path) -> None:
    mem = _memory(tmp_path, "cut", dense="fake/model", dense_weight=5.0, mmr=0.0)
    mem.open("h", HISTORY)
    try:
        by_uid = mem._open["h"][2]
        word = {"garage1": 2.0, "garage2": 1.0}
        whole = [uid for uid, _ in mem._rank("h", word, by_uid, 10, ["garage"], QUESTION)]
        cut = [uid for uid, _ in mem._rank("h", word, by_uid, 2, ["garage"], QUESTION)]
        assert len(whole) == 4 and cut == whole[:2]
        assert cut[0] == "gold"  # no word score; kept by a cut smaller than the number of word hits
    finally:
        mem.close("h")


def test_cosine_below_zero_counts_as_zero(tmp_path: Path) -> None:
    from telarch_evals.dense import DenseIndex

    class Signed:
        def passage_embed(self, texts, **kwargs):
            return [np.array([1.0, 0.0] if "for" in t else [-1.0, 0.0], dtype=np.float32) for t in texts]

        def query_embed(self, query, **kwargs):
            return [np.array([2.0, 0.0], dtype=np.float32)]

    index = DenseIndex("fake/signed", tmp_path / "cache", Signed())
    index.add("h", [Unit("yes", "s", (0,), "", "for", "for"), Unit("no", "s", (1,), "", "against", "against")],
              reset=True)
    assert index.scores("h", "q") == {"yes": pytest.approx(1.0), "no": 0.0}


def test_embeddings_are_cached_on_disk_and_reused(tmp_path: Path) -> None:
    first, second = FakeEmbedder(), FakeEmbedder()
    picked = []
    for name, embedder in (("first", first), ("second", second)):
        mem = _memory(tmp_path, name, embedder, dense="fake/model")
        ingest = mem.open("h", HISTORY)
        try:
            picked.append((ingest["dense_pieces"], ingest["dense_embedded"],
                           [u.uid for u in mem.recall("h", QUESTION, _render).units]))
        finally:
            mem.close("h")
    assert picked[0] == (8, 5, picked[1][2]) and picked[1][:2] == (8, 0)
    assert (first.passages, first.queries) == (5, 1)  # eight pieces, five distinct texts
    assert (second.passages, second.queries) == (0, 0)  # the second run embeds nothing
    assert len(list((tmp_path / "embed-cache").glob("*.sqlite"))) == 1
    # Another model name is another cache file.
    other = _memory(tmp_path, "other", FakeEmbedder(), dense="fake/other-model")
    other.open("h", HISTORY[:1])
    other.close("h")
    assert len(list((tmp_path / "embed-cache").glob("*.sqlite"))) == 2


def test_add_embeds_new_units_and_close_forgets_the_history(tmp_path: Path) -> None:
    mem = _memory(tmp_path, "add", dense="fake/model")
    mem.open("h", HISTORY[1:])
    try:
        assert "gold" not in {u.uid for u in mem.recall("h", QUESTION, _render).units}
        added = mem.add("h", HISTORY[:1])
        assert added["dense_pieces"] == 2
        assert "gold" in {u.uid for u in mem.recall("h", QUESTION, _render).units}
    finally:
        mem.close("h")
    assert mem._dense._units == {} and mem._dense._asked == {}


def test_dense_config_records_model_version_fusion_weight_and_pieces(tmp_path: Path) -> None:
    from telarch_evals.dense import FUSIONS, PIECE_RULE, fastembed_version

    assert tuple(FUSIONS) == DENSE_FUSIONS
    weighted = _memory(tmp_path, "w", dense="fake/model", dense_weight=0.5).config()
    assert list(weighted) == [*CONFIG_KEYS_BEFORE_DENSE, "dense"]
    assert weighted["dense"] == {"model": "fake/model", "fastembed": fastembed_version(), "fusion": "weighted",
                                 "fusion_rule": FUSIONS["weighted"], "weight": 0.5, "pieces": PIECE_RULE}
    rrf = _memory(tmp_path, "r", dense="fake/model", dense_fusion="rrf", dense_weight=0.5).config()["dense"]
    assert rrf["fusion"] == "rrf" and rrf["weight"] is None and "60" in rrf["fusion_rule"]


def test_dense_arguments_are_checked(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="dense fusion must be one of"):
        _memory(tmp_path, "f", dense="fake/model", dense_fusion="sum")
    with pytest.raises(ValueError, match="--dense-weight"):
        _memory(tmp_path, "n", dense="fake/model", dense_weight=-1.0)
    # Without fastembed installed the option says what to install.
    with patch.dict(sys.modules, {"fastembed": None}):
        with pytest.raises(ValueError, match="--dense needs fastembed"):
            TelarchMemory(tmp_path / "x", encrypt=False, dense="BAAI/bge-small-en-v1.5",
                          dense_cache=tmp_path / "embed-cache")


def test_widening_loop_ends_with_dense_and_fill_floor(tmp_path: Path) -> None:
    units = [_round(f"u{i}", i, f"Note {i}: the kiln ran at cone {i}.") for i in range(40)]
    mem = _memory(tmp_path, "widen", dense="fake/model", candidates=4, per_term=2, fill_floor=0.9, budget=100_000)
    mem.open("h", units)
    try:
        rec = mem.recall("h", "Which pottery kiln notes exist?", _render)
        # The budget is never 90% full, so the candidate cut doubles until it covers the history, then stops.
        assert rec.stats["widened"] <= MAX_WIDEN
        assert rec.stats["candidates_limit_used"] == 64 <= MAX_CANDIDATES
        assert len(rec.units) == 40
    finally:
        mem.close("h")


def test_cli_dense_options_default_off_and_are_telarch_only() -> None:
    args = build_parser().parse_args(["locomo"])
    assert (args.dense, args.dense_fusion, args.dense_weight) == (None, "weighted", 1.0)
    args = build_parser().parse_args(["locomo", "--dense", "BAAI/bge-small-en-v1.5", "--dense-fusion", "rrf",
                                      "--dense-weight", "2"])
    assert (args.dense, args.dense_fusion, args.dense_weight) == ("BAAI/bge-small-en-v1.5", "rrf", 2.0)
    with pytest.raises(SystemExit, match="--dense adds an embedding score to the telarch system"):
        main(["locomo", "--retrieval-only", "--system", "none", "--dense", "BAAI/bge-small-en-v1.5"])
