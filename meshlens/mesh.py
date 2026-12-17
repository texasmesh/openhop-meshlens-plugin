"""Channel discovery and region detection: the openHop poll's packet steps (docs/DESIGN.md,
Revisions 3 and 4, L1-L10). Blocking: the service runs all of it in a thread.

What this module may hold, and for how long (L1): a packet's payload hex lives only in the
row tuples of one poll (or one retest page) and is handed to meshkit's
``probe_group_text``, which answers ``(ok, tags)`` and never the text or the sender. A
``raw_packet`` from /api/packet_by_hash is decoded for its transport codes and dropped.
Nothing here logs a payload, a raw packet, a tag or a name taken from the mesh.

Revision 5 (N1-N6) adds candidate names that are never stored until they open a packet:
the bundled name table and names derived from region names (``names.py``), tried against
each poll's rows, the in-memory sample buffer (N5) and the history retest; and the
short-name search, which ``names.NameSearch`` runs against the sample buffer.

Revision 6 (N7-N11): at start-up the sample buffer is filled from the last 7 days
(``backfill``, paged backwards like the retest; payloads stay in memory only). The bytes it
hears count as heard (in memory) for the search and the name sweeps. List and region names
meet new samples at most hourly, and new names meet the samples at once (N8). The
dictionary and compound names are tried by ``names.CandidateSweep`` in the background.

Every row is counted once per packet_hash: openHop logs relay copies and duplicates as
rows of their own with the same hash. Hashes counted in the last DEDUPE_WINDOW_S are kept
with the read cursor (store poll_state), so the cursor's 1 s overlap and late duplicates
are both skipped, across restarts too.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from datetime import datetime
from typing import Any, Callable, NamedTuple, Optional

from . import constants as C
from . import names as N
from ._vendor.meshkit import channels, frames
from ._vendor.meshkit import openhop as mk_openhop
from .openhop import OpenHopAuthError, OpenHopError, OpenHopReportedError

logger = logging.getLogger(__name__)

DEDUPE_WINDOW_S = 600.0
_HEX = frozenset("0123456789abcdefABCDEF")
_SCOPED_ROUTES = (0, 3)    # TRANSPORT_FLOOD, TRANSPORT_DIRECT: they carry region codes
_UNSCOPED_ROUTES = (1, 2)  # FLOOD, DIRECT
_sleep = time.sleep        # module-level so tests can skip (and count) the retest pauses


def day_of(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


# ---------------------------------------------------------------- names (L2, L6)

def valid_channel_name(name: Any) -> bool:
    """L11/N1: ``#`` and 1-31 of ``[A-Za-z0-9_-]``, exactly as given (the key hashes the
    name as typed: ``#LongFast`` and ``#longfast`` are different channels)."""
    return type(name) is str and C.CHANNEL_NAME_RE.fullmatch(name) is not None


def canonical_region(name: Any) -> Optional[str]:
    """L6: ``#name`` for an ASCII name that, lowercased, fullmatches ``#?[a-z0-9_-]{1,30}``
    and that meshkit can key; None for anything else. Never raises."""
    try:
        if type(name) is not str or not name.isascii():
            return None
        name = name.strip().lower()
        if not C.REGION_NAME_RE.fullmatch(name):
            return None
        name = name if name.startswith("#") else "#" + name
        frames.region_key(name)  # the same rule meshkit keys by; ValueError -> dropped
        return name
    except Exception:  # noqa: BLE001 - one hostile name must never break the pass
        return None


def region_list(scopes: Any, limit: int) -> list[str]:
    """L6: a comma-separated scopes string -> at most ``limit`` distinct canonical names,
    invalid ones dropped (``*``, ``$x``, ``#tëst``, empty, too long ...)."""
    out: list[str] = []
    if type(scopes) is not str:
        return out
    for part in scopes.split(","):
        name = canonical_region(part)
        if name is not None and name not in out:
            out.append(name)
            if len(out) >= limit:
                break
    return out


