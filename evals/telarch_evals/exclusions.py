"""--exclude-ids: a fixed list of BEAM question ids that a run drops before it starts.

A list is a JSON file: an object with an `items` list of objects that each have an `id`, or a plain list of id
strings. An id is a BEAM row id, `<size>/<conversation>/<ability>/<index>` (e.g. `100K/2/abstention/0`). A file
with an id that does not parse, a duplicate id or no ids is refused. The option is off by default. A run that uses
it records the file name, its SHA-256, how many ids it lists and how many of the run's questions it dropped in the
manifest config (`exclude_ids`), so a run with a list and one without it never resume into each other.

Shipped list, usable by name (`--exclude-ids supermemory-20261208`):

  supermemory-20261208   data/beam_defects_supermemory_20261208.json
                         sha256 f931ab85d5b93820084860abd5cbc82f1e701375da17217ee6b8b3ee00157ae7
                         The 58 BEAM questions Supermemory reported as defective on 2026-12-08
                         (https://supermemory.ai/blog/beam-benchmark-bugs/): 9 at 100K, 20 at 500K, 22 at 1M and
                         7 at 10M; id, ability and defect kind only, no question or chat text.

A holdout run (`--partition holdout`) drops ids only under a pre-registration that names the list: its JSON must
carry `exclude_ids_sha256` equal to the file's SHA-256, and a pre-registration that names a list is refused for a
run without that list.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .official import BEAM_ABILITIES
from .sources import BEAM_SIZES

SUPERMEMORY_20261208 = "supermemory-20261208"
SHIPPED = {SUPERMEMORY_20261208: "beam_defects_supermemory_20261208.json"}
SHIPPED_SHA256 = {SUPERMEMORY_20261208: "f931ab85d5b93820084860abd5cbc82f1e701375da17217ee6b8b3ee00157ae7"}

_ID = re.compile(r"(?P<size>[^/\s]+)/(?P<conversation>[^/\s]+)/(?P<ability>[^/\s]+)/(?P<index>0|[1-9][0-9]*)")


def shipped_path(name: str) -> Path:
    return Path(__file__).parent / "data" / SHIPPED[name]


def parse_id(value: Any) -> tuple[str, str, str, int]:
    """(size, conversation, ability, index) of a BEAM row id; ValueError when it is not one."""
    match = _ID.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise ValueError(f"{value!r} is not <size>/<conversation>/<ability>/<index>")
    if match["size"] not in BEAM_SIZES:
        raise ValueError(f"{value!r}: {match['size']!r} is not a BEAM size ({', '.join(BEAM_SIZES)})")
    if match["ability"] not in BEAM_ABILITIES:
        raise ValueError(f"{value!r}: {match['ability']!r} is not a BEAM ability")
    return match["size"], match["conversation"], match["ability"], int(match["index"])


@dataclass(frozen=True)
class Exclusion:
    ids: frozenset[str]
    sha256: str
    name: str          # the file name, or the shipped list's name

    def for_size(self, size: str) -> frozenset[str]:
        return frozenset(i for i in self.ids if i.split("/", 1)[0] == size)

    def config(self, excluded: int) -> dict[str, Any]:
        return {"file": self.name, "sha256": self.sha256, "listed": len(self.ids), "excluded": int(excluded)}


def load(spec: str | Path) -> Exclusion:
    """The list a --exclude-ids value names (a shipped name or a file path), or SystemExit."""
    shipped = str(spec) in SHIPPED
    path = shipped_path(str(spec)) if shipped else Path(spec)
    try:
        data = path.read_bytes()
    except OSError as exc:
        names = ", ".join(SHIPPED)
        raise SystemExit(f"--exclude-ids {spec}: not a readable file or a shipped list ({names}): {exc}") from None
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SystemExit(f"--exclude-ids {spec}: not a JSON file ({exc})") from None
    if isinstance(doc, dict):
        items = doc.get("items")
        if not isinstance(items, list):
            raise SystemExit(f"--exclude-ids {spec}: a JSON object needs an `items` list")
        ids = []
        for n, item in enumerate(items):
            if not (isinstance(item, dict) and "id" in item):
                raise SystemExit(f"--exclude-ids {spec}: item {n} is not an object with an `id`")
            ids.append(item["id"])
    elif isinstance(doc, list):
        ids = doc
    else:
        raise SystemExit(f"--exclude-ids {spec}: expected a JSON object with `items` or a list of ids")
    if not ids:
        raise SystemExit(f"--exclude-ids {spec}: lists no ids")
    for value in ids:
        try:
            parse_id(value)
        except ValueError as exc:
            raise SystemExit(f"--exclude-ids {spec}: {exc}") from None
    if len(set(ids)) != len(ids):
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        raise SystemExit(f"--exclude-ids {spec}: listed more than once: {', '.join(dupes)}")
    digest = hashlib.sha256(data).hexdigest()
    if shipped and digest != SHIPPED_SHA256[str(spec)]:
        raise SystemExit(f"--exclude-ids {spec}: the shipped file's SHA-256 is {digest}, not the documented "
                         f"{SHIPPED_SHA256[str(spec)]}")
    return Exclusion(frozenset(ids), digest, str(spec) if shipped else path.name)


def check_prereg(prereg: Path | None, which: str | None, exclusion: Exclusion | None) -> None:
    """A holdout run drops ids only when its pre-registration names the list, and only the list it names."""
    if which != "holdout" or prereg is None:
        return
    doc = json.loads(Path(prereg).read_text("utf-8"))   # holdout.plan has already read and checked it
    named = doc.get("exclude_ids_sha256") if isinstance(doc, dict) else None
    have = exclusion.sha256 if exclusion else None
    if named == have:
        return
    if exclusion is None:
        raise SystemExit(f"--holdout-prereg {prereg}: names an exclusion list (exclude_ids_sha256 {named}); run "
                         "with --exclude-ids and that list")
    if named is None:
        raise SystemExit(f"--exclude-ids on a holdout run: the pre-registration {prereg} does not name the list "
                         f"(add exclude_ids_sha256 {have} before the read, or run without --exclude-ids)")
    raise SystemExit(f"--exclude-ids on a holdout run: the pre-registration {prereg} names exclude_ids_sha256 "
                     f"{named}, not this list's {have}")
