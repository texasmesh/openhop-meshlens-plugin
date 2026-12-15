"""More channel names (docs/DESIGN.md Revision 5, N1-N6): the bundled name table, names
derived from region names, the in-memory sample buffer and the short-name search.

What this module may hold, and for how long (N5, amending L1/L4): ``SampleBuffer`` keeps
up to SAMPLES_PER_HASH recent GRP_TXT payloads per channel hash byte, at most
SAMPLES_KEEP_S old, **in process memory only**. Nothing here writes a payload to the
store, runtime.json, the mailbox or a log line, and a payload is only ever handed to
meshkit's ``probe_group_text``, which answers ``(ok, tags)`` and never the text or the
sender. After a restart the buffer is empty until the first poll refills it.

The search (N4) keeps only a cursor in the store's ``poll_state``: a version, the name
length it is on, an index and how many names it found. Candidate names it tries are
never stored; only a name that opened at least one sample gets a ``channel_names`` row.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from . import constants as C
from ._vendor.meshkit import channels

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent / "data"
SOURCE_LIST, SOURCE_REGION, SOURCE_SEARCH = "list", "region", "search"
_HEX2 = frozenset("%02x" % i for i in range(256))


def secret_of(name: str) -> bytes:
    """meshkit's ``hashtag_secret`` for a name already known to be valid (the search and
    the table script need the bare hashlib form; tests check the two agree)."""
    return hashlib.sha256(name.encode("ascii")).digest()[:16]


def hash_byte(secret: bytes) -> int:
    """meshkit's ``channel_hash_byte`` for a 16-byte hashtag secret."""
    return hashlib.sha256(secret).digest()[0]


def valid_name(name: Any) -> bool:
    return type(name) is str and C.CHANNEL_NAME_RE.fullmatch(name) is not None


def case_variants(name: str) -> list[str]:
    """N1: a name as given and lowercased (one entry when they are the same)."""
    low = name.lower()
    return [name] if low == name else [name, low]


# ---------------------------------------------------------------- N2: the name table

class NameTable:
    """meshlens/data/channel_table.json: hash byte -> names with that byte (N2)."""

    def __init__(self, by_hash: Optional[dict[int, tuple[str, ...]]] = None, digest: str = ""):
        self._by_hash = by_hash or {}
        self.count = sum(len(v) for v in self._by_hash.values())
        self.digest = digest  # changes when the table does: the history retest runs again

    def names_for(self, h: int) -> tuple[str, ...]:
        return self._by_hash.get(h, ())

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "NameTable":
        """Never raises: a missing or unreadable table is an empty one (and a warning)."""
        path = path or DATA_DIR / C.CHANNEL_TABLE_FILE
        try:
            raw = path.read_bytes()
            data = json.loads(raw)
            if not isinstance(data, dict) or data.get("version") != C.CHANNEL_TABLE_VERSION \
                    or not isinstance(data.get("by_hash"), dict):
                raise ValueError("unexpected shape")
            by_hash: dict[int, tuple[str, ...]] = {}
            for key, names in data["by_hash"].items():
                if key not in _HEX2 or not isinstance(names, list):
                    raise ValueError("unexpected shape")
                by_hash[int(key, 16)] = tuple(n for n in names if valid_name(n))
        except (OSError, ValueError):
            logger.warning("the channel name table is missing or unreadable; using none")
            return cls()
        return cls(by_hash, hashlib.sha256(raw).hexdigest()[:16])


# ---------------------------------------------------------------- N3: region names

def region_derived(region: str) -> list[str]:
    """N3: ``#us-tx-austin`` -> the region itself, each ``-`` part (``#us``, ``#tx``,
    ``#austin``) and every run of adjacent parts joined with ``-`` and with nothing
    (``#us-tx``, ``#ustx``, ``#tx-austin``, ``#txaustin``, ``#ustxaustin``). Only valid
    channel names, each once, in that order."""
    out: list[str] = []

    def add(name: str) -> None:
        if valid_name(name) and name not in out:
            out.append(name)
    add(region)
    parts = [p for p in region.lstrip("#").split("-") if p]
    for p in parts:
        add("#" + p)
    for size in range(2, len(parts) + 1):
        for i in range(len(parts) - size + 1):
            run = parts[i:i + size]
            add("#" + "-".join(run))
            add("#" + "".join(run))
    return out


