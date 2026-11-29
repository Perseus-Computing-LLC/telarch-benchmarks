"""Local embedding score for the telarch system's candidate ranking (--dense MODEL, off by default).

Every unit of an open history is cut into pieces and embedded on this machine with fastembed (ONNX, CPU); a
question is embedded once and a unit's dense score is the highest cosine similarity among its pieces. The score
is fused with the word score (BM25 or the strict/episode ranker) in `TelarchMemory._rank`.

Nothing here runs unless --dense is given: `memory.py` imports this module only then, and numpy and fastembed
(the `dense` extra) are needed only here. No hosted model or API is involved.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
import time
from collections.abc import Iterable
from importlib import metadata
from pathlib import Path
from typing import Any

import numpy as np

PIECE_WORDS = 200  # a turn over this many words is cut into consecutive windows of this many words
RRF_K = 60
ONNX_THREADS = 8
PIECE_RULE = (f"one piece per turn: its content, stripped (a unit without turns: its stored text); a turn over "
              f"{PIECE_WORDS} whitespace-separated words is cut into consecutive {PIECE_WORDS}-word windows; "
              "a unit's score is the highest cosine similarity among its pieces")
FUSIONS = {
    "weighted": ("every unit of the open history; word score / its maximum + weight x dense score / its maximum "
                 "(cosine below 0 counts as 0)"),
    "rrf": (f"every unit of the open history; 1 / ({RRF_K} + rank by word score, units with a word score above 0 "
            f"only) + 1 / ({RRF_K} + rank by dense score), ranks from 1, ties in chronological order"),
}


def pieces(unit: Any) -> list[str]:
    """The texts embedded for one unit: one per turn, a long turn as consecutive PIECE_WORDS-word windows."""
    turns = [str(t.get("content", "")).strip() for t in unit.turns]
    turns = [t for t in turns if t] or [unit.text.strip()]
    out: list[str] = []
    for text in turns:
        words = text.split()
        if len(words) <= PIECE_WORDS:
            out.append(text)
        else:
            out.extend(" ".join(words[i:i + PIECE_WORDS]) for i in range(0, len(words), PIECE_WORDS))
    return [p for p in out if p]


def fastembed_version() -> str:
    try:
        return metadata.version("fastembed")
    except metadata.PackageNotFoundError:
        return "not installed"


def load_embedder(model: str) -> Any:
    """fastembed's TextEmbedding for `model`: from the local model files when they are there, else fastembed
    downloads them once from the Hugging Face hub."""
    try:
        from fastembed import TextEmbedding
    except ImportError as exc:
        raise ValueError("--dense needs fastembed: install the 'dense' extra (pip install 'telarch-evals[dense]')"
                         ) from exc
    try:
        return TextEmbedding(model, threads=ONNX_THREADS, local_files_only=True)
    except ValueError:  # fastembed: not a supported model name, or its files are not on this machine yet
        return TextEmbedding(model, threads=ONNX_THREADS)


class EmbedCache:
    """Embeddings on disk, one SQLite file per model: (kind, sha256 of the text) -> float32 vector as the model
    returned it. kind is 'p' (passage mode) or 'q' (query mode). A second run over the same texts embeds nothing."""

    def __init__(self, root: Path, model: str) -> None:
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True)
        name = "".join(c if c.isalnum() or c in "-._" else "_" for c in model)
        self.path = root / f"{name}-{hashlib.sha256(model.encode('utf-8')).hexdigest()[:12]}.sqlite"
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, timeout=120, check_same_thread=False)
        self._db.execute("PRAGMA page_size = 16384")  # a new file only: several vectors to a page, none split
        with self._lock, self._db:
            self._db.execute("CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
            self._db.execute("CREATE TABLE IF NOT EXISTS vectors (kind TEXT NOT NULL, sha256 BLOB NOT NULL, "
                             "vector BLOB NOT NULL, PRIMARY KEY (kind, sha256))")
            row = self._db.execute("SELECT value FROM meta WHERE name = 'model'").fetchone()
            if row is None:
                self._db.execute("INSERT INTO meta VALUES ('model', ?)", (model,))
            elif row[0] != model:
                raise ValueError(f"{self.path} holds embeddings of {row[0]!r}, not {model!r}")

    @staticmethod
    def key(text: str) -> bytes:
        return hashlib.sha256(text.encode("utf-8")).digest()

    def get(self, kind: str, keys: list[bytes]) -> dict[bytes, np.ndarray]:
        out: dict[bytes, np.ndarray] = {}
        with self._lock:
            for i in range(0, len(keys), 500):
                part = keys[i:i + 500]
                marks = ",".join("?" * len(part))
                for key, blob in self._db.execute(
                        f"SELECT sha256, vector FROM vectors WHERE kind = ? AND sha256 IN ({marks})", (kind, *part)):
                    out[bytes(key)] = np.frombuffer(blob, dtype=np.float32)
        return out

    def put(self, kind: str, rows: list[tuple[bytes, np.ndarray]]) -> None:
        with self._lock, self._db:
            self._db.executemany("INSERT OR REPLACE INTO vectors VALUES (?, ?, ?)",
                                 [(kind, key, np.asarray(vec, dtype=np.float32).tobytes()) for key, vec in rows])

    def close(self) -> None:
        with self._lock:
            self._db.close()


def _unit_rows(vectors: np.ndarray) -> np.ndarray:
    """Vectors as float64 rows of length 1, so a dot product with a length-1 query is the cosine."""
    rows = np.asarray(vectors, dtype=np.float64)
    norms = np.linalg.norm(rows, axis=1, keepdims=True)
    return rows / np.where(norms > 0, norms, 1.0)


def fuse(word: dict[str, float], dense: dict[str, float], order: dict[str, Any], fusion: str,
         weight: float) -> dict[str, float]:
    """One score per unit in `dense` (every unit of the open history) from its word score and its dense score.
    `order` is each unit's chronological sort key, the tie rule of the rank orderings."""
    if fusion == "weighted":
        word_top = max(word.values(), default=0.0)
        dense_top = max(dense.values(), default=0.0)
        return {uid: ((word.get(uid, 0.0) / word_top) if word_top > 0 else 0.0)
                + weight * ((score / dense_top) if dense_top > 0 else 0.0)
                for uid, score in dense.items()}
    if fusion == "rrf":
        by_word = sorted((uid for uid, s in word.items() if s > 0 and uid in dense),
                         key=lambda uid: (-word[uid], order[uid]))
        by_dense = sorted(dense, key=lambda uid: (-dense[uid], order[uid]))
        out = {uid: 1.0 / (RRF_K + rank) for rank, uid in enumerate(by_dense, 1)}
        for rank, uid in enumerate(by_word, 1):
            out[uid] += 1.0 / (RRF_K + rank)
        return out
    raise ValueError(f"dense fusion must be one of {', '.join(FUSIONS)}")