def channel_secret(name: str) -> bytes:
    """The key of a fixed-key channel (``Public``) or of a valid hashtag channel name
    (ValueError for anything else)."""
    fixed = C.FIXED_KEY_CHANNELS.get(name)
    return fixed if fixed is not None else channels.hashtag_secret(name)


def hash_of(name: str) -> int:
    """The channel hash byte of a fixed-key channel or a valid hashtag channel name."""
    return channels.channel_hash_byte(channel_secret(name))


# ---------------------------------------------------------------- packet rows

class Row(NamedTuple):
    ptype: int
    hash: str        # packet_hash, lowercase: the key everything here dedupes by
    sent_hash: str   # as openHop gave it (it stores UPPERCASE and matches exactly)
    ts: float        # clamped to the poll's "now"
    route: int
    payload: str     # hex; "" when absent. In memory for this pass only (L1, L4)
    own: bool        # this node transmitted it itself (L10)


def _number(v: Any) -> Optional[float]:
    if type(v) not in (int, float) or not math.isfinite(v) or v < 0:
        return None
    return float(v)


def parse_row(row: Any, ptype: int, now: float) -> Optional[Row]:
    """A filtered_packets row as a Row, or None when it is not a usable ``ptype`` row."""
    if not isinstance(row, dict) or type(row.get("type")) is not int \
            or row["type"] != ptype:
        return None
    sent = row.get("packet_hash")
    if type(sent) is not str or not sent.isascii() or not C.PACKET_HASH_RE.fullmatch(
            sent.lower()):
        return None
    ts = _number(row.get("timestamp"))
    route = row.get("route")
    if ts is None or type(route) is not int or not 0 <= route <= 3:
        return None
    payload = row.get("payload")
    if payload is None:
        payload = ""
    if (type(payload) is not str or len(payload) % 2 or len(payload) > C.PAYLOAD_HEX_MAX
            or not _HEX.issuperset(payload)):
        return None
    if ptype == C.PAYLOAD_GRP_TXT and len(payload) < 2:
        return None
    # openHop's SQLite BOOLEAN columns come back as 0/1.
    own = row.get("transmitted") in (True, 1) and row.get("rssi") is None
    return Row(ptype, sent.lower(), sent, min(ts, now), route, payload.lower(), own)


class _Typed:
    """Lets meshkit's ``iter_group_text`` page any allowed packet type: it calls
    ``group_text_packets(since_ts, limit, end_ts=)`` on what it is given."""

    def __init__(self, client: Any, ptype: int):
        self._client, self._ptype = client, ptype

    def group_text_packets(self, since_ts: float, limit: int,
                           end_ts: Optional[float] = None) -> list[dict]:
        return self._client.packets(self._ptype, since_ts, limit, end_ts=end_ts)


class Fetched(NamedTuple):
    rows: dict             # ptype -> [Row] not counted before (oldest first)
    cursors: dict          # poll_state key -> value, saved with the counts
    scopes: Optional[dict]  # /api/neighbor_scopes, or None when unreadable


# ---------------------------------------------------------------- the poll steps

