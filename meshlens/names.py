"""More channel names (docs/DESIGN.md Revisions 5 and 6, N1-N11): the bundled name table,
names derived from region names, the in-memory sample buffer, the short-name search with
its re-search, the dictionary and compound names.

What this module may hold, and for how long (N5, amending L1/L4): ``SampleBuffer`` keeps
up to SAMPLES_PER_HASH recent GRP_TXT payloads per channel hash byte, at most
SAMPLES_KEEP_S old, **in process memory only**. Nothing here writes a payload to the
store, runtime.json, the mailbox or a log line. Decryption only ever happens in meshkit's
``probe_group_text``, which answers ``(ok, tags)`` and never the text or the sender. The
search loops first check the 2-byte MAC (an HMAC over the ciphertext: no decryption, no
plaintext), so meshkit is only asked about the right name and the 1 in 65,536 wrong ones
whose MAC happens to match. After a restart the buffer is empty until the first poll
refills it from the last 7 days (N7).

The search (N4, N8, N9) keeps only a cursor in the store's ``poll_state``: a version, the
name length it is on, an index, how many names it found, and which hash bytes it is
searching and must search again (hash bytes and positions; never a payload). The
dictionary and compound sweep (N10, N11) keeps nothing outside memory. Candidate names
are never stored; only a name that opened at least one sample gets a ``channel_names`` row.
"""

from __future__ import annotations

import copy
import gzip
import hashlib
import hmac
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, NamedTuple, Optional

from . import constants as C
from ._vendor.meshkit import channels

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent / "data"
SOURCE_LIST, SOURCE_REGION, SOURCE_SEARCH = "list", "region", "search"
SOURCE_DICTIONARY, SOURCE_COMPOUND = "dictionary", "compound"
_HEX2 = frozenset("%02x" % i for i in range(256))
_TOKEN_RE = re.compile(r"[a-z0-9]{1,16}")  # use fullmatch
_ZERO16 = bytes(16)
_hmac_digest = hmac.digest  # module-level so a test can stand in for the MAC check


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
        self._words: Optional[tuple[str, ...]] = None

    def names_for(self, h: int) -> tuple[str, ...]:
        return self._by_hash.get(h, ())

    def words(self) -> tuple[str, ...]:
        """N11: every name lowercased, without the ``#``, each once (a few thousand)."""
        if self._words is None:
            self._words = tuple(sorted({n[1:].lower() for v in self._by_hash.values()
                                        for n in v}))
        return self._words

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


# ---------------------------------------------------------------- N10: the dictionary

class Dictionary:
    """meshlens/data/words.txt.gz (N10), read lazily and streamed: ``iter_bytes`` reads
    the file from the start and yields only the wanted hash bytes' names, one byte at a
    time, so at most one byte's names (about a thousand) are held. Never raises: a missing
    or damaged file yields what could be read before the damage (and one warning)."""

    def __init__(self, path: Optional[Path] = None):
        self._path = path or DATA_DIR / C.WORDS_FILE
        self._digest: Optional[str] = None
        self._warned = False

    @property
    def digest(self) -> str:
        """Changes when the file does (the sweep then tries every sample again)."""
        if self._digest is None:
            try:
                self._digest = hashlib.sha256(self._path.read_bytes()).hexdigest()[:16]
            except OSError:
                self._digest = ""
        return self._digest

    def iter_bytes(self, wanted: Iterable[int]) -> Iterator[tuple[int, list[str]]]:
        """(hash byte, ["#word", ...]) for each byte in ``wanted`` that has words, in byte
        order."""
        wanted = frozenset(wanted)
        if not wanted:
            return
        try:
            with gzip.open(self._path, "rt", encoding="ascii", newline="\n") as f:
                header = json.loads(f.readline())
                if not isinstance(header, dict) or header.get("version") != C.WORDS_VERSION:
                    raise ValueError("unexpected header")
                current, names = -1, []
                for line in f:
                    if line[:1] == "=":
                        if names:
                            yield current, names
                        key = line[1:].rstrip("\n")
                        if key not in _HEX2:
                            raise ValueError("unexpected section")
                        current, names = int(key, 16), []
                        if current not in wanted:
                            current = -1
                    elif current >= 0:
                        names.append("#" + line.rstrip("\n"))
                if names:
                    yield current, names
        except (OSError, EOFError, ValueError, UnicodeDecodeError):
            if not self._warned:
                self._warned = True
                logger.warning("the dictionary is missing or unreadable; using what was read")