class DenseIndex:
    """The piece embeddings of every open history of one TelarchMemory, and the dense score of its units for a
    question. `embedder` has fastembed's `passage_embed(texts, batch_size=...)` and `query_embed(text)`."""

    def __init__(self, model: str, cache_root: Path, embedder: Any = None) -> None:
        self.model = model
        self._embedder = embedder
        self._cache = EmbedCache(cache_root, model)
        self._units: dict[str, dict[str, np.ndarray]] = {}  # history -> uid -> its pieces, one row each
        self._stacked: dict[str, tuple[list[str], np.ndarray, np.ndarray]] = {}
        self._asked: dict[str, tuple[str, dict[str, float]]] = {}  # history -> last question and its scores

    def _model(self) -> Any:
        if self._embedder is None:
            self._embedder = load_embedder(self.model)
        return self._embedder

    def _vectors(self, kind: str, texts: list[str]) -> tuple[dict[bytes, np.ndarray], int]:
        """key -> vector for `texts`, embedding (and caching) the ones the cache does not hold."""
        keys = list(dict.fromkeys(EmbedCache.key(t) for t in texts))
        found = self._cache.get(kind, keys)
        missing = {EmbedCache.key(t): t for t in texts if EmbedCache.key(t) not in found}
        if missing:
            model = self._model()
            if kind == "q":
                made: Iterable[Any] = (next(iter(model.query_embed(t))) for t in missing.values())
            else:
                # One text per batch: a vector then never depends on what else was embedded with it.
                made = model.passage_embed(list(missing.values()), batch_size=1)
            fresh = [(key, np.asarray(vec, dtype=np.float32)) for key, vec in zip(missing, made, strict=True)]
            self._cache.put(kind, fresh)
            found.update(fresh)
        return found, len(missing)

    def add(self, history_id: str, units: list[Any], *, reset: bool = False) -> dict[str, Any]:
        """Embed `units` into the history (reset=True: the history starts empty)."""
        start = time.perf_counter()
        store = {} if reset else self._units.get(history_id, {})
        per_unit = [(u.uid, pieces(u)) for u in units]
        found, embedded = self._vectors("p", [p for _, ps in per_unit for p in ps])
        for uid, ps in per_unit:
            if ps:
                store[uid] = _unit_rows(np.stack([found[EmbedCache.key(p)] for p in ps]))
        self._units[history_id] = store
        self._stacked.pop(history_id, None)
        self._asked.pop(history_id, None)
        return {"dense_pieces": sum(len(ps) for _, ps in per_unit), "dense_embedded": embedded,
                "dense_embed_ms": round((time.perf_counter() - start) * 1000, 1)}

    def scores(self, history_id: str, question: str) -> dict[str, float]:
        """uid -> highest cosine similarity of the question with a piece of the unit, floored at 0."""
        asked = self._asked.get(history_id)
        if asked is not None and asked[0] == question:
            return asked[1]
        stacked = self._stacked.get(history_id)
        if stacked is None:
            store = self._units.get(history_id, {})
            uids = list(store)
            if uids:
                starts = np.cumsum([0] + [len(store[uid]) for uid in uids[:-1]])
                stacked = (uids, np.concatenate([store[uid] for uid in uids]), starts)
            else:
                stacked = (uids, np.zeros((0, 1)), np.zeros(0, dtype=np.int64))
            self._stacked[history_id] = stacked
        uids, matrix, starts = stacked
        out: dict[str, float] = {}
        if uids:
            found, _ = self._vectors("q", [question])
            query = _unit_rows(found[EmbedCache.key(question)][None, :])[0]
            best = np.maximum.reduceat(matrix @ query, starts)
            out = {uid: max(0.0, float(s)) for uid, s in zip(uids, best, strict=True)}
        self._asked[history_id] = (question, out)
        return out

    def close(self, history_id: str) -> None:
        for cache in (self._units, self._stacked, self._asked):
            cache.pop(history_id, None)
