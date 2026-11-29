"""Memory systems under test.

telarch       Kibisis stores every unit of a history (encrypted, one vault per history) and recalls
              candidates with its full-text search; Harpe picks what fits the token budget.
full-context  The history itself, newest first until the budget is full: the long-context baseline.
none          No history at all: the floor.

Every benchmark turns its data into `Unit`s, renders the selected units with its own prompt, and passes that
renderer to `recall`, so the budget covers the context as the reader gets it.
"""

from __future__ import annotations

import bisect
import hashlib
import inspect
import json
import math
import os
import re
import secrets
import subprocess
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from importlib import metadata
from pathlib import Path
from typing import Any, Protocol

from .textutil import _WORD, STOPWORDS_SHA256, keyword_terms


@dataclass
class Unit:
    uid: str                 # unique within one history
    session: str             # session the unit belongs to
    order: tuple             # chronological sort key
    date: str                # date string as the dataset gives it
    text: str                # what Kibisis stores and searches
    rendered: str            # what the reader sees for this unit
    turns: list[dict] = field(default_factory=list)
    timestamp: float = 0.0
    meta: dict = field(default_factory=dict)  # evidence markers for scoring; never stored in memory
    # --pack two-pass: the index row the reader sees in place of this unit's turns (None: its turns, as always)
    index_row: str | None = None


@dataclass
class Recall:
    units: list[Unit]
    stats: dict[str, Any]


Render = Callable[[list[Unit]], str]


class MemorySystem(Protocol):
    name: str

    def config(self) -> dict[str, Any]: ...

    def open(self, history_id: str, units: list[Unit]) -> dict[str, Any]: ...

    def recall(self, history_id: str, question: str, render: Render | None = None) -> Recall:
        """Units for `question`. With `render` (how the caller turns units into the reader's context), the
        budget covers that rendered context, separators and headers included; without, the units' own sizes."""
        ...

    def close(self, history_id: str) -> None: ...