# ---------------------------------------------------------------- N11: compound names

class Tokens(NamedTuple):
    places: tuple[str, ...]
    states: tuple[str, ...]
    pieces: tuple[str, ...]


def load_tokens(path: Optional[Path] = None) -> Tokens:
    """meshlens/data/tokens.txt (N11). Never raises: a bad line is skipped and a missing
    file is no tokens (with one warning)."""
    path = path or DATA_DIR / C.TOKENS_FILE
    found: dict[str, list[str]] = {s: [] for s in Tokens._fields}
    bad = False
    try:
        text = path.read_text(encoding="ascii")
    except (OSError, UnicodeDecodeError):
        text, bad = "", True
    section: Optional[str] = None
    for line in text.splitlines():
        token = line.strip()
        if not token or token.startswith("#!"):
            continue
        if token.startswith("[") and token.endswith("]"):
            section = token[1:-1] if token[1:-1] in found else None
            bad = bad or section is None
        elif section is not None and _TOKEN_RE.fullmatch(token):
            if token not in found[section]:
                found[section].append(token)
        else:
            bad = True
    if bad:
        logger.warning("the compound-name tokens are missing or partly unreadable")
    return Tokens(*(tuple(found[s]) for s in Tokens._fields))


def region_tokens(regions: Iterable[str]) -> list[str]:
    """N11 (A): each ``-`` part of every region, then the initials of every run of two or
    more adjacent parts (``#tx-san-antonio`` -> ``tx``, ``san``, ``antonio``, ``ts``,
    ``sa``, ``tsa``). Each once, in that order."""
    out: list[str] = []
    for region in regions:
        parts = [p for p in region.lstrip("#").split("-") if p]
        runs = ["".join(p[0] for p in parts[i:i + size])
                for size in range(2, len(parts) + 1) for i in range(len(parts) - size + 1)]
        for token in parts + runs:
            if token not in out:
                out.append(token)
    return out


def compounds(places: Iterable[str], pieces: Iterable[str], words: Iterable[str]
              ) -> Iterator[str]:
    """N11: ``#`` + every ordered pair of a place and a piece, both ways round, joined
    with each of COMPOUND_JOINERS; every list word, a joiner and a piece; and ``XvsX`` /
    ``XvX`` for every place and piece. Generated, never held. Only names of at most 31
    characters after the ``#``; a name can come more than once."""
    places, pieces = list(dict.fromkeys(places)), list(dict.fromkeys(pieces))
    joiners = C.COMPOUND_JOINERS
    for a in places:
        for b in pieces:
            for j in joiners:
                for name in ("#" + a + j + b, "#" + b + j + a):
                    if len(name) <= 32:
                        yield name
    for w in words:
        for b in pieces:
            for j in joiners:
                name = "#" + w + j + b
                if len(name) <= 32:
                    yield name
    for x in dict.fromkeys(places + pieces):
        for name in ("#" + x + "vs" + x, "#" + x + "v" + x):
            if len(name) <= 32:
                yield name


# ---------------------------------------------------------------- N5: samples