# ---------------------------------------------------------------- N5: samples

class SampleBuffer:
    """Recent GRP_TXT payloads by hash byte, in process memory only (N5). Thread-safe:
    the poll adds, the search reads a snapshot."""

    def __init__(self, per_hash: int = C.SAMPLES_PER_HASH, keep_s: float = C.SAMPLES_KEEP_S):
        self._per_hash, self._keep_s = per_hash, keep_s
        self._lock = threading.Lock()
        self._by_hash: dict[int, list[tuple[float, str, bytes]]] = {}

    def __repr__(self) -> str:  # never the payloads
        return "<SampleBuffer %d samples>" % len(self)

    def __len__(self) -> int:
        with self._lock:
            return sum(len(v) for v in self._by_hash.values())

    def prune(self, now: float) -> None:
        with self._lock:
            self._prune(now)

    def add(self, h: int, packet_hash: str, ts: float, payload: bytes, now: float) -> None:
        with self._lock:
            rows = self._by_hash.setdefault(h, [])
            if any(r[1] == packet_hash for r in rows):
                return  # a relay copy: one packet
            rows.append((ts, packet_hash, payload))
            rows.sort(key=lambda r: (r[0], r[1]))
            del rows[:-self._per_hash]  # bounded: 256 bytes x per_hash; age is cut on read

    def _prune(self, now: float) -> None:
        cut = now - self._keep_s
        for h in list(self._by_hash):
            rows = [r for r in self._by_hash[h] if r[0] >= cut]
            if rows:
                self._by_hash[h] = rows
            else:
                del self._by_hash[h]

    def snapshot(self, hashes: Optional[Iterable[int]], now: float
                 ) -> dict[int, list[tuple[str, float, bytes]]]:
        """{hash byte: [(packet_hash, ts, payload)]} for ``hashes`` (all when None)."""
        with self._lock:
            self._prune(now)
            keys = self._by_hash.keys() if hashes is None else \
                [h for h in hashes if h in self._by_hash]
            return {h: [(p, t, b) for t, p, b in self._by_hash[h]] for h in keys}

    def packet_hashes(self) -> set[str]:  # after a prune: only the samples still kept
        with self._lock:
            return {r[1] for rows in self._by_hash.values() for r in rows}


# ---------------------------------------------------------------- N4: the search

# (length label, alphabet, name lengths): #[a-z0-9]{1,4}, then #[a-z0-9-_]{5}.
_PHASES = ((4, C.SEARCH_ALPHABET_4, (1, 2, 3, 4)), (5, C.SEARCH_ALPHABET_5, (5,)))


def phase_total(length: int) -> int:
    _, alpha, lengths = next(p for p in _PHASES if p[0] == length)
    return sum(len(alpha) ** n for n in lengths)


def pause_after(elapsed: float) -> float:
    """N4: the sleep after a slice that took ``elapsed`` (wall clock, so at least its CPU
    time) keeps the search at or under SEARCH_DUTY of one core."""
    return max(elapsed, 0.0) * (1.0 - C.SEARCH_DUTY) / C.SEARCH_DUTY


def _fresh() -> dict[str, Any]:
    return {"version": C.SEARCH_VERSION, "length": 4, "index": 0, "found": 0, "done": False}


def _valid_state(state: Any) -> bool:
    if not isinstance(state, dict) or state.get("version") != C.SEARCH_VERSION:
        return False
    length, index, found = state.get("length"), state.get("index"), state.get("found")
    return (length in (4, 5) and type(index) is int and type(found) is int
            and 0 <= index <= phase_total(length) and found >= 0
            and type(state.get("done")) is bool)