class MeshPoller:
    """Steps 1-4 of Revision 4's polling, against one Store. Every method is blocking."""

    def __init__(self, store: Any, table: Optional[N.NameTable] = None,
                 clock: Callable[[], float] = time.time):
        self.store = store
        store.set_channel_hasher(hash_of)
        self._secrets: dict[str, bytes] = {}
        self._hashes: dict[str, int] = {}
        self.retest_running = False
        self.last_sampled = 0
        self.served: list[str] = []
        self.declared: dict[str, list[dict]] = {}  # region -> neighbours, last poll
        self.table = table if table is not None else N.NameTable.load()  # N2
        self.samples = N.SampleBuffer()                                  # N5, memory only
        # N8: byte -> {unstored list/region name: the newest sample seq it was tried on}
        self._tried: dict[int, dict[str, int]] = {}
        self._resweep_at: Optional[float] = None
        self._names_lock = threading.Lock()
        self.samples_ready = False  # N7: the start-up backfill has been tried
        self.backfilled = False     # ... and it read the whole 7 days
        self._backfill_heard: set[int] = set()  # bytes only the backfill heard (memory)
        self.heard: frozenset[int] = frozenset()
        self.unnamed: frozenset[int] = frozenset()  # heard, no confirmed name (N4)
        self.refresh_names()
        self.dictionary = N.Dictionary()                                 # N10
        self.tokens = N.load_tokens()                                    # N11
        self.sweep = N.CandidateSweep(self.sweep_targets, self.compound_inputs,
                                      self.record_found, self.dictionary,
                                      listed=self.table.names_for,
                                      ready=lambda: self.samples_ready, clock=clock)

    def _secret(self, name: str) -> bytes:
        secret = self._secrets.get(name)
        if secret is None:
            if len(self._secrets) > 4 * C.CANDIDATES_MAX + self.table.count:
                self._secrets.clear()
            secret = self._secrets[name] = channel_secret(name)
        return secret

    def _hash(self, name: str) -> int:
        h = self._hashes.get(name)
        if h is None:
            if len(self._hashes) > 4 * C.CANDIDATES_MAX:
                self._hashes.clear()
            h = self._hashes[name] = hash_of(name)
        return h

    def _probe(self, name: str, payload: Any, harvest: bool) -> tuple[bool, list[str]]:
        """L1: the only place a payload is decrypted, and only through meshkit's probe.
        ``payload`` is hex (a row) or bytes (a sample)."""
        try:
            secret = self._secret(name)
        except ValueError:
            return False, []
        if isinstance(payload, str):
            payload = bytes.fromhex(payload)
        return channels.probe_group_text(secret, payload, harvest_tags=harvest)

    # ---- Revision 5: which hashes are heard and unnamed, and the unstored candidates

    def refresh_names(self) -> None:
        """Re-read the heard and the confirmed hash bytes (after anything that stores)."""
        with self._names_lock:
            heard, named = self.store.channel_hash_sets()
            heard = heard | self._backfill_heard
            self.heard, self.unnamed = frozenset(heard), frozenset(heard - named)

    def derived(self, heard: Any, stored: Any) -> dict[int, list[tuple[str, str]]]:
        """N2/N3: {hash byte: [(name, source)]} for the bytes in ``heard``: names derived
        from every known region (source ``region``), then the name table's (``list``),
        each once, leaving out names in ``stored`` (they are probed as stored names)."""
        out: dict[int, list[tuple[str, str]]] = {}
        seen = set(stored)
        for region in self.store.region_names():
            for name in N.region_derived(region):
                h = self._hash(name)
                if h in heard and name not in seen:
                    seen.add(name)
                    out.setdefault(h, []).append((name, N.SOURCE_REGION))
        for h in heard:
            for name in self.table.names_for(h):
                if name not in seen:
                    seen.add(name)
                    out.setdefault(h, []).append((name, N.SOURCE_LIST))
        return out

    def _sweep(self, derived: dict, pool: dict, passes: list, sources: dict,
               now: float) -> None:
        """Probe the unstored candidates against the samples with their hash byte (N5),
        each (name, sample) once. ``pool`` {byte: [(packet_hash, ts, payload, seq)]}. N8: a
        name new to a byte meets all of its samples at once; names already tried there meet
        newer samples at most every RESWEEP_S."""
        due = self._resweep_at is None or now - self._resweep_at >= C.RESWEEP_S
        tried_now: dict[int, dict[str, int]] = {}
        for h, cands in derived.items():
            rows = pool.get(h)
            if not rows:
                continue
            top = max(r[3] for r in rows)
            old, tried = self._tried.get(h, {}), tried_now.setdefault(h, {})
            for name, source in cands:
                upto = old.get(name)
                if upto is not None and (not due or upto >= top):
                    tried[name] = upto
                    continue
                tried[name] = top
                for packet_hash, ts, payload, seq in rows:
                    if upto is not None and seq <= upto:
                        continue
                    if self._probe(name, payload, False)[0]:
                        passes.append((name, packet_hash, ts))
                        sources[name] = source
        self._tried = tried_now  # only the bytes with samples and names still derived
        if due:
            self._resweep_at = now

    def search_targets(self, now: float) -> dict:
        """N4: the samples of the heard, still-unnamed hash bytes."""
        return self.samples.snapshot(self.unnamed, now)

    def sweep_targets(self, now: float) -> dict:
        """N10/N11: the same, with each sample's sequence number."""
        return self.samples.entries(self.unnamed, now)

    def compound_inputs(self) -> tuple:
        """N11: (signature, places, pieces, words). Places: the curated place tokens, the
        US state codes and every known region's parts and initials; pieces: the curated
        mesh pieces; words: the name list's names, lowercased."""
        regions = N.region_tokens(self.store.region_names())
        places = list(dict.fromkeys(self.tokens.places + self.tokens.states + tuple(regions)))
        sig = "%s|%s|%s" % (self.dictionary.digest, self.table.digest, ",".join(places))
        return sig, places, self.tokens.pieces, self.table.words()

    def record_found(self, passes: list, sources: dict, now: float) -> None:
        """N4: names the search opened a sample with (stored from their first pass, N5)."""
        self.store.confirm(passes, now, sources)
        self.refresh_names()

    # ---- N7: fill the sample buffer from the last 7 days, once per start

    def backfill(self, client: Any, now: float) -> int:
        """N7: until it has worked once, read the last SAMPLES_BACKFILL_S of group-text
        packets backwards (<= BACKFILL_PAGES_MAX pages of BACKFILL_PAGE, BACKFILL_PAUSE_S
        apart, one request at a time) into the in-memory sample buffer. Nothing is stored
        or counted: the poll's own cursor counts packets. An openHop error other than a
        rejected token is logged and the backfill is tried again next poll. Returns the
        number of new samples."""
        if self.backfilled:
            return 0
        since = now - C.SAMPLES_BACKFILL_S
        end: Optional[float] = None
        added, heard = 0, set()
        try:
            for page in range(C.BACKFILL_PAGES_MAX):
                if page:
                    _sleep(C.BACKFILL_PAUSE_S)
                raw_rows = client.packets(C.PAYLOAD_GRP_TXT, since, C.BACKFILL_PAGE,
                                          end_ts=end)
                oldest = None
                for raw in raw_rows:
                    ts = _number(raw.get("timestamp"))
                    if ts is not None:
                        oldest = ts if oldest is None else min(oldest, ts)
                    row = parse_row(raw, C.PAYLOAD_GRP_TXT, now)
                    if row is None:
                        continue
                    h = int(row.payload[:2], 16)
                    heard.add(h)
                    added += self.samples.add(h, row.hash, row.ts, bytes.fromhex(row.payload),
                                              now)
                short = len(raw_rows) < C.BACKFILL_PAGE
                del raw_rows
                if short or oldest is None:
                    break
                if end is not None and oldest >= end:
                    end = math.nextafter(oldest, -math.inf)  # a full page at one instant
                else:
                    end = oldest
                if end < since:
                    break
            self.backfilled = True
        except OpenHopAuthError:
            raise
        except OpenHopError:
            logger.warning("openHop: could not read the last 7 days of channel packets;"
                           " trying again next poll")
        finally:
            self._backfill_heard |= heard
            self.samples_ready = True
            self.refresh_names()
        return added

    # ---- step 1 (and the neighbour scopes of step 3): read everything first

    def fetch(self, client: Any, now: float) -> Fetched:
        """Network only, nothing stored: a failure here leaves the store as it was."""
        rows, cursors = {}, {}
        for ptype in (C.PAYLOAD_GRP_TXT, C.PAYLOAD_ADVERT):
            rows[ptype], cursors["cursor%d" % ptype] = self._read_new(client, ptype, now)
        scopes = client.neighbor_scopes()
        return Fetched(rows, cursors, scopes if isinstance(scopes, dict) else None)

    def _read_new(self, client: Any, ptype: int, now: float) -> tuple[list[Row], dict]:
        state = self.store.get_state("cursor%d" % ptype)
        cursor, recent = None, {}
        if isinstance(state, dict):
            cursor = _number(state.get("ts"))
            if isinstance(state.get("hashes"), dict):
                recent = {h: t for h, t in state["hashes"].items()
                          if type(h) is str and _number(t) is not None}
        since = now - C.POLL_BACKFILL_S
        if cursor is not None:
            since = max(min(cursor, now) - 1.0, since)
        try:
            pages = self._pages(client, ptype, since)
        except OpenHopError as exc:
            if str(exc) != "too many pages":
                raise
            # More than POLL_PAGES_MAX pages since the cursor (a long outage, a first
            # start on a busy mesh): read the recent past only; the rest is not counted.
            logger.warning("openHop poll: more type %d packets than %d pages; reading"
                           " the last %d s only", ptype, C.POLL_PAGES_MAX,
                           int(C.POLL_FALLBACK_S))
            since = max(since, now - C.POLL_FALLBACK_S)
            try:
                pages = self._pages(client, ptype, since)
            except OpenHopError as again:
                if str(again) != "too many pages":
                    raise
                # Still too many: the newest page alone, so a poll always moves on.
                pages = [client.packets(ptype, since, C.PACKETS_LIMIT_MAX)]
        new: list[Row] = []
        newest = cursor
        for page in pages:
            for raw in page:
                row = parse_row(raw, ptype, now)
                if row is None:
                    continue
                newest = row.ts if newest is None else max(newest, row.ts)
                if row.hash in recent:
                    continue  # the cursor overlap, a relay copy or a late duplicate
                recent[row.hash] = row.ts
                new.append(row)
        if newest is not None:
            keep = sorted(((t, h) for h, t in recent.items() if t >= newest - DEDUPE_WINDOW_S),
                          reverse=True)[:C.CURSOR_HASHES_MAX]
            recent = {h: t for t, h in keep}
        new.sort(key=lambda r: r.ts)
        return new, {"ts": newest, "hashes": recent}

    @staticmethod
    def _pages(client: Any, ptype: int, since: float) -> list[list[dict]]:
        try:
            return list(mk_openhop.iter_group_text(
                _Typed(client, ptype), since, limit=C.PACKETS_LIMIT_MAX,
                max_pages=C.POLL_PAGES_MAX))
        except mk_openhop.OpenHopError as exc:
            # meshkit's own fixed messages ("too many pages", "unexpected response"),
            # as Mesh Lens's error type so the service's connection logic sees them.
            raise OpenHopError(str(exc)[:80]) from None

    # ---- steps 1-3: store the counts, probe, upsert the regions

    def apply(self, fetched: Fetched, now: float, harvest_tags: bool) -> dict:
        names_by_hash = self.store.channel_names_by_hash()
        known = {n for names in names_by_hash.values() for n in names}
        group_rows, scoped_rows, passes, tags = [], [], [], []
        polled: set[int] = set()
        for row in fetched.rows.get(C.PAYLOAD_GRP_TXT, []):
            h = int(row.payload[:2], 16)
            group_rows.append((h, row.ts, day_of(row.ts)))
            polled.add(h)
            self.samples.add(h, row.hash, row.ts, bytes.fromhex(row.payload), now)
            for name in names_by_hash.get(h, ()):
                ok, found = self._probe(name, row.payload, harvest_tags)
                if not ok:
                    continue
                passes.append((name, row.hash, row.ts))
                for tag in found if harvest_tags else ():
                    if (len(tags) < C.CANDIDATES_NEW_PER_POLL and tag not in known
                            and C.CHANNEL_NAME_RE.fullmatch(tag)):
                        tags.append(tag)
                        known.add(tag)
        # N2/N3/N5: unstored candidates against the sample buffer (which now holds this
        # poll's newest rows), each name once per sample; older rows are the retest's.
        # Tags harvested just now count as known: they are tag candidates.
        sources: dict[str, str] = {}
        derived = self.derived(self.heard | polled, known)
        self._sweep(derived, self.samples.entries(derived, now), passes, sources, now)
        for ptype in (C.PAYLOAD_GRP_TXT, C.PAYLOAD_ADVERT):
            for row in fetched.rows.get(ptype, []):
                if row.own:
                    continue  # L10: not traffic heard on the mesh
                if row.route in _SCOPED_ROUTES:
                    scoped_rows.append((day_of(row.ts), True))
                elif row.route in _UNSCOPED_ROUTES:
                    scoped_rows.append((day_of(row.ts), False))
        cursors = {k: v for k, v in fetched.cursors.items() if v.get("ts") is not None}
        out = self.store.record_packets(group_rows, scoped_rows, passes, tags, cursors, now,
                                        sources)
        self.refresh_names()
        if fetched.scopes is not None:
            self._apply_scopes(fetched.scopes, now)
        return out

    def _apply_scopes(self, resp: dict, now: float) -> None:
        """L6: names validated and capped; one bad neighbour row never breaks the pass."""
        served = region_list(resp.get("served"), C.REGION_CANDIDATES_MAX)
        declared: dict[str, list[dict]] = {}
        scopes = resp.get("scopes")
        items = list(scopes.items())[:C.NEIGHBOURS_MAX] if isinstance(scopes, dict) else []
        for pubkey, record in items:
            try:
                pk = pubkey.strip().lower() if type(pubkey) is str else ""
                if not C.PUBKEY_RE.fullmatch(pk) or not isinstance(record, dict):
                    continue
                responded = _number(record.get("responded_at"))
                for name in region_list(record.get("scopes"), C.SCOPES_PER_NEIGHBOUR_MAX):
                    declared.setdefault(name, []).append(
                        {"pubkey": pk, "responded_at": responded})
            except Exception:  # noqa: BLE001
                logger.warning("skipped a neighbour scopes row that could not be read")
        wanted = [(n, "served") for n in served]
        wanted += [(n, "neighbour") for n in sorted(declared, key=lambda n: (
            -len(declared[n]), n)) if n not in served]
        self.store.upsert_regions(wanted, now)
        kept = set(self.store.region_names())
        self.served = served
        self.declared = {n: sorted(v, key=lambda e: e["pubkey"])
                         for n, v in declared.items() if n in kept}

    # ---- step 3: sample transport-flood headers (L7)

    def sample(self, client: Any, fetched: Fetched, now: float) -> int:
        rows = [r for ptype in (C.PAYLOAD_GRP_TXT, C.PAYLOAD_ADVERT)
                for r in fetched.rows.get(ptype, [])
                if r.route == C.ROUTE_TRANSPORT_FLOOD and not r.own]
        fresh = self.store.unsampled(r.hash for r in rows)
        chosen: list[Row] = []
        for row in sorted(rows, key=lambda r: (-r.ts, r.hash)):  # newest first
            if row.hash in fresh and len(chosen) < C.SAMPLES_PER_POLL:
                fresh.discard(row.hash)
                chosen.append(row)
        keys = {}
        for name in self.store.region_names():
            try:
                keys[name] = frames.region_key(name)
            except Exception:  # noqa: BLE001 - L6: per-name
                continue
        recorded = 0
        for row in chosen:  # one request at a time
            try:
                packet = client.packet_by_hash(row.sent_hash)
            except OpenHopReportedError:
                continue  # pruned or unknown since the list: nothing to sample
            matched, usable = _region_of(packet, row, keys)
            del packet
            if usable and self.store.record_sample(row.hash, matched, row.ts, day_of(row.ts)):
                recorded += 1
        self.last_sampled = recorded
        return recorded

    # ---- step 4: retest pending names against openHop's retained packets (L4)

    def retest_due(self, now: float) -> tuple[list, Optional[float]]:
        """(pending [(name, hash, source)], the last retest). Pending: stored candidates
        added since the last retest (source None), and (N5) list and region candidates of
        heard hash bytes not retested yet (a list name per hash byte and table, a region
        name by name)."""
        last = _number(self.store.get_state("retest"))
        pending = [(n, h, None) for n, h in self.store.pending_names(last)]
        done_hashes, done_names = self._retested()
        stored = {n for names in self.store.channel_names_by_hash().values() for n in names}
        for h, cands in self.derived(self.heard, stored).items():
            for name, source in cands:
                if (name not in done_names if source == N.SOURCE_REGION
                        else h not in done_hashes):
                    pending.append((name, h, source))
        return pending, last

    def _retested(self) -> tuple[set, set]:
        mark = self.store.get_state("retest_derived")
        if not isinstance(mark, dict):
            return set(), set()
        hashes = mark.get("hashes") if mark.get("table") == self.table.digest else None
        names = mark.get("names")
        return (set(hashes) if isinstance(hashes, list) else set(),
                set(names) if isinstance(names, list) else set())

    def retest(self, client: Any, now: float) -> int:
        """One backward scan, at most hourly, only when names are pending. Returns the
        number of names it confirmed."""
        pending, last = self.retest_due(now)
        if not pending or (last is not None and now - last < C.RETEST_MIN_S):
            return 0
        # Set first: a failed scan waits an hour too, and its names count as retested.
        done_hashes, done_names = self._retested()
        regions = {n for r in self.store.region_names() for n in N.region_derived(r)}
        self.store.set_state("retest", now)
        self.store.set_state("retest_derived", {
            "table": self.table.digest,
            "hashes": sorted(done_hashes | {h for _, h, s in pending if s == N.SOURCE_LIST}),
            "names": sorted((done_names & regions)
                            | {n for n, _, s in pending if s == N.SOURCE_REGION})})
        by_hash: dict[int, list[str]] = {}
        sources = {n: s for n, _, s in pending if s is not None}
        for name, h, _ in pending:
            by_hash.setdefault(h, []).append(name)
        since = now - C.RETEST_WINDOW_DAYS * 86400.0
        end: Optional[float] = None
        confirmed = 0
        self.retest_running = True
        try:
            for page in range(C.RETEST_PAGES_MAX):
                if page:
                    _sleep(C.RETEST_PAUSE_S)
                raw_rows = client.packets(C.PAYLOAD_GRP_TXT, since, C.RETEST_PAGE, end_ts=end)
                passes, oldest = [], None
                for raw in raw_rows:
                    ts = _number(raw.get("timestamp")) if isinstance(raw, dict) else None
                    if ts is not None:
                        oldest = ts if oldest is None else min(oldest, ts)
                    row = parse_row(raw, C.PAYLOAD_GRP_TXT, now)
                    names = by_hash.get(int(row.payload[:2], 16)) if row else None
                    for name in names or ():  # only rows whose hash byte is pending
                        if self._probe(name, row.payload, False)[0]:
                            passes.append((name, row.hash, row.ts))
                short = len(raw_rows) < C.RETEST_PAGE
                del raw_rows
                confirmed += self.store.confirm(passes, now, sources)
                if short or oldest is None:
                    break
                if end is not None and oldest >= end:
                    end = math.nextafter(oldest, -math.inf)  # a full page at one instant
                else:
                    end = oldest
                if end < since:
                    break
        finally:
            self.retest_running = False
            self.refresh_names()
        return confirmed


def _region_of(packet: Any, row: Row, keys: dict) -> tuple[Optional[str], bool]:
    """(the one matching region or None, usable). L7: the response is used only when its
    type, route and hash are the listed row's; only the transport codes are read."""
    if not isinstance(packet, dict):
        return None, False
    if (type(packet.get("type")) is not int or packet["type"] != row.ptype
            or type(packet.get("route")) is not int
            or packet["route"] != C.ROUTE_TRANSPORT_FLOOD):
        return None, False
    ph = packet.get("packet_hash")
    if type(ph) is not str or ph.lower() != row.hash:
        return None, False
    raw = packet.get("raw_packet")
    if type(raw) is not str or len(raw) > C.RAW_PACKET_HEX_MAX:
        return None, False
    try:
        header = frames.decode_header(bytes.fromhex(raw))
    except ValueError:
        return None, False
    if (header is None or header["route_type"] != C.ROUTE_TRANSPORT_FLOOD
            or header["payload_type"] != row.ptype):
        return None, False
    try:
        matches = frames.region_matches(header["transport_codes"], header["payload_type"],
                                        header["payload"], keys)
    except Exception:  # noqa: BLE001
        return None, False
    return (matches[0] if len(matches) == 1 else None), True  # two or more: neither (L6)