class SampleBuffer:
    """Recent GRP_TXT payloads by hash byte, in process memory only (N5). Thread-safe:
    the poll adds, the search and the sweep read copies. Each sample kept gets the next
    sequence number, so a reader can tell which samples it has not tried yet (N8)."""

    def __init__(self, per_hash: int = C.SAMPLES_PER_HASH, keep_s: float = C.SAMPLES_KEEP_S):
        self._per_hash, self._keep_s = per_hash, keep_s
        self._lock = threading.Lock()
        self._by_hash: dict[int, list[tuple[float, str, bytes, int]]] = {}
        self._seq = 0

    def __repr__(self) -> str:  # never the payloads
        return "<SampleBuffer %d samples>" % len(self)

    def __len__(self) -> int:
        with self._lock:
            return sum(len(v) for v in self._by_hash.values())

    def prune(self, now: float) -> None:
        with self._lock:
            self._prune(now)

    def add(self, h: int, packet_hash: str, ts: float, payload: bytes, now: float) -> bool:
        """True when it is a new sample (a relay copy of one already kept is not)."""
        with self._lock:
            rows = self._by_hash.setdefault(h, [])
            if any(r[1] == packet_hash for r in rows):
                return False
            self._seq += 1
            rows.append((ts, packet_hash, payload, self._seq))
            rows.sort(key=lambda r: (r[0], r[1]))
            del rows[:-self._per_hash]  # bounded: 256 bytes x per_hash; age is cut on read
            return True

    def _prune(self, now: float) -> None:
        cut = now - self._keep_s
        for h in list(self._by_hash):
            rows = [r for r in self._by_hash[h] if r[0] >= cut]
            if rows:
                self._by_hash[h] = rows
            else:
                del self._by_hash[h]

    def entries(self, hashes: Optional[Iterable[int]], now: float
                ) -> dict[int, list[tuple[str, float, bytes, int]]]:
        """{hash byte: [(packet_hash, ts, payload, seq)]} for ``hashes`` (all when None)."""
        with self._lock:
            self._prune(now)
            keys = self._by_hash.keys() if hashes is None else \
                [h for h in hashes if h in self._by_hash]
            return {h: [(p, t, b, q) for t, p, b, q in self._by_hash[h]] for h in keys}

    def snapshot(self, hashes: Optional[Iterable[int]], now: float
                 ) -> dict[int, list[tuple[str, float, bytes]]]:
        """{hash byte: [(packet_hash, ts, payload)]} for ``hashes`` (all when None)."""
        return {h: [r[:3] for r in rows] for h, rows in self.entries(hashes, now).items()}

    def packet_hashes(self) -> set[str]:  # after a prune: only the samples still kept
        with self._lock:
            return {r[1] for rows in self._by_hash.values() for r in rows}


def sample_table(samples: dict) -> list:
    """{byte: [(packet_hash, ts, payload, ...)]} -> 256 entries of the search loops' rows
    ``(mac, ciphertext, payload, packet_hash, ts)``, None for a byte with none. Only
    payloads that can pass a MAC check are kept (hash byte, 2-byte MAC, whole AES blocks)."""
    table: list = [None] * 256
    for h, rows in samples.items():
        kept = [(r[2][1:3], r[2][3:], r[2], r[0], r[1]) for r in rows
                if len(r[2]) > 3 and (len(r[2]) - 3) % 16 == 0]
        table[h] = kept or None
    return table


# ---------------------------------------------------------------- N4, N8, N9: the search

# (length label, alphabet, name lengths): #[a-z0-9]{1,4}, #[a-z0-9-_]{5}, #[a-z0-9]{6}.
_PHASES = ((4, C.SEARCH_ALPHABET_4, (1, 2, 3, 4)), (5, C.SEARCH_ALPHABET_5, (5,)),
           (6, C.SEARCH_ALPHABET_6, (6,)))
_LENGTHS = tuple(p[0] for p in _PHASES)


def phase_total(length: int) -> int:
    _, alpha, lengths = next(p for p in _PHASES if p[0] == length)
    return sum(len(alpha) ** n for n in lengths)


# Every name the search tries has one position in one sequence: all of phase 4, then 5,
# then 6. The re-search (N8) works in positions.
_STARTS: dict[int, int] = {}
SEARCH_TOTAL = 0
for _length in _LENGTHS:
    _STARTS[_length] = SEARCH_TOTAL
    SEARCH_TOTAL += phase_total(_length)
del _length


def _local(pos: int) -> tuple[int, int]:
    """A position -> (phase length, index in that phase)."""
    for length in _LENGTHS:
        if pos < _STARTS[length] + phase_total(length):
            return length, pos - _STARTS[length]
    return _LENGTHS[-1], phase_total(_LENGTHS[-1])


def pause_after(elapsed: float) -> float:
    """N4: the sleep after a slice that took ``elapsed`` (wall clock, so at least its CPU
    time) keeps the search at or under SEARCH_DUTY of one core."""
    return max(elapsed, 0.0) * (1.0 - C.SEARCH_DUTY) / C.SEARCH_DUTY


def _fresh() -> dict[str, Any]:
    return {"version": C.SEARCH_VERSION, "length": _LENGTHS[0], "index": 0, "found": 0,
            "done": False, "active": {}, "queue": {}, "pass": None}


def _valid_state(state: Any) -> bool:
    if not isinstance(state, dict) or state.get("version") != C.SEARCH_VERSION:
        return False
    length, index, found = state.get("length"), state.get("index"), state.get("found")
    return (length in _LENGTHS and type(index) is int and type(found) is int
            and 0 <= index <= phase_total(length) and found >= 0
            and type(state.get("done")) is bool)