class NameSearch:
    """Tries every short name, a slice at a time (N4). ``targets(now)`` gives the samples
    of the heard, still-unnamed hash bytes ({byte: [(packet_hash, ts, payload)]});
    ``found(passes, sources, now)`` records names that opened a sample. ``run_slice`` is
    blocking (the service runs it in a thread and sleeps ``pause_after`` between slices).
    """

    STATE_KEY = "search"

    def __init__(self, store: Any, targets: Callable[[float], dict], found: Callable,
                 *, clock: Callable[[], float] = time.time,
                 timer: Callable[[], float] = time.perf_counter):
        self._store, self._targets, self._found = store, targets, found
        self._clock, self._timer = clock, timer
        self._lock = threading.Lock()  # one slice at a time; save() waits for it
        state = store.get_state(self.STATE_KEY)
        if not _valid_state(state):
            state = _fresh()  # never started, or the search changed: from scratch
        self._state = state
        self._saved_at: Optional[float] = None
        self._active = False
        self._publish()

    def status(self) -> dict[str, Any]:
        """The runtime ``channels.search`` block (never blocks on a running slice)."""
        return self._public

    def _publish(self) -> None:
        s = self._state
        state = "done" if s["done"] else ("running" if self._active else "idle")
        self._public = {"state": state, "done": s["index"], "total": phase_total(s["length"]),
                        "length": s["length"], "found": s["found"]}

    def save(self, timeout: float = 1.0) -> None:
        if self._lock.acquire(timeout=timeout):
            try:
                self._save()
            finally:
                self._lock.release()

    def _save(self) -> None:
        self._store.set_state(self.STATE_KEY, dict(self._state))
        self._saved_at = self._timer()

    def run_slice(self, budget_s: float = C.SEARCH_SLICE_S) -> bool:
        """One slice: chunks of <= 38 names until ``budget_s`` has passed (at least one
        chunk, so it can overrun by one). False when there was nothing to do: finished, or
        no unnamed hash byte has samples."""
        with self._lock:
            s = self._state
            if s["done"]:
                self._active = False
                self._publish()
                return False
            now = self._clock()
            samples = self._targets(now)
            if not samples:
                self._active = False
                self._publish()
                return False
            table: list = [None] * 256
            for h, rows in samples.items():
                table[h] = [(p, t, b) for p, t, b in rows]
            before = dict(s)
            deadline = self._timer() + budget_s
            hits: list[tuple[str, str, float]] = []
            phase_moved = False
            while True:  # at least one chunk, so every slice makes progress
                s["index"] = self._chunk(s["length"], s["index"], table, hits)
                if s["index"] >= phase_total(s["length"]):
                    phase_moved = True
                    if s["length"] == 4:
                        s.update(length=5, index=0)
                    else:
                        s.update(index=phase_total(5), done=True)
                if s["done"] or self._timer() >= deadline:
                    break
            names = sorted({name for name, _, _ in hits})
            if names:
                try:
                    self._found([(n, p, t) for n, p, t in hits],
                                {n: SOURCE_SEARCH for n in names}, now)
                except Exception:
                    s.clear()
                    s.update(before)  # not recorded: search these names again
                    raise
                s["found"] += len(names)
            if names or phase_moved or self._saved_at is None \
                    or self._timer() - self._saved_at >= C.SEARCH_SAVE_S:
                self._save()
            self._active = not s["done"]
            self._publish()
            return True

    @staticmethod
    def _chunk(length: int, index: int, table: list, hits: list) -> int:
        """Names ``index`` .. the end of its last-character run (at most one alphabet's
        worth) of this phase. Only a name whose hash byte has samples is probed. Returns
        the next index."""
        _, alpha, lengths = next(p for p in _PHASES if p[0] == length)
        base = len(alpha)
        offset = index
        for n in lengths:  # which name length ``index`` falls in
            size = base ** n
            if offset < size:
                break
            offset -= size
        prefix_num, first = divmod(offset, base)
        digits = []
        for _ in range(n - 1):
            prefix_num, d = divmod(prefix_num, base)
            digits.append(alpha[d])
        prefix = ("#" + "".join(reversed(digits))).encode("ascii")
        sha = hashlib.sha256
        probe = channels.probe_group_text
        for c in alpha[first:]:
            name = prefix + c.encode("ascii")
            secret = sha(name).digest()[:16]
            rows = table[sha(secret).digest()[0]]
            if rows is None:
                continue
            for packet_hash, ts, payload in rows:
                if probe(secret, payload)[0]:
                    hits.append((name.decode("ascii"), packet_hash, ts))
        return index + base - first