def package_versions() -> dict[str, str]:
    out = {}
    for name in ("kibisis", "harpe", "argus-ledger", "scipy", "json-repair"):
        try:
            out[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            out[name] = "not installed"
    return out


def package_sources() -> dict[str, dict[str, Any]]:
    """Version and origin of each library under test: a package index release, a git URL and commit, or an
    editable checkout and its commit, so that a run names the exact code it measured."""
    out: dict[str, dict[str, Any]] = {}
    for name in ("kibisis", "harpe", "argus-ledger"):
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            out[name] = {"version": None, "source": None}
            continue
        entry: dict[str, Any] = {"version": dist.version, "source": "index"}
        raw = dist.read_text("direct_url.json")
        if raw:
            info = json.loads(raw)
            vcs = info.get("vcs_info") or {}
            if vcs:
                entry.update(source="vcs", url=info.get("url"), commit=vcs.get("commit_id"),
                             ref=vcs.get("requested_revision"))
            elif (info.get("dir_info") or {}).get("editable"):
                path = str(info.get("url", "")).removeprefix("file://")
                try:
                    sha = subprocess.run(["git", "-C", path, "rev-parse", "HEAD"], capture_output=True, text=True,
                                         timeout=10).stdout.strip() or None
                except (OSError, subprocess.SubprocessError):
                    sha = None
                entry.update(source="editable", path=path, commit=sha)
            else:
                entry.update(source="url", url=info.get("url"))
        out[name] = entry
    return out


def _token_counter():
    from harpe import ContextBudgetEngine

    return ContextBudgetEngine().token_counter.count_tokens


def _o200k_counter():
    """Exact token counts for the reader: o200k_base is the gpt-4o-mini tokenizer."""
    import tiktoken

    encoding = tiktoken.get_encoding("o200k_base")
    return lambda text: len(encoding.encode(text, disallowed_special=()))


READER_WINDOW = 128_000  # gpt-4o-mini-2024-07-18 context window, in o200k_base tokens
PROMPT_RESERVE = 4_000  # template, question, per-unit headers and chat framing; MemoryAgentBench's buffer_length


def full_context_budget(reader_max_tokens: int) -> int:
    """The most history, in reader tokens, that fits the reader's window beside its answer and the prompt."""
    return READER_WINDOW - reader_max_tokens - PROMPT_RESERVE


# The operator's own Kibisis settings. A benchmark never needs them, and without a passphrase
# argument Kibisis reads them, so a --plaintext vault would be encrypted with the operator's key.
KIBISIS_ENV = ("KIBISIS_PASSPHRASE", "KIBISIS_PASSPHRASE_FILE")
SEARCH_ENCRYPTED = ("decrypt and substring-match every entry in storage order; all hits score the same "
                    "(Kibisis before 0.1.0a7 keeps no plaintext in its full-text index when content is encrypted)")
SEARCH_ENCRYPTED_RANKED = "SQLite FTS5, BM25 rank, over Kibisis's entry index inside the SQLCipher file (0.1.0a7+)"
SEARCH_PLAINTEXT = "SQLite FTS5, BM25 rank"
SEARCH_KEYS_ONLY = "; keys and scores only, no entry opened (search_keys, 0.1.0a8+)"
PLANNERS = {
    "fanout": "content words of the question; one Kibisis search per word; per-word scores summed",
    "any": "content words of the question; one Kibisis any-word BM25 search (match='any')",
}
RANKERS = {
    "bm25": "Kibisis BM25 sum, ties broken chronologically",
    "strict": ("within Kibisis search hits: 0.65 x full-unit BM25 + 1.0 x user-turn BM25 (when user/assistant roles "
               "exist), + 0.35 x top-3 same-session peer score / log2(2 + session_units), and 80-token same-session "
               "conversational envelope"),
    "episode": ("across the open history: 0.65 x full-unit BM25 + 1.0 x user-turn BM25 (when user/assistant roles "
                "exist), + 0.35 x top-3 same-session peer score / log2(2 + session_units), and 80-token same-session "
                "conversational envelope"),
}
# --dense: how the local embedding score joins the word score (telarch_evals/dense.py; off by default).
DENSE_FUSIONS = ("weighted", "rrf")
COUNTERS = ("o200k", "heuristic")
# How the reader sees the packed rounds (--pack, telarch P14.4); the config records the mode only when not flat.
PACKS = {
    "flat": "flat: each packed round in full",
    "two-pass": ("two-pass: each packed round as its index row, '- [uid] ' and kibisis.okf.export.first_sentence "
                 "of its stored text; the rows the question names (kibisis named_rows, turn scaffolding removed) in "
                 "full, in naming order, while they fit the budget (harpe.two_pass.TwoPassBuild)"),
}
# Turn scaffolding as telarch's kibisis-vault plugin strips it before it names rows (hermes/plugins/kibisis-vault
# @911ab37): fenced blocks, attachment header lines (U+1F4C4, U+1F4CE) and quoted lines are not the user's words.
_SCAFFOLD_FENCE_RE = re.compile(r"(?:^|\n)[ \t]*(`{3,}|~{3,})[^\n]*\n.*?(?:\n[ \t]*\1[ \t]*(?=\n|$)|\Z)", re.S)
_SCAFFOLD_ATTACHMENT_RE = re.compile(r"^[ \t]*(?:\U0001F4C4|\U0001F4CE)[ \t].*$", re.M)
_SCAFFOLD_QUOTE_RE = re.compile(r"^[ \t]*>.*$", re.M)


def strip_turn_scaffolding(text: str) -> str:
    """The question in the user's own words: fenced code blocks, attachment header lines and quoted lines removed."""
    text = _SCAFFOLD_FENCE_RE.sub("\n", text)
    text = _SCAFFOLD_ATTACHMENT_RE.sub("", text)
    return _SCAFFOLD_QUOTE_RE.sub("", text)
MAX_WIDEN = 4           # candidate-floor doublings per question
MAX_PER_TERM = 400
MAX_CANDIDATES = 800
BRIDGE_TERMS = 6        # second-hop search words taken from the top hits
BRIDGE_WEIGHT = 0.5     # second-hop hits count half
_NAME = re.compile(r"\b[A-Z][a-z]{2,}\b")
_WORD_ANYCASE = re.compile(_WORD.pattern, re.IGNORECASE)
JOIN = "\n\n"  # how BEAM's reader prompt joins units (bench_beam.render): --window keeps the joined pack in budget


class _Messages:
    """One history's turns for --window, as round 6's D6 re-pack (w<W>/kib) cut them: each message as the reader
    sees it (its unit's date line, if the unit shows one, then `role: text`), and a message over W o200k tokens
    cut to one W-token window. Of the windows centred on an occurrence of a question word (clamped to the
    message), it keeps the one with the most question-word weight: the sum of the idf of the distinct question
    words in it, over message-level document frequencies; the earliest on ties, the head when none occurs."""

    def __init__(self, units: list[Unit], encoding: Any) -> None:
        self._enc = encoding
        self._cache: dict[str, list[dict]] = {}
        self._df: Counter = Counter()
        self._n = 0
        lengths = []
        for unit in units:
            for turn in unit.turns:
                words = _WORD.findall(str(turn.get("content", "")).strip().lower())
                self._df.update(set(words))
                lengths.append(len(words))
                self._n += 1
        self.avgdl = (sum(lengths) / len(lengths)) if lengths else 1.0

    def idf(self, word: str) -> float:
        d = self._df.get(word, 0)
        return math.log(1 + (self._n - d + 0.5) / (d + 0.5))

    def bm25(self, words: list[str], weights: dict[str, float]) -> float:
        tf = Counter(words)
        norm = 1.2 * (1 - 0.75 + 0.75 * len(words) / self.avgdl)
        return sum(w * tf[t] * 2.2 / (tf[t] + norm) for t, w in weights.items() if tf.get(t))

    def _of(self, unit: Unit) -> list[dict]:
        ms = self._cache.get(unit.uid)
        if ms is None:
            head = unit.rendered[: len(unit.rendered) - len(unit.text)] if unit.rendered.endswith(unit.text) else ""
            ms = self._cache[unit.uid] = []
            for turn in unit.turns:
                text = str(turn.get("content", "")).strip()
                ms.append({"turn": turn, "text": text, "prefix": f"{head}{turn.get('role', 'user')}: ",
                           "toks": self._enc.encode(text, disallowed_special=()), "pos": None})
        return ms

    def _positions(self, m: dict) -> list[tuple[int, str]]:
        """(token index, lowercased word) for every word of a message, by UTF-8 byte offset."""
        if m["pos"] is None:
            starts, p = [], 0
            for t in m["toks"]:
                starts.append(p)
                p += len(self._enc.decode_single_token_bytes(t))
            byte_at, acc = [], 0
            for ch in m["text"]:
                byte_at.append(acc)
                acc += len(ch.encode("utf-8"))
            m["pos"] = [(bisect.bisect_right(starts, byte_at[x.start()]) - 1, x.group(0).lower())
                        for x in _WORD_ANYCASE.finditer(m["text"])]
        return m["pos"]

    def _shown(self, m: dict, size: int, weights: dict[str, float]) -> str:
        """A message as packed: whole when it fits in `size` tokens, else the `size`-token window with the most
        question-word weight (the earliest on ties, the head when no question word occurs), marked … where cut."""
        n = len(m["toks"])
        if n <= size:
            return m["text"]
        hits = [(ti, w) for ti, w in self._positions(m) if w in weights]
        best, start = -1.0, 0
        for ti, _ in hits:
            s = min(max(0, ti - size // 2), n - size)
            weight = sum(weights[w] for w in {w for tj, w in hits if s <= tj < s + size})
            if weight > best:
                best, start = weight, s
        body = self._enc.decode_bytes(m["toks"][start:start + size]).decode("utf-8", errors="ignore").strip()
        return ("… " if start > 0 else "") + body + (" …" if start + size < n else "")

    def items(self, unit: Unit, size: int, weights: dict[str, float]) -> list[tuple[dict, str, str]]:
        """(turn, shown, rendered) of each message of `unit`: `shown` is the message, or its window with … marks
        when it is over `size` tokens; `rendered` is `shown` behind the unit's date line and the turn's role."""
        out = []
        for m in self._of(unit):
            shown = self._shown(m, size, weights)
            out.append((m["turn"], shown, m["prefix"] + shown))
        return out

    def pair_items(self, unit: Unit, asst_size: int, weights: dict[str, float]) -> list[tuple[int, str, float, list[dict]]]:
        """(pair_idx, rendered, m25_score, turns) of each pair of consecutive messages in `unit`: a user message
        whole, an assistant message over asst_size tokens cut to its window, each under its own role (a
        LongMemEval round can open a session with an assistant message). `turns` are the pair's messages as packed."""
        ms = self._of(unit)
        head = unit.rendered[: len(unit.rendered) - len(unit.text)] if unit.rendered.endswith(unit.text) else ""
        out = []
        for p_idx in range(0, len(ms), 2):
            turns = []
            for m in ms[p_idx:p_idx + 2]:
                role = m["turn"].get("role", "user")
                turns.append({"role": role,
                              "content": m["text"] if role == "user" else self._shown(m, asst_size, weights)})
            rendered = head + "\n".join(f"{t['role']}: {t['content']}" for t in turns)
            pair_words = _WORD.findall(rendered.lower())
            m25 = self.bm25(pair_words, weights)
            out.append((p_idx // 2, rendered, m25, turns))
        return out


def kibisis_searches_keys() -> bool:
    """kibisis 0.1.0a8 added search_keys(): keys and scores without opening (or decrypting) entries."""
    from kibisis import SQLiteMemoryVault

    return hasattr(SQLiteMemoryVault, "search_keys")


def kibisis_sets_cache() -> bool:
    """kibisis 0.1.0a9 added SQLiteMemoryVault(cache_mb=...): the SQLite page cache in MiB."""
    import inspect

    from kibisis import SQLiteMemoryVault

    return "cache_mb" in inspect.signature(SQLiteMemoryVault.__init__).parameters


def kibisis_ranks_sealed_entries() -> bool:
    """kibisis 0.1.0a7 ranks sealed entries and added search(match=...)."""
    from kibisis import SQLiteMemoryVault

    return "match" in inspect.signature(SQLiteMemoryVault.search).parameters


def kibisis_supports_word_forms() -> bool:
    """kibisis post-0.1.0a17 added search_keys(..., word_forms=True): Porter-stem word-form expansion."""
    from kibisis import SQLiteMemoryVault

    return "word_forms" in inspect.signature(SQLiteMemoryVault.search_keys).parameters


class ReaderTokens:
    """Harpe token counter in the reader's tokens (tiktoken o200k_base, the gpt-4o-mini tokenizer)."""

    def __init__(self) -> None:
        self.count_tokens = _o200k_counter()


def _caps(max_items: int, path: Path | str | None) -> tuple[int, dict[str, int] | None, dict[str, Any] | None]:
    """--max-items N or --max-items-file PATH: (N, the per-history caps, what the config records of the file)."""
    if isinstance(max_items, bool) or not isinstance(max_items, int) or max_items < 0:
        raise ValueError("--max-items is a whole number of packed items, 1 or more (0: off)")
    if path is None:
        return max_items, None, None
    if max_items:
        raise ValueError("use --max-items or --max-items-file, not both")
    blob = Path(path).read_bytes()
    caps = json.loads(blob)
    if not isinstance(caps, dict) or not caps:
        raise ValueError(f"{path}: --max-items-file holds a JSON object of history id -> packed items, not empty")
    bad = [str(k) for k, v in caps.items() if isinstance(v, bool) or not isinstance(v, int) or v < 1]
    if bad:
        raise ValueError(f"{path}: each cap is a whole number of packed items, 1 or more: {', '.join(bad[:10])}")
    return 0, dict(caps), {"sha256": hashlib.sha256(blob).hexdigest(), "bytes": len(blob), "histories": len(caps)}


class TelarchMemory:
    name = "telarch"

    def __init__(self, workdir: Path, *, budget: int = 8000, candidates: int = 200, per_term: int = 50,
                 policy: str = "least_relevant", admission_gate: bool = False, encrypt: bool = True,
                 counter: str = "o200k", planner: str = "fanout", fill_floor: float = 0.0,
                 passthrough_under: int = 0, recency: float = 0.0, mmr: float = 0.0, bridge: int = 0,
                 memory_security: bool = True, resolve_dates: bool = False, surface_conflicts: bool = False,
                 cache_mb: int | None = None, window: int = 0, pair_window: int = 0, scoring: str = "mix",
                 max_items: int = 0, max_items_file: Path | str | None = None,
                 max_items_from_rounds: bool = False, pack: str = "flat",
                 ranker: str = "bm25", word_forms: bool = False,
                 dense: str | None = None, dense_fusion: str = "weighted", dense_weight: float = 1.0,
                 dense_embedder: Any = None, dense_cache: Path | str | None = None) -> None:
        from harpe import ContextBudgetEngine, PrunePolicy

        try:
            from harpe import route_by_fit  # noqa: F401 - harpe 0.1.0a5 added fit-aware routing
        except ImportError as exc:
            raise ValueError("the telarch system needs harpe 0.1.0a5 or later (route_by_fit)") from exc

        if counter not in COUNTERS:
            raise ValueError(f"counter must be one of {', '.join(COUNTERS)}")
        if planner not in PLANNERS:
            raise ValueError(f"planner must be one of {', '.join(PLANNERS)}")
        if ranker not in RANKERS:
            raise ValueError(f"ranker must be one of {', '.join(RANKERS)}")
        if planner == "any" and not kibisis_ranks_sealed_entries():
            raise ValueError("planner 'any' needs kibisis 0.1.0a7 or later (search(match='any'))")
        if not kibisis_searches_keys():
            raise ValueError("the telarch system needs kibisis 0.1.0a8 or later (search_keys)")
        if word_forms and not kibisis_supports_word_forms():
            raise ValueError("--word-forms needs kibisis with search_keys(word_forms=...)")
        self.workdir = Path(workdir)
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.budget = budget
        self.candidates = candidates
        self.per_term = per_term
        self.policy_name = policy
        self.admission_gate = admission_gate
        self.encrypt = encrypt
        self.counter = counter
        self.planner = planner
        self.fill_floor = fill_floor
        self.passthrough_under = passthrough_under
        self.recency = recency
        self.mmr = mmr
        self.bridge = bridge
        self.memory_security = memory_security
        self.resolve_dates = resolve_dates
        self.surface_conflicts = surface_conflicts
        self.window = int(window) if window else 0
        self.pair_window = int(pair_window) if pair_window else 0
        self.scoring = scoring
        self.ranker = ranker
        self.word_forms = bool(word_forms)
        # --dense MODEL: a local embedding score for every unit of the open history, fused in _rank (None: off).
        self.dense = dense or None
        self.dense_fusion = dense_fusion
        self.dense_weight = float(dense_weight)
        self._dense: Any = None
        self._dense_s = 0.0
        if self.dense:
            if dense_fusion not in DENSE_FUSIONS:
                raise ValueError(f"dense fusion must be one of {', '.join(DENSE_FUSIONS)}")
            if not self.dense_weight >= 0:
                raise ValueError("--dense-weight is a number, 0 or more")
            try:
                from . import dense as dense_leg  # numpy and fastembed are needed only with --dense
            except ImportError as exc:
                raise ValueError("--dense needs numpy and fastembed: install the 'dense' extra "
                                 "(pip install 'telarch-evals[dense]')") from exc
            if dense_embedder is None:
                dense_embedder = dense_leg.load_embedder(self.dense)
            if dense_cache is None:
                from .sources import home
                dense_cache = home() / "embed-cache"
            self._dense = dense_leg.DenseIndex(self.dense, Path(dense_cache), dense_embedder)
        if cache_mb is not None:
            if int(cache_mb) <= 0:
                raise ValueError("--cache-mb must be a positive number of MiB")
            if not kibisis_sets_cache():
                raise ValueError("--cache-mb needs kibisis 0.1.0a9 or later (cache_mb)")
        self.cache_mb = int(cache_mb) if cache_mb is not None else None
        self.max_items, self.max_items_by_id, self.max_items_source = _caps(max_items, max_items_file)
        # --max-items-from-rounds: the cap is N_q, computed per question in the run (see recall).
        self.max_items_from_rounds = bool(max_items_from_rounds)
        if self.max_items_from_rounds:
            if self.max_items or self.max_items_by_id is not None:
                raise ValueError("--max-items-from-rounds, --max-items and --max-items-file: one cap at a time")
            if self.window <= 0 and self.pair_window <= 0:
                raise ValueError("--max-items-from-rounds caps a windowed packer (--pair-window or --window) at what "
                                 "the round packer selects; under the round packer it would count the arm itself")
            if fill_floor > 0:
                raise ValueError("--max-items-from-rounds counts the rounds packed for the arm's own search, which "
                                 "--fill-floor widens by what the windowed packer fills: no longer the control's search")
        if (self.max_items or self.max_items_by_id or self.max_items_from_rounds) and (surface_conflicts or
                                                                                    passthrough_under):
            flag = "--max-items-from-rounds" if self.max_items_from_rounds else "--max-items"
            raise ValueError(f"{flag} caps packed items: it does not combine with --surface-conflicts (notes "
                             "added after packing) or --passthrough-under (whole histories, not packed items)")
        if pack not in PACKS:
            raise ValueError(f"pack must be one of {', '.join(PACKS)}")
        self.pack = pack
        if pack == "two-pass":
            if self.window > 0 or self.pair_window > 0 or passthrough_under or surface_conflicts:
                raise ValueError("--pack two-pass renders the round packer's whole rounds as rows: it does not combine "
                                 "with --window, --pair-window, --passthrough-under or --surface-conflicts (notes "
                                 "added after packing)")
            try:
                from harpe.two_pass import TwoPassBuild  # noqa: F401 - harpe 0.1.0a12 added it
                from kibisis.okf.export import first_sentence, named_rows  # noqa: F401 - kibisis 0.1.0a14
            except ImportError as exc:
                raise ValueError("--pack two-pass needs harpe 0.1.0a12 (two_pass) and kibisis 0.1.0a14 (named_rows) "
                                 "or later") from exc
        if surface_conflicts:
            try:
                from harpe import find_conflicts  # noqa: F401 - harpe 0.1.0a6 added it
            except ImportError as exc:
                raise ValueError("--surface-conflicts needs harpe 0.1.0a6 or later (find_conflicts)") from exc
        if resolve_dates:
            try:
                from harpe import resolve_relative_dates  # noqa: F401 - harpe 0.1.0a6 added it
            except ImportError as exc:
                raise ValueError("--resolve-dates needs harpe 0.1.0a6 or later (resolve_relative_dates)") from exc
        self._o200k = _o200k_counter()
        self._heuristic = _token_counter()
        self._reader_tokens = ReaderTokens()
        # Harpe counts budget in the reader's tokens; its own heuristic counts about 15% more on these histories.
        self._engine = ContextBudgetEngine(token_counter=ReaderTokens()) if counter == "o200k" else ContextBudgetEngine()
        self._policy = PrunePolicy[policy.upper()]
        import tiktoken
        self._enc = tiktoken.get_encoding("o200k_base")
        self._open: dict[str, tuple[Any, Path, dict[str, Unit]]] = {}
        self._history: dict[str, list[Unit]] = {}
        self._whole: dict[str, int | None] = {}
        self._sizes: dict[str, dict[str, dict[str, int]]] = {}
        self._bags: dict[str, dict[str, frozenset]] = {}
        self._messages: dict[str, _Messages] = {}
        self._rank_cache: dict[str, dict[str, Any]] = {}
        for name in KIBISIS_ENV:
            os.environ.pop(name, None)

    def config(self) -> dict[str, Any]:
        if self.encrypt:
            search = SEARCH_ENCRYPTED_RANKED if kibisis_ranks_sealed_entries() else SEARCH_ENCRYPTED
        else:
            search = SEARCH_PLAINTEXT
        search += SEARCH_KEYS_ONLY
        return {
            "system": self.name,
            "budget_tokens": self.budget,
            # The budget bounds the context as the benchmark renders it for the reader, separators and headers
            # included; before this field it bounded only the sum of the units' own sizes.
            "budget_scope": "rendered context",
            "candidates": self.candidates,
            "per_term_limit": self.per_term,
            "harpe_policy": self.policy_name,
            "harpe_token_counter": ("tiktoken o200k_base" if self.counter == "o200k"
                                    else type(self._engine.token_counter).__name__),
            "kibisis_encrypted": self.encrypt,
            # SQLCipher's cipher_memory_security (process-wide): kibisis turns it on unless memory_security=False.
            "kibisis_memory_security": self.memory_security if self.encrypt else None,
            # SQLite page cache per vault in MiB (kibisis cache_mb, 0.1.0a9+); None = SQLite's default of a few MiB.
            # Under SQLCipher the cache holds decrypted pages, so a page read again is not decrypted again.
            "kibisis_cache_mb": self.cache_mb,
            "kibisis_search": search,
            "kibisis_env_passphrase": "removed from the benchmark process",
            "kibisis_admission_gate": self.admission_gate,
            "query_planner": PLANNERS[self.planner],
            "stopwords_sha256": STOPWORDS_SHA256,
            "fill_floor": self.fill_floor,
            "passthrough_under_tokens": self.passthrough_under,
            "recency": self.recency,
            "mmr": self.mmr,
            "bridge": self.bridge,
            # What the reader sees: relative dates ("yesterday") gain the calendar date of the turn's session.
            "resolve_relative_dates": self.resolve_dates,
            # A denial and a statement it contradicts, both selected, get a note after the denial (harpe find_conflicts).
            "surface_conflicts": self.surface_conflicts,
            **({"window": self.window} if self.window else {}),
            **({"pair_window": self.pair_window, "scoring": self.scoring} if self.pair_window else {}),
            # After packing and the render fit, keep the N packed items of highest relevance (absent when off).
            **({"max_items": self.max_items} if self.max_items else {}),
            **({"max_items_file": self.max_items_source} if self.max_items_by_id else {}),
            # The same cap with N per question from the run: what the round packer selects (absent when off).
            **({"max_items_from": "rounds"} if self.max_items_from_rounds else {}),
            # How the reader sees the packed rounds (absent when flat, the rendering before the knob).
            **({"pack": PACKS[self.pack]} if self.pack != "flat" else {}),
            **({"ranker": RANKERS[self.ranker]} if self.ranker != "bm25" else {}),
            **({"word_forms": True} if self.word_forms else {}),
            **({"dense": self._dense_config()} if self.dense else {}),
        }

    def _dense_config(self) -> dict[str, Any]:
        from . import dense as dense_leg

        return {"model": self.dense, "fastembed": dense_leg.fastembed_version(), "fusion": self.dense_fusion,
                "fusion_rule": dense_leg.FUSIONS[self.dense_fusion],
                # rrf has no weight
                "weight": self.dense_weight if self.dense_fusion == "weighted" else None,
                "pieces": dense_leg.PIECE_RULE}

    def require(self, history_ids: list[str]) -> None:
        """Called by a benchmark with every history it will recall, before the first recall: under
        --max-items-file each one needs its own cap."""
        if self.max_items_by_id is not None:
            missing = [h for h in history_ids if h not in self.max_items_by_id]
            if missing:
                raise ValueError(f"--max-items-file has no cap for {len(missing)} of the {len(history_ids)} "
                                 f"histories: {', '.join(missing[:10])}")

    def _cap(self, history_id: str) -> int:
        if self.max_items_by_id is None:
            return self.max_items
        if history_id not in self.max_items_by_id:
            raise ValueError(f"--max-items-file has no cap for {history_id}")
        return self.max_items_by_id[history_id]

    @staticmethod
    def _remove(path: Path) -> None:
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(str(path) + suffix).unlink(missing_ok=True)

    def open(self, history_id: str, units: list[Unit]) -> dict[str, Any]:
        from harpe import ContextRoute, route_by_fit
        from kibisis import SQLiteMemoryVault

        path = self.workdir / (hashlib.sha256(history_id.encode("utf-8")).hexdigest()[:20] + ".sqlite")
        self._remove(path)
        start = time.perf_counter()
        cache = {"cache_mb": self.cache_mb} if self.cache_mb is not None else {}
        if self.encrypt:
            # A fresh random passphrase per history; it lives only in this process.
            vault = SQLiteMemoryVault(str(path), passphrase=secrets.token_urlsafe(32), auto_gate=self.admission_gate,
                                      memory_security=self.memory_security, **cache)
        else:
            vault = SQLiteMemoryVault(str(path), allow_plaintext=True, auto_gate=self.admission_gate, **cache)
        by_uid: dict[str, Unit] = {}
        items = []
        for unit in units:
            if not unit.text.strip():
                continue
            by_uid[unit.uid] = unit
            items.append({"category": "history", "key": unit.uid, "content": unit.text, "scope": "eval",
                          "epistemic_state": "verified", "metadata": {"session": unit.session, "date": unit.date}})
        errors = 0
        for i in range(0, len(items), 500):
            batch = items[i:i + 500]
            try:
                vault.put_batch(batch)
            except Exception:  # noqa: BLE001 - retry one by one so a single bad unit costs only itself
                for item in batch:
                    try:
                        vault.put_batch([item])
                    except Exception:  # noqa: BLE001 - counted in ingest_errors
                        errors += 1
                        by_uid.pop(item["key"], None)
        # --dense embeds the stored units, like Kibisis before --resolve-dates changes what the reader sees.
        embedded = self._dense.add(history_id, list(by_uid.values()), reset=True) if self._dense else {}
        if self.resolve_dates:  # after ingest: Kibisis stores and searches the turns as they were said
            units = [self._dated(u) for u in units]
            by_uid.update({u.uid: u for u in units if u.uid in by_uid})
        self._open[history_id] = (vault, path, by_uid)
        # Units in the order the full-context arm renders them: a passed-through history gets the same prompt.
        self._history[history_id] = sorted(units, key=lambda u: u.order)
        self._sizes[history_id] = {}
        self._bags[history_id] = {}
        self._rank_cache.pop(history_id, None)
        if self.window > 0 or self.pair_window > 0:
            self._messages[history_id] = _Messages(units, self._enc)
        # Fit-aware routing (harpe 0.1.0a5+), in the reader's tokens: a history under the threshold goes whole.
        decision = route_by_fit((unit.rendered for unit in self._history[history_id]), self.passthrough_under,
                                self._reader_tokens)
        self._whole[history_id] = decision.whole_tokens if decision.route is ContextRoute.WHOLE else None
        return {"units": len(by_uid), "ingest_errors": errors,
                "ingest_ms": round((time.perf_counter() - start) * 1000, 1), **embedded}

    def add(self, history_id: str, units: list[Unit]) -> dict[str, Any]:
        """Ingest more units into an open history. LongMemEval-V2 inserts its haystack one trajectory at a time,
        so the index is built while inserting and a query only searches."""
        vault, _, by_uid = self._open[history_id]
        start = time.perf_counter()
        items = []
        for unit in units:
            if not unit.text.strip():
                continue
            by_uid[unit.uid] = unit
            items.append({"category": "history", "key": unit.uid, "content": unit.text, "scope": "eval",
                          "epistemic_state": "verified", "metadata": {"session": unit.session, "date": unit.date}})
        errors = 0
        for i in range(0, len(items), 500):
            batch = items[i:i + 500]
            try:
                vault.put_batch(batch)
            except Exception:  # noqa: BLE001 - retry one by one so a single bad unit costs only itself
                for item in batch:
                    try:
                        vault.put_batch([item])
                    except Exception:  # noqa: BLE001 - counted in ingest_errors
                        errors += 1
                        by_uid.pop(item["key"], None)
        embedded = (self._dense.add(history_id, [by_uid[k] for k in dict.fromkeys(i["key"] for i in items)
                                                 if k in by_uid]) if self._dense else {})
        if self.resolve_dates:
            units = [self._dated(u) for u in units]
            by_uid.update({u.uid: u for u in units if u.uid in by_uid})
        self._history[history_id] = sorted(self._history[history_id] + list(units), key=lambda u: u.order)
        self._whole[history_id] = None  # passthrough applies only to histories opened whole
        self._rank_cache.pop(history_id, None)
        return {"units": len(items) - errors, "ingest_errors": errors,
                "ingest_ms": round((time.perf_counter() - start) * 1000, 1), **embedded}

    @staticmethod
    def _dated(unit: Unit) -> Unit:
        """The unit as the reader sees it with --resolve-dates: relative dates resolved against its session date."""
        from harpe import resolve_relative_dates

        text = resolve_relative_dates(unit.text, unit.date)
        if text == unit.text:
            return unit
        return replace(unit, text=text, rendered=resolve_relative_dates(unit.rendered, unit.date),
                       turns=[{**t, "content": resolve_relative_dates(str(t.get("content", "")), unit.date)}
                              for t in unit.turns], meta={**unit.meta, "dated": True})

    @staticmethod
    def _with_conflicts(units: list[Unit], question: str) -> tuple[list[Unit], int]:
        """--surface-conflicts: after each denying sentence that another selected unit contradicts, a note quoting
        the other statement (and its date). Notes are counted with the rendered context, within the budget."""
        from harpe import conflict_note, find_conflicts

        conflicts = find_conflicts({u.uid: u.text for u in units}, query=question)
        if not conflicts:
            return units, 0
        by_uid = {u.uid: u for u in units}
        noted = 0
        for c in conflicts:
            unit = by_uid[c.denied_id]
            if c.denied not in unit.text:
                continue
            note = f"{c.denied} {conflict_note(c, by_uid[c.stated_id].date or None)}"
            by_uid[c.denied_id] = replace(
                unit, text=unit.text.replace(c.denied, note, 1), rendered=unit.rendered.replace(c.denied, note, 1),
                turns=[{**t, "content": str(t.get("content", "")).replace(c.denied, note, 1)} for t in unit.turns],
                meta={**unit.meta, "conflict_note": True})
            noted += 1
        return [by_uid[u.uid] for u in units], noted

    def _size(self, history_id: str, unit: Unit, which: str) -> int:
        cache = self._sizes[history_id].setdefault(which, {})
        size = cache.get(unit.uid)
        if size is None:
            size = cache[unit.uid] = (self._o200k if which == "o200k" else self._heuristic)(unit.rendered)
        return size

    def _search(self, vault: Any, by_uid: dict[str, Unit], terms: list[str], per_term: int, limit: int,
                scores: dict[str, float], weight: float = 1.0) -> tuple[int, int, bool]:
        """Add Kibisis BM25 scores (higher is better) to `scores`. Returns hits, searches, and whether a
        search filled its limit (so a wider one could find more)."""
        if not terms:
            return 0, 0, False
        # Keys-only search (kibisis 0.1.0a8+): the harness holds every unit's text, so opening (and, in an
        # encrypted vault, decrypting) each result would only cost time.
        wf_kw = {"word_forms": True} if self.word_forms else {}
        if self.planner == "any":
            groups = [vault.search_keys(" ".join(terms), scope="eval", limit=limit, include_unverified=True,
                                        match="any", **wf_kw)]
            full = len(groups[0]) >= limit
        else:
            groups = [vault.search_keys(term, scope="eval", limit=per_term, include_unverified=True, **wf_kw)
                      for term in terms]
            full = any(len(g) >= per_term for g in groups)
        hits = 0
        for results in groups:
            for res in results:
                key = res.key
                if key in by_uid:
                    # FTS5 ranks by BM25 as a negative number; summing per-word scores gives the
                    # BM25 score of an OR query over the content words.
                    scores[key] = scores.get(key, 0.0) + weight * max(0.0, -float(res.rank_score))
                    hits += 1
        return hits, len(groups), full

    def _bridge_terms(self, by_uid: dict[str, Unit], scores: dict[str, float], asked: list[str]) -> list[str]:
        """Names in the top hits that the question does not use: the second hop of a 2-hop question."""
        top = sorted(scores.items(), key=lambda kv: (-kv[1], by_uid[kv[0]].order))[: self.bridge]
        counts: dict[str, int] = {}
        for uid, _ in top:
            for word in keyword_terms(" ".join(_NAME.findall(by_uid[uid].text))):
                if word not in asked:
                    counts[word] = counts.get(word, 0) + 1
        return [w for w, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))][:BRIDGE_TERMS]

    def _bag(self, history_id: str, unit: Unit) -> frozenset:
        bags = self._bags[history_id]
        bag = bags.get(unit.uid)
        if bag is None:
            bag = bags[unit.uid] = frozenset(keyword_terms(unit.text))
        return bag

    def _episode_scores(self, history_id: str, scores: dict[str, float], by_uid: dict[str, Unit],
                        terms: list[str], *, expand_history: bool) -> dict[str, float]:
        """Re-score candidates with user-turn BM25, session-level coherence and an 80-token conversational envelope."""
        history = [u for u in self._history[history_id] if u.uid in by_uid]
        if not history:
            return dict(scores)
        info = self._rank_cache.get(history_id)
        if info is None:
            has_ua = (any(tr.get("role") == "user" for u in history[:8] for tr in u.turns)
                      and any(tr.get("role") == "assistant" for u in history[:8] for tr in u.turns))
            u_words: dict[str, list[str]] = {}
            u_sets: dict[str, frozenset[str]] = {}
            if has_ua:
                for u in history:
                    utxt = " ".join(str(tr.get("content", "")) for tr in u.turns if tr.get("role") == "user").lower()
                    uw = _WORD.findall(utxt) if utxt else []
                    u_words[u.uid] = uw
                    u_sets[u.uid] = frozenset(uw)
            u_lens = [len(v) for v in u_words.values() if v]
            sess_cnt = Counter(u.session for u in history)
            info = self._rank_cache[history_id] = {
                "has_ua": has_ua,
                "u_words": u_words,
                "u_sets": u_sets,
                "avg_ul": (sum(u_lens) / len(u_lens)) if u_lens else 1.0,
                "sess_cnt": sess_cnt,
            }

        has_ua = info["has_ua"]
        base = {uid: (0.65 * sc if has_ua else sc) for uid, sc in scores.items()}

        if has_ua and terms:
            u_words = info["u_words"]
            u_sets = info["u_sets"]
            avg_ul = info["avg_ul"]
            n_units = max(1, len(history))
            idf: dict[str, float] = {}
            for t in terms:
                df = sum(1 for u in history if any(w.startswith(t) for w in u_sets[u.uid]))
                idf[t] = math.log(1.0 + (n_units - df + 0.5) / (df + 0.5))
            targets = [u.uid for u in history] if expand_history else list(base.keys())
            for uid in targets:
                uw = u_words.get(uid)
                if uw:
                    tf: dict[str, int] = {}
                    for w in uw:
                        for t in terms:
                            if w.startswith(t):
                                tf[t] = tf.get(t, 0) + 1
                    if tf:
                        norm = 1.2 * (0.25 + 0.75 * len(uw) / avg_ul)
                        ubm = sum(idf[t] * cnt * 2.2 / (cnt + norm) for t, cnt in tf.items())
                        base[uid] = base.get(uid, 0.0) + ubm

        sess_cnt = info["sess_cnt"]
        sess_scores: dict[str, list[tuple[float, str]]] = {}
        for uid, sc in base.items():
            if sc > 0:
                sess_scores.setdefault(by_uid[uid].session, []).append((sc, uid))
        sess_top3 = {s: sorted(lst, reverse=True)[:4] for s, lst in sess_scores.items()}
        for uid in list(base):
            s = by_uid[uid].session
            others = [sc for sc, ouid in sess_top3.get(s, ()) if ouid != uid][:3]
            if others:
                base[uid] += 0.35 * (sum(others) / math.log2(2.0 + sess_cnt[s]))

        tau_tok = 80.0
        expanded = dict(base)
        n_hist = len(history)
        for idx, u in enumerate(history):
            sc = base.get(u.uid, 0.0)
            if sc <= 0:
                continue
            for step in (-1, 1):
                dist = 0
                j = idx + step
                while 0 <= j < n_hist and history[j].session == u.session:
                    nu = history[j]
                    dist += self._size(history_id, nu, "o200k")
                    if dist > 3.0 * tau_tok:
                        break
                    if expand_history or (nu.uid in base):
                        cand = sc * math.exp(-dist / tau_tok)
                        if cand > expanded.get(nu.uid, -1.0):
                            expanded[nu.uid] = cand
                    j += step
        return expanded

    def _rank(self, history_id: str, scores: dict[str, float], by_uid: dict[str, Unit],
              limit: int, terms: list[str] | None = None,
              question: str | None = None) -> list[tuple[str, float]]:
        """(uid, relevance from 0 to 1), best first: BM25 (or strict/episode ranker), recency boost and MMR.
        With --dense the word score is first fused with the embedding score of every unit of the open history."""
        if not scores and self._dense is None:
            return []
        if self.ranker == "bm25":
            adjusted = scores
        else:
            adjusted = self._episode_scores(
                history_id, scores, by_uid, terms or [], expand_history=(self.ranker == "episode")
            )
        if self._dense is not None:
            if question is None:
                raise ValueError("--dense ranks with the question text: _rank(..., question=...)")
            from .dense import fuse

            t0 = time.perf_counter()
            found = self._dense.scores(history_id, question)
            dense = {uid: found.get(uid, 0.0) for uid in by_uid}  # every unit; one with no text scores 0
            adjusted = fuse(adjusted, dense, {uid: by_uid[uid].order for uid in dense}, self.dense_fusion,
                            self.dense_weight)
            self._dense_s += time.perf_counter() - t0
            if not adjusted:
                return []
        if self.recency > 0:
            history = self._history[history_id]
            last = max(1, len(history) - 1)
            position = {u.uid: i / last for i, u in enumerate(history)}
            adjusted = {uid: s * (1.0 + self.recency * position.get(uid, 0.0)) for uid, s in adjusted.items()}
        ranked = sorted(adjusted.items(), key=lambda kv: (-kv[1], by_uid[kv[0]].order))[:limit]
        top = ranked[0][1] if ranked[0][1] > 0 else 1.0
        ranked = [(uid, s / top) for uid, s in ranked]
        if self.mmr > 0 and len(ranked) > 2:
            # Maximal marginal relevance: relevance minus `mmr` x the highest word overlap (Jaccard) with an
            # entry already taken, so near-duplicates drop below distinct matches.
            index = {uid: i for i, (uid, _) in enumerate(ranked)}
            pool = dict(ranked)
            overlap = {uid: 0.0 for uid in pool}
            order: list[tuple[str, float]] = []
            while pool:
                uid = max(pool, key=lambda u: (pool[u] - self.mmr * overlap[u], -index[u]))
                value = pool.pop(uid) - self.mmr * overlap.pop(uid)
                order.append((uid, max(0.0, value)))
                bag = self._bag(history_id, by_uid[uid])
                for other in pool:
                    theirs = self._bag(history_id, by_uid[other])
                    union = len(bag | theirs)
                    if union:
                        overlap[other] = max(overlap[other], len(bag & theirs) / union)
            ranked = order
        return ranked

    def _pack(self, history_id: str, ranked: list[tuple[str, float]], by_uid: dict[str, Unit], question: str,
              budget: int | None = None):
        from harpe import ContextItem

        budget = self.budget if budget is None else budget
        items = []
        if self.pair_window > 0 and history_id in self._messages:
            msg_helper = self._messages[history_id]
            terms = keyword_terms(question)
            weights = {w: msg_helper.idf(w) for w in terms}
            cands = []
            for rank, (uid, unit_rel) in enumerate(ranked):
                unit = by_uid[uid]
                for p_idx, rendered, m25, turns in msg_helper.pair_items(unit, self.pair_window, weights):
                    tok_count = len(self._enc.encode(rendered, disallowed_special=()))
                    cands.append((f"{uid}#p{p_idx}", rendered, tok_count, unit_rel, m25, rank, unit.timestamp, turns))
            top_m25 = max((c[4] for c in cands), default=0.0)
            for cid, rendered, tok_count, unit_rel, m25, rank, ts, turns in cands:
                norm_m25 = m25 / top_m25 if top_m25 > 0 else 0.0
                rel = unit_rel if self.scoring == "kib" else norm_m25 if self.scoring == "m25" else 0.5 * unit_rel + 0.5 * norm_m25
                prio = 1 + min(99, max(0, round(99 * (1 - rel))))
                items.append(ContextItem(
                    id=cid, content=rendered, token_count=tok_count,
                    priority=prio, created_at=ts,
                    metadata={"relevance": rel, "rank": rank, "turns": turns}))
            pack_budget = max(1000, budget - len(items) * 2)
        elif self.window > 0 and history_id in self._messages:
            msg_helper = self._messages[history_id]
            terms = keyword_terms(question)
            weights = {w: msg_helper.idf(w) for w in terms}
            for rank, (uid, relevance) in enumerate(ranked):
                unit = by_uid[uid]
                msg_items = msg_helper.items(unit, self.window, weights)
                prio = 1 + min(99, max(0, round(99 * (1 - relevance))))
                for j, (turn, shown, rendered) in enumerate(msg_items):
                    tok_count = len(self._enc.encode(rendered, disallowed_special=()))
                    items.append(ContextItem(
                        id=f"{uid}#{j}", content=rendered, token_count=tok_count,
                        priority=prio, created_at=unit.timestamp,
                        metadata={"relevance": relevance, "rank": rank, "turn": j, "uid": uid,
                                  "turns": [{"role": turn.get("role", "user"), "content": shown}]}))
            pack_budget = min(budget, 7900)
        else:
            return self._pack_rounds(history_id, ranked, by_uid, question, budget)
        return self._synthesize(items, pack_budget, question)

    def _pack_rounds(self, history_id: str, ranked: list[tuple[str, float]], by_uid: dict[str, Unit], question: str,
                     budget: int | None = None):
        """The round packer: one item per ranked unit, a whole round. It packs an arm with no --pair-window or
        --window (the control), and under --max-items-from-rounds it counts N_q for a windowed arm."""
        from harpe import ContextItem

        budget = self.budget if budget is None else budget
        items = []
        for rank, (uid, relevance) in enumerate(ranked):
            unit = by_uid[uid]
            # Priorities run 1 (most relevant) to 100. Harpe pins priority-0 items past the budget.
            items.append(ContextItem(
                id=uid, content=unit.rendered, token_count=self._size(history_id, unit, self.counter),
                priority=1 + min(99, max(0, round(99 * (1 - relevance)))),
                created_at=unit.timestamp, metadata={"relevance": relevance, "rank": rank}))
        return self._synthesize(items, budget, question)

    def _synthesize(self, items: list, pack_budget: int, question: str):
        from harpe import TokenBudget

        if not items:
            return None, 0
        report = self._engine.synthesize(items, TokenBudget(total_budget=pack_budget), policy=self._policy,
                                         query=question)
        return report, len(items)

    def _unit(self, item, by_uid: dict[str, Unit]) -> Unit:
        """The unit a packed item stands for; under --pair-window or --window, one item of its unit, carrying the
        turns it packed (each under its own role, a cut message as its window) for a reader that renders turns."""
        turns = [dict(t) for t in item.metadata.get("turns") or []]
        if self.pair_window > 0:
            uid, _, p = item.id.partition("#p")
            base, p = by_uid[uid], int(p or 0)
            return Unit(uid=item.id, session=base.session, order=(*base.order, p), date=base.date, text=item.content,
                        rendered=item.content, turns=turns,
                        meta={**base.meta, "parent_uid": uid, "pair_index": p, "pair_window": True})
        if self.window <= 0:
            return by_uid[item.id]
        uid, _, j = item.id.partition("#")
        base, j = by_uid[uid], int(j or 0)
        return Unit(uid=item.id, session=base.session, order=(*base.order, j), date=base.date, text=item.content,
                    rendered=item.content, turns=turns,
                    meta={**base.meta, "parent_uid": uid, "turn_index": j, "window": True})

    def _chosen(self, report, by_uid: dict[str, Unit], question: str) -> tuple[list[Unit], int]:
        chosen = sorted((self._unit(i, by_uid) for i in report.included_items), key=lambda u: u.order) if report else []
        return self._with_conflicts(chosen, question) if self.surface_conflicts else (chosen, 0)

    def _chosen_rounds(self, report, by_uid: dict[str, Unit], question: str) -> tuple[list[Unit], int]:
        """_chosen for a pack of the round packer: each packed item a whole unit, whatever this arm packs."""
        chosen = sorted((by_uid[i.id] for i in report.included_items), key=lambda u: u.order) if report else []
        return self._with_conflicts(chosen, question) if self.surface_conflicts else (chosen, 0)

    def _fit(self, history_id: str, ranked: list[tuple[str, float]], by_uid: dict[str, Unit], question: str, report,
             render: Render | None, rounds: bool = False):
        """The units a pack hands the reader: (report, consumed, chosen, notes, reserved, dropped). Harpe packs item
        sizes; the reader gets the rendered context, separators and headers included. Count that, and when it is
        over the budget pack again with the measured overhead set aside, then drop the least relevant unit while it
        is still over. rounds=True fits a pack of the round packer the same way."""
        pack, chosen_of = (self._pack_rounds, self._chosen_rounds) if rounds else (self._pack, self._chosen)
        consumed = int(report.consumed_tokens) if report else 0
        chosen, notes = chosen_of(report, by_uid, question)
        reserved = dropped = 0
        if render:
            count = self._o200k if self.counter == "o200k" else self._heuristic
            joined = count(render(chosen))
            if joined > self.budget > joined - consumed:
                reserved = joined - consumed
                report, _ = pack(history_id, ranked, by_uid, question, self.budget - reserved)
                consumed = int(report.consumed_tokens) if report else 0
                chosen, notes = chosen_of(report, by_uid, question)
                joined = count(render(chosen))
            rank = {uid: i for i, (uid, _) in enumerate(ranked)}
            while chosen and joined > self.budget:
                last = max(chosen, key=lambda u: rank[u.meta.get("parent_uid", u.uid)])
                chosen.remove(last)
                consumed -= self._size(history_id, last, self.counter)
                dropped += 1
                joined = count(render(chosen))
        return report, consumed, chosen, notes, reserved, dropped

    def _two_pass(self, report, chosen: list[Unit], question: str) -> tuple[list[Unit], dict[str, Any]]:
        """--pack two-pass: telarch P14.3's rule as the kibisis-vault plugin applies it, over the rounds packed for
        the reader. Each packed round starts as its index row: its title, the uid Kibisis stores it under, and its
        description, first_sentence of its stored text ("- [uid] description"; the title alone without one). The
        rows the question names, its turn scaffolding removed, are requested in the order it names them, and Harpe's
        TwoPassBuild brings each in whole while the budget holds it (a row costs its row until it expands, then its
        round). The selection does not change."""
        from harpe import ContextItem
        from harpe.two_pass import TwoPassBuild
        from kibisis.okf.export import first_sentence, named_rows

        count = self._o200k if self.counter == "o200k" else self._heuristic
        units = {u.uid: u for u in chosen}
        # _fit and the caps drop units without repacking: the rows are the report's items still chosen.
        rows = [item for item in report.included_items if item.id in units] if report is not None else []
        index: dict[str, str] = {}
        descriptions = {}
        for item in rows:
            description = first_sentence(units[item.id].text)
            index[item.id] = f"- [{item.id}] {description}" if description else f"- [{item.id}]"
            descriptions[item.id] = ContextItem(id=item.id, content=index[item.id], priority=item.priority,
                                                token_count=count(index[item.id]))
        stats: dict[str, Any] = {"rows_pass1": 0, "named": 0, "rows_expanded": 0, "expansions_refused": 0,
                                 "expanded": [], "used_tokens": 0, "budget_tokens": int(self.budget)}
        if not rows:
            return chosen, stats
        build = TwoPassBuild(report.model_copy(update={"included_items": rows}), descriptions=descriptions,
                             budget_tokens=int(self.budget))
        keys = [u.uid for u in sorted(chosen, key=lambda u: u.order) if u.uid in index]
        named = named_rows(strip_turn_scaffolding(question), keys)
        for i in named:
            build.request(keys[i])
        stats.update(rows_pass1=build.rows_pass1, named=len(named), rows_expanded=build.rows_expanded,
                     expansions_refused=build.expansions_refused, expanded=list(build.expanded_ids),
                     used_tokens=build.used_tokens)
        return [replace(u, index_row=index[u.uid]) if u.uid in index and not build.is_expanded(u.uid) else u
                for u in chosen], stats

    def recall(self, history_id: str, question: str, render: Render | None = None) -> Recall:
        vault, _, by_uid = self._open[history_id]
        whole = self._whole.get(history_id)
        if whole is not None:
            # Small enough to hand over whole: exactly the units and order the full-context arm uses. This route is
            # bounded by --passthrough-under, not the budget; joined_tokens_o200k records what the reader got.
            units = list(self._history[history_id])
            notes = 0
            if self.surface_conflicts:
                units, notes = self._with_conflicts(units, question)
            stats = {"passthrough": True, "selected": len(units), "units_total": len(units), "conflict_notes": notes,
                     "dated_units": sum(1 for u in units if u.meta.get("dated")),
                     "context_tokens": whole, "context_tokens_o200k": whole}
            if render:
                stats["joined_tokens_o200k"] = self._o200k(render(units))
            return Recall(units, stats)
        terms = keyword_terms(question)
        per_term, limit = self.per_term, self.candidates
        widened = hits = searches = 0
        search_s = rank_s = harpe_s = 0.0
        bridge_terms: list[str] = []
        self._dense_s = 0.0
        while True:
            t0 = time.perf_counter()
            scores: dict[str, float] = {}
            hits, searches_now, full = self._search(vault, by_uid, terms, per_term, limit, scores)
            searches += searches_now
            if self.bridge and scores:
                bridge_terms = self._bridge_terms(by_uid, scores, terms)
                more, n, _ = self._search(vault, by_uid, bridge_terms, per_term, limit, scores, weight=BRIDGE_WEIGHT)
                hits += more
                searches += n
            t1 = time.perf_counter()
            ranked = self._rank(history_id, scores, by_uid, limit, terms, question)
            t2 = time.perf_counter()
            report, n_items = self._pack(history_id, ranked, by_uid, question)
            t3 = time.perf_counter()
            search_s += t1 - t0
            rank_s += t2 - t1
            harpe_s += t3 - t2
            consumed = int(report.consumed_tokens) if report else 0
            pack_budget = min(self.budget, 7900) if self.window > 0 else self.budget
            # Candidate floor: while Harpe fills less than `fill_floor` of the budget, widen retrieval, first
            # the per-word limit, then the candidate cut, as long as a wider search can find more.
            grow_terms = self.planner == "fanout" and full and per_term < MAX_PER_TERM
            # With --dense every unit of the history is a candidate, so the cut can bind whatever the search hit.
            grow_limit = ((len(scores) > limit or (self.ranker == "episode" and len(ranked) >= limit)
                           or (self._dense is not None and len(ranked) >= limit)
                           or (self.planner == "any" and full)) and limit < MAX_CANDIDATES)
            if (self.fill_floor <= 0 or consumed >= self.fill_floor * pack_budget or widened >= MAX_WIDEN
                    or not (grow_terms or grow_limit)):
                break
            widened += 1
            if grow_terms:
                per_term = min(MAX_PER_TERM, per_term * 2)
            if grow_limit:
                limit = min(MAX_CANDIDATES, limit * 2)
        report, consumed, chosen, notes, reserved, dropped = self._fit(history_id, ranked, by_uid, question, report,
                                                                       render)
        rounds_s = 0.0
        if self.max_items_from_rounds:
            # N_q: the whole rounds the round packer (the control's packing) selects for this search and ranking at
            # this budget, after its own render fit; the control arm's recall reports the same count as `selected`.
            t4 = time.perf_counter()
            rounds_report, _ = self._pack_rounds(history_id, ranked, by_uid, question)
            cap = len(self._fit(history_id, ranked, by_uid, question, rounds_report, render, rounds=True)[2])
            rounds_s = time.perf_counter() - t4
        else:
            cap = self._cap(history_id)
        capped = 0
        if (cap or self.max_items_from_rounds) and len(chosen) > cap and report is not None:
            # --max-items: keep the `cap` packed items of highest packing relevance (ties: the unit's rank, then
            # order), a subset of what was packed above; the reader's context shrinks with them. N_q may be 0.
            meta = {item.id: item.metadata for item in report.included_items}
            position = {u.uid: k for k, u in enumerate(chosen)}
            best = sorted(chosen, key=lambda u: (-meta[u.uid]["relevance"], meta[u.uid]["rank"], position[u.uid]))
            kept = {u.uid for u in best[:cap]}
            for unit in chosen:
                if unit.uid not in kept:
                    consumed -= self._size(history_id, unit, self.counter)
            capped = len(chosen) - cap
            chosen = [u for u in chosen if u.uid in kept]
        stats = {
            "terms": terms,
            "search_hits": hits,
            "searches": searches,
            "candidates": n_items,
            "selected": len(chosen),
            "context_tokens": consumed,
            "context_tokens_o200k": sum(self._size(history_id, u, "o200k") for u in chosen),
            "context_tokens_heuristic": sum(self._size(history_id, u, "heuristic") for u in chosen),
            "fill": round(consumed / self.budget, 4) if self.budget else None,
            "widened": widened,
            "per_term_used": per_term,
            "candidates_limit_used": limit,
            "pruned": len(report.pruned_items) if report else 0,
            "query_intent": report.query_intent if report else None,
            "dated_units": sum(1 for u in chosen if u.meta.get("dated")),
            "conflict_notes": notes,
            "search_ms": round(search_s * 1000, 2),
            "rank_ms": round(rank_s * 1000, 2),
            "harpe_ms": round(harpe_s * 1000, 2),
        }
        if self.max_items_from_rounds:
            stats["rounds_ms"] = round(rounds_s * 1000, 2)
        if self._dense is not None:
            stats["dense_ms"] = round(self._dense_s * 1000, 2)  # inside rank_ms: question embedding, scores, fusion
        if self.bridge:
            stats["bridge_terms"] = bridge_terms
        if self.passthrough_under:
            stats["passthrough"] = False
        if self.max_items or self.max_items_by_id is not None or self.max_items_from_rounds:
            stats.update(max_items=cap, capped=capped)
        if self.pack == "two-pass":
            # The same selection as index rows, the rounds the question names in full: the context_* counts above
            # stay the selection's; joined_tokens_o200k counts what the reader gets.
            chosen, stats["two_pass"] = self._two_pass(report, chosen, question)
        if render:
            stats.update(joined_tokens_o200k=self._o200k(render(chosen)), fit_reserved=reserved, fit_dropped=dropped)
        return Recall(chosen, stats)

    def close(self, history_id: str) -> None:
        entry = self._open.pop(history_id, None)
        for cache in (self._history, self._whole, self._sizes, self._bags, self._messages, self._rank_cache):
            cache.pop(history_id, None)
        if self._dense is not None:
            self._dense.close(history_id)
        if entry:
            vault, path, _ = entry
            vault.close()
            self._remove(path)


class FullContextMemory:
    """The long-context baseline: the newest units that fit the budget, counted in the reader's own tokens."""

    name = "full-context"

    def __init__(self, *, budget: int = 100_000) -> None:
        self.budget = budget
        self._count = _o200k_counter()
        self._open: dict[str, list[Unit]] = {}

    def config(self) -> dict[str, Any]:
        return {"system": self.name, "budget_tokens": self.budget,
                "truncation": "keep the most recent units whose rendered context fits the budget",
                "token_counter": "tiktoken o200k_base (gpt-4o-mini)"}

    def open(self, history_id: str, units: list[Unit]) -> dict[str, Any]:
        self._open[history_id] = sorted(units, key=lambda u: u.order)
        return {"units": len(units), "ingest_errors": 0, "ingest_ms": 0.0}

    def recall(self, history_id: str, question: str, render: Render | None = None) -> Recall:
        units = self._open[history_id]
        chosen: list[Unit] = []
        used = 0
        for unit in reversed(units):
            size = self._count(unit.rendered)
            if used + size > self.budget:
                break
            chosen.append(unit)
            used += size
        chosen.reverse()
        stats: dict[str, Any] = {}
        if render:
            # The budget then covers the rendered context: drop the oldest units until separators and headers fit.
            joined = self._count(render(chosen))
            while chosen and joined > self.budget:
                over = joined - self.budget
                while chosen and over > 0:
                    size = self._count(chosen.pop(0).rendered)
                    used, over = used - size, over - size
                joined = self._count(render(chosen))
            stats["joined_tokens_o200k"] = joined
        return Recall(chosen, {"selected": len(chosen), "units_total": len(units), "context_tokens": used, **stats,
                               "truncated": len(chosen) < len(units)})

    def close(self, history_id: str) -> None:
        self._open.pop(history_id, None)


class NoMemory:
    name = "none"

    def config(self) -> dict[str, Any]:
        return {"system": self.name}

    def open(self, history_id: str, units: list[Unit]) -> dict[str, Any]:
        return {"units": len(units), "ingest_errors": 0, "ingest_ms": 0.0}

    def recall(self, history_id: str, question: str, render: Render | None = None) -> Recall:
        return Recall([], {"selected": 0, "context_tokens": 0})

    def close(self, history_id: str) -> None:
        return None


class BM25RAGMemory:
    """Standard unencrypted BM25 RAG baseline (matching MemoryAgentBench Table 3 BM25 RAG).
    Chunks/units are indexed into an in-memory SQLite FTS5 table and retrieved in BM25 rank order up to the budget.
    """
    name = "bm25-rag"

    def __init__(self, *, budget: int = 8000) -> None:
        self.budget = budget
        self._count = _o200k_counter()
        self._open: dict[str, dict[str, Any]] = {}

    def config(self) -> dict[str, Any]:
        return {
            "system": self.name,
            "budget_tokens": self.budget,
            "retrieval": "SQLite FTS5 BM25 top-k unencrypted",
            "token_counter": "tiktoken o200k_base",
            "encrypted": False,
            "concurrency_lease": False,
            "audit_ledger": False,
        }

    def open(self, history_id: str, units: list[Unit]) -> dict[str, Any]:
        t0 = time.perf_counter()
        import sqlite3
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE VIRTUAL TABLE fts USING fts5(unit_idx UNINDEXED, content)")
        unit_map = {}
        for idx, u in enumerate(units):
            unit_map[idx] = u
            conn.execute("INSERT INTO fts(unit_idx, content) VALUES (?, ?)", (idx, u.text or u.rendered))
        conn.commit()
        self._open[history_id] = {"conn": conn, "units": unit_map, "unit_list": units}
        return {"units": len(units), "ingest_errors": 0, "ingest_ms": round((time.perf_counter() - t0) * 1000, 2)}

    def recall(self, history_id: str, question: str, render: Render | None = None) -> Recall:
        entry = self._open.get(history_id)
        if not entry:
            return Recall([], {"selected": 0, "context_tokens": 0})
        conn = entry["conn"]
        unit_map = entry["units"]

        terms = keyword_terms(question)
        if not terms:
            terms = _WORD.findall(question.lower())

        chosen_units: list[Unit] = []
        if terms:
            query = " OR ".join(f'"{t}"*' for t in terms if t.isalnum())
            try:
                cur = conn.execute(
                    "SELECT unit_idx, bm25(fts) as rank FROM fts WHERE fts MATCH ? ORDER BY rank ASC LIMIT 50",
                    (query,)
                )
                rows = cur.fetchall()
                candidates = [unit_map[row[0]] for row in rows if row[0] in unit_map]
            except Exception:
                candidates = []
        else:
            candidates = []

        used = 0
        for u in candidates:
            size = self._count(u.rendered)
            if used + size > self.budget:
                break
            chosen_units.append(u)
            used += size

        chosen_units.sort(key=lambda u: u.order)

        stats: dict[str, Any] = {
            "selected": len(chosen_units),
            "units_total": len(entry["unit_list"]),
            "context_tokens": used,
            "encrypted": False,
            "audit_ledger": False,
            "concurrency_lease": False,
        }
        if render:
            joined = self._count(render(chosen_units))
            while chosen_units and joined > self.budget:
                chosen_units.pop(0)
                joined = self._count(render(chosen_units))
            stats["joined_tokens_o200k"] = joined

        return Recall(chosen_units, stats)

    def close(self, history_id: str) -> None:
        entry = self._open.pop(history_id, None)
        if entry:
            entry["conn"].close()


class Mem0LocalMemory:
    """Clean-room local baseline representing Mem0's memory storage pattern:
    Stores dialogue utterances as unencrypted flat facts in SQLite, retrieves top-k hits via keyword match,
    and formats as flat bullet points without knapsack dynamic budgeting or cryptographic auditing.
    """
    name = "mem0-local"

    def __init__(self, *, budget: int = 8000, top_k: int = 15) -> None:
        self.budget = budget
        self.top_k = top_k
        self._count = _o200k_counter()
        self._open: dict[str, dict[str, Any]] = {}

    def config(self) -> dict[str, Any]:
        return {
            "system": self.name,
            "budget_tokens": self.budget,
            "top_k": self.top_k,
            "retrieval": "Mem0-style unencrypted flat fact store (keyword/substring ranking)",
            "token_counter": "tiktoken o200k_base",
            "encrypted": False,
            "concurrency_lease": False,
            "audit_ledger": False,
        }

    def open(self, history_id: str, units: list[Unit]) -> dict[str, Any]:
        t0 = time.perf_counter()
        import sqlite3
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE facts (unit_idx INTEGER, fact TEXT)")
        unit_map = {}
        for idx, u in enumerate(units):
            unit_map[idx] = u
            conn.execute("INSERT INTO facts VALUES (?, ?)", (idx, u.text or u.rendered))
        conn.commit()
        self._open[history_id] = {"conn": conn, "units": unit_map, "unit_list": units}
        return {"units": len(units), "ingest_errors": 0, "ingest_ms": round((time.perf_counter() - t0) * 1000, 2)}

    def recall(self, history_id: str, question: str, render: Render | None = None) -> Recall:
        entry = self._open.get(history_id)
        if not entry:
            return Recall([], {"selected": 0, "context_tokens": 0})
        conn = entry["conn"]
        unit_map = entry["units"]

        terms = [t.lower() for t in keyword_terms(question) if len(t) > 2]
        if not terms:
            terms = [w.lower() for w in _WORD.findall(question) if len(w) > 2]

        cur = conn.execute("SELECT unit_idx, fact FROM facts")
        scored = []
        for idx, fact in cur.fetchall():
            fact_lower = fact.lower()
            score = sum(fact_lower.count(t) for t in terms)
            if score > 0:
                scored.append((score, idx))

        scored.sort(key=lambda s: s[0], reverse=True)
        candidates = [unit_map[idx] for _, idx in scored[:self.top_k] if idx in unit_map]

        chosen_units: list[Unit] = []
        used = 0
        for u in candidates:
            size = self._count(u.rendered)
            if used + size > self.budget:
                break
            chosen_units.append(u)
            used += size

        chosen_units.sort(key=lambda u: u.order)

        stats: dict[str, Any] = {
            "selected": len(chosen_units),
            "units_total": len(entry["unit_list"]),
            "context_tokens": used,
            "encrypted": False,
            "audit_ledger": False,
            "concurrency_lease": False,
        }
        if render:
            joined = self._count(render(chosen_units))
            while chosen_units and joined > self.budget:
                chosen_units.pop(0)
                joined = self._count(render(chosen_units))
            stats["joined_tokens_o200k"] = joined

        return Recall(chosen_units, stats)

    def close(self, history_id: str) -> None:
        entry = self._open.pop(history_id, None)
        if entry:
            entry["conn"].close()


def make_system(name: str, workdir: Path, *, budget: int | None, candidates: int, per_term: int, policy: str,
                admission_gate: bool, encrypt: bool, reader_max_tokens: int = 1024, **telarch: Any) -> MemorySystem:
    """`telarch` takes the round-2 options of TelarchMemory: counter, planner, fill_floor, passthrough_under,
    recency, mmr and bridge, and memory_security (kibisis 0.1.0a8+)."""
    if name == "telarch":
        return TelarchMemory(workdir, budget=budget or 8000, candidates=candidates, per_term=per_term,
                             policy=policy, admission_gate=admission_gate, encrypt=encrypt, **telarch)
    if name == "full-context":
        return FullContextMemory(budget=budget or full_context_budget(reader_max_tokens))
    if name == "none":
        return NoMemory()
    if name == "bm25-rag":
        return BM25RAGMemory(budget=budget or 8000)
    if name == "mem0-local":
        return Mem0LocalMemory(budget=budget or 8000)
    raise ValueError(f"unknown system {name!r}")