def _byte_map(value: Any) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    return {k: v for k, v in value.items()
            if k in _HEX2 and type(v) is int and 0 <= v <= SEARCH_TOTAL}


def _loaded(state: Any) -> dict[str, Any]:
    """The stored cursor, made whole: from scratch when it is not this search's; N8's
    fields emptied when unreadable; and a search that finished before a longer phase
    existed goes on to that phase (the earlier phases are unchanged, so it keeps them)."""
    if not _valid_state(state):
        return _fresh()  # never started, or the search changed: from scratch
    s = {k: state[k] for k in ("version", "length", "index", "found", "done")}
    s["active"], s["queue"] = _byte_map(state.get("active")), _byte_map(state.get("queue"))
    p = state.get("pass")
    s["pass"] = None
    if isinstance(p, dict) and type(p.get("index")) is int \
            and 0 <= p["index"] <= SEARCH_TOTAL and _byte_map(p.get("bytes")):
        s["pass"] = {"bytes": _byte_map(p["bytes"]), "index": p["index"]}
    if s["done"] and s["length"] != _LENGTHS[-1]:
        s.update(length=_LENGTHS[_LENGTHS.index(s["length"]) + 1], index=0, done=False)
    return s


def _chunk(length: int, index: int, table: list, hits: list) -> int:
    """Names ``index`` .. the end of its last-character run (at most one alphabet's worth)
    of this phase. The hot loop: two hashlib calls per name; only for a name whose hash
    byte has samples, a MAC check per sample, and meshkit's probe on a MAC match. Returns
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
    digest, probe, zero = _hmac_digest, channels.probe_group_text, _ZERO16
    for c in alpha[first:].encode("ascii"):
        name = prefix + bytes((c,))
        secret = sha(name).digest()[:16]
        rows = table[sha(secret).digest()[0]]
        if rows is None:
            continue
        key = secret + zero
        for mac, ct, payload, packet_hash, ts in rows:
            if digest(key, ct, "sha256")[:2] == mac and probe(secret, payload)[0]:
                hits.append((name.decode("ascii"), packet_hash, ts))
    return index + base - first


class NameSearch:
    """Tries every short name, a slice at a time (N4, N9), and searches again, for those
    bytes only, the names a hash byte missed because it had no samples when the search
    passed them (N8). ``targets(now)`` gives the samples of the heard, still-unnamed hash
    bytes ({byte: [(packet_hash, ts, payload)]}); ``found(passes, sources, now)`` records
    names that opened a sample; ``ready()`` is False until the samples are filled at
    start-up (N7), so no byte is taken for new while the samples are still loading.
    ``run_slice`` is blocking (the service runs it in a thread and sleeps ``pause_after``
    between slices).

    The re-search: ``active`` holds the bytes the search has been trying without a break
    (with the position each joined at). A byte that turns up later, or comes back after
    losing its samples or its name, needs every position before the current one, so it is
    queued with that end. A pass takes the whole queue and runs from position 0, each byte
    to its own end. A byte queued while a pass is under way waits for the next pass (or
    joins this one if it is still at 0).
    """

    STATE_KEY = "search"

    def __init__(self, store: Any, targets: Callable[[float], dict], found: Callable,
                 *, ready: Callable[[], bool] = lambda: True,
                 clock: Callable[[], float] = time.time,
                 timer: Callable[[], float] = time.perf_counter):
        self._store, self._targets, self._found = store, targets, found
        self._ready, self._clock, self._timer = ready, clock, timer
        self._lock = threading.Lock()  # one slice at a time; save() waits for it
        self._state = _loaded(store.get_state(self.STATE_KEY))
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
        self._store.set_state(self.STATE_KEY, copy.deepcopy(self._state))
        self._saved_at = self._timer()

    def _idle(self) -> bool:
        self._active = False
        self._publish()
        return False

    def _position(self) -> int:
        s = self._state
        return SEARCH_TOTAL if s["done"] else _STARTS[s["length"]] + s["index"]

    def _observe(self, targets: Iterable[int]) -> bool:
        """N8: forget the bytes that left (they lost their samples or got a name) and
        queue the new ones for every position before this one. True if anything changed."""
        s, pos = self._state, self._position()
        keys = {"%02x" % h for h in targets}
        active, queue, pss = s["active"], s["queue"], s["pass"]
        changed = False
        for key in [k for k in active if k not in keys]:
            del active[key]
            changed = True
        for key in sorted(keys - active.keys()):
            active[key] = pos
            changed = True
            if pos == 0:
                continue  # nothing passed yet
            into = pss["bytes"] if pss is not None and pss["index"] == 0 else queue
            into[key] = max(into.get(key, 0), pos)
        return changed

    def _pass_live(self, samples: dict) -> dict[int, int]:
        """{byte: end} the re-search pass still has to cover. The next pass starts from
        the queue when this one is over, or covers no byte that has samples now (those
        come back through ``_observe`` when they get samples again)."""
        s = self._state
        while True:
            pss = s["pass"]
            if pss is None:
                if not s["queue"]:
                    return {}
                pss = s["pass"] = {"bytes": s["queue"], "index": 0}
                s["queue"] = {}
            live = {int(k, 16): end for k, end in pss["bytes"].items()
                    if end > pss["index"] and int(k, 16) in samples}
            if live:
                return live
            s["pass"] = None

    def run_slice(self, budget_s: float = C.SEARCH_SLICE_S) -> bool:
        """One slice: chunks of <= 38 names until ``budget_s`` has passed. The main search
        and a re-search pass share it when both have work, each doing at least one chunk
        (so a slice can overrun by two chunks). False when there was nothing to do: no
        unnamed hash byte has samples, or the search is finished and nothing is queued."""
        with self._lock:
            if not self._ready():
                return self._idle()
            s = self._state
            now = self._clock()
            samples = self._targets(now)
            before = copy.deepcopy(s)
            changed = self._observe(samples)
            main = not s["done"] and bool(samples)
            live = self._pass_live(samples)
            if not main and not live:
                if s != before:
                    self._save()
                return self._idle()
            start = self._timer()
            hits: list[tuple[str, str, float]] = []
            moved = False
            if main:
                moved = self._run_main(sample_table(samples), hits,
                                       start + (budget_s / 2 if live else budget_s))
            if live:
                moved = self._run_pass(samples, live, hits, start + budget_s) or moved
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
            if names or moved or changed or self._saved_at is None \
                    or self._timer() - self._saved_at >= C.SEARCH_SAVE_S:
                self._save()
            self._active = True
            self._publish()
            return True

    def _run_main(self, table: list, hits: list, deadline: float) -> bool:
        """The main search, at least one chunk. True when it moved to the next phase."""
        s, moved = self._state, False
        while True:
            s["index"] = _chunk(s["length"], s["index"], table, hits)
            if s["index"] >= phase_total(s["length"]):
                moved = True
                at = _LENGTHS.index(s["length"])
                if at + 1 < len(_LENGTHS):
                    s.update(length=_LENGTHS[at + 1], index=0)
                else:
                    s.update(index=phase_total(s["length"]), done=True)
            if s["done"] or self._timer() >= deadline:
                return moved

    def _run_pass(self, samples: dict, live: dict[int, int], hits: list,
                  deadline: float) -> bool:
        """The re-search pass over the ``live`` bytes, at least one chunk. True when the
        pass is over."""
        pss = self._state["pass"]
        table = sample_table({h: samples[h] for h in live})
        ends = sorted((end, h) for h, end in live.items())
        while True:
            length, index = _local(pss["index"])
            pss["index"] = _STARTS[length] + _chunk(length, index, table, hits)
            while ends and ends[0][0] <= pss["index"]:
                table[ends.pop(0)[1]] = None  # this byte is covered up to its end
            if not ends:
                self._state["pass"] = None
                return True
            if self._timer() >= deadline:
                return False


# ---------------------------------------------------------------- N10, N11: the sweep

class _Pass:
    __slots__ = ("names", "table", "marks")

    def __init__(self, names: Iterator, table: list, marks: dict):
        self.names, self.table, self.marks = names, table, marks


class CandidateSweep:
    """Tries the dictionary's words (N10) and compound names (N11) against the samples of
    the heard, unnamed hash bytes, a slice at a time, budgeted like the search (N8). Memory
    only: after a restart it starts over, as the samples do.

    ``targets(now)`` {byte: [(packet_hash, ts, payload, seq)]}; ``inputs()`` (signature,
    places, pieces, words) for the compounds, the signature changing whenever they do;
    ``found(passes, sources, now)`` records finds; ``listed(h)`` the name-list names of a
    byte (a compound that is on the list is labelled ``list``).

    A pass tries every candidate against the samples it took when it started. A byte the
    sweep has not tried (new samples on a byte never swept, or every byte once the
    candidates change) starts a pass at once. New samples on a byte already swept wait
    for the hourly re-try (RESWEEP_S).
    """

    def __init__(self, targets: Callable[[float], dict], inputs: Callable[[], tuple],
                 found: Callable, dictionary: Dictionary,
                 *, listed: Callable[[int], Iterable[str]] = lambda h: (),
                 ready: Callable[[], bool] = lambda: True,
                 clock: Callable[[], float] = time.time,
                 timer: Callable[[], float] = time.perf_counter):
        self._targets, self._inputs, self._found = targets, inputs, found
        self._dictionary, self._listed = dictionary, listed
        self._ready, self._clock, self._timer = ready, clock, timer
        self._lock = threading.Lock()
        self._pass: Optional[_Pass] = None
        self._sig: Optional[str] = None
        self._tested: dict[int, int] = {}  # byte -> the newest sample seq swept with _sig
        self._resweep_at: Optional[float] = None
        self.found = 0

    @property
    def running(self) -> bool:
        return self._pass is not None

    def run_slice(self, budget_s: float = C.SEARCH_SLICE_S) -> bool:
        """One slice of the current pass (starting one when due). False when there was
        nothing to do."""
        with self._lock:
            if not self._ready():
                return False
            now = self._clock()
            entries = self._targets(now)
            p = self._pass
            if p is None:
                p = self._pass = self._start(entries, now)
                if p is None:
                    return False
            else:
                for h in range(256):  # named meanwhile: no need to go on with it
                    if p.table[h] is not None and h not in entries:
                        p.table[h] = None
            hits: list[tuple[str, str, float]] = []
            sources: dict[str, str] = {}
            finished = self._run(p, hits, sources, self._timer() + budget_s)
            if hits:
                try:
                    self._found(hits, sources, now)
                except Exception:
                    self._pass = None  # neither recorded nor marked: the next pass retries
                    raise
                self.found += len(sources)
            if finished:
                for h, seq in p.marks.items():
                    self._tested[h] = max(seq, self._tested.get(h, 0))
                self._pass = None
            return True

    def _start(self, entries: dict, now: float) -> Optional[_Pass]:
        sig, places, pieces, words = self._inputs()
        if sig != self._sig:
            self._sig, self._tested = sig, {}  # new candidates: every sample again
        due = self._resweep_at is None or now - self._resweep_at >= C.RESWEEP_S
        need: dict[int, list] = {}
        for h, rows in entries.items():
            upto = self._tested.get(h)
            if upto is None:
                need[h] = rows
            elif due:
                rows = [r for r in rows if r[3] > upto]
                if rows:
                    need[h] = rows
        if not need:
            return None
        if due:
            self._resweep_at = now
        return _Pass(self._names(set(need), places, pieces, words), sample_table(need),
                     {h: max(r[3] for r in rows) for h, rows in need.items()})

    def _names(self, wanted: set, places, pieces, words) -> Iterator[tuple[str, str]]:
        for _, names in self._dictionary.iter_bytes(wanted):
            for name in names:
                yield name, SOURCE_DICTIONARY
        for name in compounds(places, pieces, words):
            yield name, SOURCE_COMPOUND

    def _run(self, p: _Pass, hits: list, sources: dict, deadline: float) -> bool:
        """Candidates until ``deadline`` (checked every 64 names). True when all are done."""
        sha = hashlib.sha256
        digest, probe, zero = _hmac_digest, channels.probe_group_text, _ZERO16
        table, n = p.table, 0
        for name, source in p.names:
            secret = sha(name.encode("ascii")).digest()[:16]
            h = sha(secret).digest()[0]
            rows = table[h]
            if rows is not None:
                key = secret + zero
                for mac, ct, payload, packet_hash, ts in rows:
                    if digest(key, ct, "sha256")[:2] == mac and probe(secret, payload)[0] \
                            and valid_name(name):
                        hits.append((name, packet_hash, ts))
                        if name not in sources:
                            sources[name] = SOURCE_LIST if name in self._listed(h) else source
            n += 1
            if not n & 63 and self._timer() >= deadline:
                return False
        return True
