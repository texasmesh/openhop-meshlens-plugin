"""SQLite store for Mesh Lens (WAL, secure_delete). See docs/DESIGN.md, Revisions 1 and 4.

Channels and regions (Revision 4) keep counts, names and packet hashes only: never a
payload, a raw packet, a sender or message text (L1).
"""

import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta

from .analytics import DAY_S, day_start, haversine_m, sanitize_advert
from .constants import (
    BUILTIN_CHANNELS, CANDIDATES_MAX, CENSUS_KEEP_DAYS, CHANNEL_DAYS_KEEP,
    COMPANION_TRAIL_DAYS, CONFIRMATIONS_NEEDED, CONTACT_TYPES, NODES_SEEN_MAX,
    OPERATOR_NAMES_MAX, PAGE_LIMIT_MAX, POSITION_MIN_MOVE_M, POSITIONS_KEEP_DAYS,
    POSITIONS_PER_NODE_MAX, PUBKEY_RE, REGION_CANDIDATES_MAX, REGION_DAYS_KEEP,
    SCOPED_DAYS_KEEP, SEEN_KEEP_DAYS, TRAIL_TYPES_DEFAULT,
)

COMPANION_TYPES = ("Chat Node", "Sensor")
LONG_TRAIL_TYPES = ("Repeater", "Room Server")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes_seen (
  pubkey TEXT PRIMARY KEY, first_seen_ours REAL NOT NULL, last_seen REAL NOT NULL,
  type TEXT NOT NULL, name TEXT NOT NULL, lat REAL, lon REAL,
  first_seen_openhop REAL NOT NULL, advert_count INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS nodes_last_seen ON nodes_seen(last_seen);
CREATE INDEX IF NOT EXISTS nodes_first_ours ON nodes_seen(first_seen_ours);
CREATE INDEX IF NOT EXISTS nodes_type ON nodes_seen(type);
CREATE TABLE IF NOT EXISTS positions (
  pubkey TEXT NOT NULL, ts REAL NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL);
CREATE INDEX IF NOT EXISTS positions_pk_ts ON positions(pubkey, ts);
CREATE TABLE IF NOT EXISTS census (
  day TEXT NOT NULL, type TEXT NOT NULL, count INTEGER NOT NULL,
  PRIMARY KEY (day, type)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS channel_hashes (
  hash INTEGER PRIMARY KEY, first_heard REAL NOT NULL, last_heard REAL NOT NULL,
  packets INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS channel_days (
  hash INTEGER NOT NULL, day TEXT NOT NULL, packets INTEGER NOT NULL,
  PRIMARY KEY (hash, day)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS channel_names (
  name TEXT PRIMARY KEY, hash INTEGER NOT NULL, source TEXT NOT NULL, state TEXT NOT NULL,
  confirmations INTEGER NOT NULL DEFAULT 0, confirmed_at REAL, added_at REAL NOT NULL,
  hidden INTEGER NOT NULL DEFAULT 0, revealed INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS channel_names_hash ON channel_names(hash);
CREATE TABLE IF NOT EXISTS channel_seen (
  name TEXT NOT NULL, packet_hash TEXT NOT NULL, at REAL NOT NULL,
  PRIMARY KEY (name, packet_hash)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS regions (
  name TEXT PRIMARY KEY, source TEXT NOT NULL, added_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS region_days (
  name TEXT NOT NULL, day TEXT NOT NULL, packets INTEGER NOT NULL,
  PRIMARY KEY (name, day)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS region_seen (
  packet_hash TEXT PRIMARY KEY, name TEXT, at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS region_seen_at ON region_seen(at);
CREATE TABLE IF NOT EXISTS scoped_days (
  day TEXT PRIMARY KEY, scoped INTEGER NOT NULL, unscoped INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS hidden_hashes (hash INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS poll_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

# Name sources that are found automatically (harvested, from the name list, from a region
# name, by the short-name search, from the dictionary, combined words): the L3 cap evicts
# these, never builtin or operator names.
_AUTO_SOURCES = ("tag", "list", "region", "search", "dictionary", "compound")

# Region sources, strongest first: a name keeps its strongest source.
_REGION_RANK = {"operator": 3, "served": 2, "neighbour": 1}

_EFF_FIRST = "MIN(first_seen_ours, first_seen_openhop)"
_VIEWS = {  # fixed fragments only; never built from input
    "new_today": f"{_EFF_FIRST} >= :since",
    "new_week": f"{_EFF_FIRST} >= :since",
    "new_since_install":
        f"{_EFF_FIRST} >= (SELECT MIN(first_seen_ours) FROM nodes_seen)",
    "all": "1",
}
_ORDER = {"all": "last_seen DESC, pubkey", None: f"{_EFF_FIRST} DESC, pubkey"}
# Optional sort for nodes_page: column name -> (SQL expression, is text). Fixed fragments only.
_SORTS = {"name": ("NULLIF(name, '')", True), "type": ("type", True),
          "first_heard": ("first_seen_ours", False), "last_heard": ("last_seen", False),
          "adverts": ("advert_count", False)}
_NODE_COLS = ("pubkey, name, type, lat, lon, first_seen_openhop AS first_seen, "
              "first_seen_ours, last_seen, advert_count")
_NODE_KEYS = ("pubkey", "name", "type", "lat", "lon", "first_seen",
              "first_seen_ours", "last_seen", "advert_count")


def _int_arg(v, name):
    if isinstance(v, bool) or not isinstance(v, int):
        raise ValueError(f"{name} must be an integer")
    return v


class Store:
    def __init__(self, path):
        path = str(path)
        if path != ":memory:" and not os.path.exists(path):
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA secure_delete=ON")
        self._db.executescript(_SCHEMA)
        self._trail_types = tuple(TRAIL_TYPES_DEFAULT)
        self._hash_of = None  # name -> channel hash byte, set by the service (channels.py)

    def close(self):
        with self._lock:
            self._db.close()

    # ---- writes ----
    def set_trail_types(self, types):
        """Types whose position history is kept (R9). Unknown types are ignored."""
        self._trail_types = tuple(t for t in CONTACT_TYPES if t in set(types))

    def upsert_nodes(self, rows, now: float) -> int:
        """Sanitize and store advert rows; returns the number of rows stored."""
        n = 0
        with self._lock, self._db:
            for row in rows:
                node = sanitize_advert(row)
                if node is None:
                    continue
                node["first_seen"] = min(node["first_seen"], now)
                node["last_seen"] = min(node["last_seen"], now)
                self._upsert_one(node, now)
                n += 1
        return n

    def _upsert_one(self, nd, now):
        db = self._db
        old = db.execute("SELECT * FROM nodes_seen WHERE pubkey=?",
                         (nd["pubkey"],)).fetchone()
        if old is None:
            db.execute(
                "INSERT INTO nodes_seen (pubkey, first_seen_ours, last_seen, type, name,"
                " lat, lon, first_seen_openhop, advert_count) VALUES (?,?,?,?,?,?,?,?,?)",
                (nd["pubkey"], now, nd["last_seen"], nd["type"], nd["name"], nd["lat"],
                 nd["lon"], nd["first_seen"], nd["advert_count"]))
        else:
            lat, lon = (nd["lat"], nd["lon"]) if nd["lat"] is not None \
                else (old["lat"], old["lon"])
            db.execute(
                "UPDATE nodes_seen SET last_seen=?, type=?, name=?, lat=?, lon=?,"
                " first_seen_openhop=?, advert_count=? WHERE pubkey=?",
                (max(old["last_seen"], nd["last_seen"]), nd["type"], nd["name"], lat, lon,
                 min(old["first_seen_openhop"], nd["first_seen"]), nd["advert_count"],
                 nd["pubkey"]))
        if nd["lat"] is not None and nd["type"] in self._trail_types:
            last = db.execute("SELECT lat, lon FROM positions WHERE pubkey=?"
                              " ORDER BY ts DESC, rowid DESC LIMIT 1",
                              (nd["pubkey"],)).fetchone()
            if last is None or haversine_m(last["lat"], last["lon"],
                                           nd["lat"], nd["lon"]) > POSITION_MIN_MOVE_M:
                db.execute("INSERT INTO positions (pubkey, ts, lat, lon) VALUES (?,?,?,?)",
                           (nd["pubkey"], now, nd["lat"], nd["lon"]))

    def snapshot_census(self, day: str, counts: dict) -> bool:
        """One snapshot per day; the first call for a day wins. True if written."""
        datetime.strptime(day, "%Y-%m-%d")  # ValueError on a bad day
        with self._lock, self._db:
            cur = self._db.executemany(
                "INSERT OR IGNORE INTO census (day, type, count) VALUES (?,?,?)",
                [(day, t, max(0, _int_arg(counts.get(t, 0), "count")))
                 for t in CONTACT_TYPES])
            return cur.rowcount > 0

    def prune(self, now: float, companion_trails: bool) -> dict:
        """Apply retention and caps (R9, R10). Returns deleted row counts."""
        out = {}
        with self._lock, self._db:
            db = self._db
            if not companion_trails:
                out["companion_positions"] = db.execute(
                    "DELETE FROM positions WHERE pubkey IN"
                    " (SELECT pubkey FROM nodes_seen WHERE type IN (?,?))",
                    COMPANION_TYPES).rowcount
            long_cut = now - POSITIONS_KEEP_DAYS * DAY_S
            short_cut = now - COMPANION_TRAIL_DAYS * DAY_S
            out["old_positions"] = db.execute(
                "DELETE FROM positions WHERE ts < CASE WHEN pubkey IN"
                " (SELECT pubkey FROM nodes_seen WHERE type IN (?,?)) THEN ? ELSE ? END",
                (*LONG_TRAIL_TYPES, long_cut, short_cut)).rowcount
            out["excess_positions"] = db.execute(
                "DELETE FROM positions WHERE rowid IN (SELECT rowid FROM ("
                " SELECT rowid, ROW_NUMBER() OVER (PARTITION BY pubkey"
                " ORDER BY ts DESC, rowid DESC) AS rn FROM positions) WHERE rn > ?)",
                (POSITIONS_PER_NODE_MAX,)).rowcount
            cday = (datetime.fromtimestamp(now) - timedelta(days=CENSUS_KEEP_DAYS)
                    ).strftime("%Y-%m-%d")
            out["census"] = db.execute("DELETE FROM census WHERE day < ?",
                                       (cday,)).rowcount
            total = db.execute("SELECT COUNT(*) FROM nodes_seen").fetchone()[0]
            evicted = 0
            if total > NODES_SEEN_MAX:
                evicted = db.execute(
                    "DELETE FROM nodes_seen WHERE pubkey IN (SELECT pubkey FROM nodes_seen"
                    " ORDER BY last_seen ASC, pubkey LIMIT ?)",
                    (total - NODES_SEEN_MAX,)).rowcount
            out["nodes"] = evicted
            out["orphan_positions"] = db.execute(
                "DELETE FROM positions WHERE pubkey NOT IN"
                " (SELECT pubkey FROM nodes_seen)").rowcount
        return out

    # ---- reads ----
    def all_nodes(self) -> list:
        """Every stored node as a contract `node` dict (input for analytics)."""
        with self._lock:
            rows = self._db.execute(f"SELECT {_NODE_COLS} FROM nodes_seen").fetchall()
        return [{k: r[k] for k in _NODE_KEYS} for r in rows]

    def trail_pubkeys(self) -> set:
        """Pubkeys with a drawable trail (>= 2 points) for a type that keeps trails."""
        ph = ",".join("?" * len(self._trail_types))
        with self._lock:
            rows = self._db.execute(
                "SELECT p.pubkey FROM positions p JOIN nodes_seen n ON n.pubkey=p.pubkey"
                f" WHERE n.type IN ({ph}) GROUP BY p.pubkey HAVING COUNT(*) >= 2",
                self._trail_types).fetchall()
        return {r[0] for r in rows}

    def has_census(self, day: str) -> bool:
        with self._lock:
            return self._db.execute("SELECT 1 FROM census WHERE day=? LIMIT 1",
                                    (day,)).fetchone() is not None

    def census_days(self, n: int) -> list:
        """The most recent `n` snapshot days, oldest first."""
        n = max(0, _int_arg(n, "n"))
        with self._lock:
            rows = self._db.execute(
                "SELECT day, type, count FROM census WHERE day IN"
                " (SELECT DISTINCT day FROM census ORDER BY day DESC LIMIT ?)"
                " ORDER BY day", (n,)).fetchall()
        days = {}
        for r in rows:
            d = days.setdefault(r["day"], {"day": r["day"], **{t: 0 for t in CONTACT_TYPES}})
            if r["type"] in CONTACT_TYPES:
                d[r["type"]] = r["count"]
        return list(days.values())

    def nodes_page(self, view, type, offset, limit, now: float, sort=None, dir=None) -> dict:
        """R12 query. Raises ValueError for an unknown view/type/sort/dir or a non-int arg.
        ``sort`` (Revision 7) is one of _SORTS; empty or missing values go last either way, and
        pubkey breaks ties so pages are stable. No sort = the default order."""
        if sort is not None and (not isinstance(sort, str) or sort not in _SORTS):
            raise ValueError("unknown sort")
        if dir is not None and (not isinstance(dir, str) or dir not in ("asc", "desc")):
            raise ValueError("unknown dir")
        if not isinstance(view, str) or view not in _VIEWS:
            raise ValueError("unknown view")
        if not isinstance(type, str) or (type != "all" and type not in CONTACT_TYPES):
            raise ValueError("unknown type")
        offset = max(0, _int_arg(offset, "offset"))
        limit = min(max(_int_arg(limit, "limit"), 1), PAGE_LIMIT_MAX)
        since = day_start(now) if view == "new_today" else now - 7 * DAY_S
        where = f"({_VIEWS[view]}) AND (:type = 'all' OR type = :type)"
        order = _ORDER.get(view, _ORDER[None])
        if sort is not None:
            expr, is_text = _SORTS[sort]
            order = (f"{expr} IS NULL, {expr}{' COLLATE NOCASE' if is_text else ''}"
                     f" {'DESC' if dir == 'desc' else 'ASC'}, pubkey")
        args = {"since": since, "type": type, "limit": limit, "offset": offset}
        with self._lock:  # extra named params are ignored by sqlite3
            total = self._db.execute(
                f"SELECT COUNT(*) FROM nodes_seen WHERE {where}", args).fetchone()[0]
            rows = self._db.execute(
                f"SELECT {_NODE_COLS} FROM nodes_seen WHERE {where}"
                f" ORDER BY {order} LIMIT :limit OFFSET :offset", args).fetchall()
        return {"nodes": [{k: r[k] for k in _NODE_KEYS} for r in rows],
                "total": total, "offset": offset, "limit": limit}

    def trail(self, pubkey) -> dict:
        """Position history, oldest first; empty if trails aren't kept for its type."""
        pk = pubkey.strip().lower() if isinstance(pubkey, str) else ""
        if not PUBKEY_RE.match(pk):
            return {"pubkey": pk if PUBKEY_RE.match(pk) else "", "points": []}
        with self._lock:
            node = self._db.execute("SELECT type FROM nodes_seen WHERE pubkey=?",
                                    (pk,)).fetchone()
            pts = []
            if node is not None and node["type"] in self._trail_types:
                pts = [{"ts": r["ts"], "lat": r["lat"], "lon": r["lon"]} for r in
                       self._db.execute("SELECT ts, lat, lon FROM positions WHERE pubkey=?"
                                        " ORDER BY ts, rowid", (pk,))]
        return {"pubkey": pk, "points": pts}

    # ---- channels (Revision 4; L2, L3, L5) ----
    def set_channel_hasher(self, hash_of):
        """``hash_of(name) -> int``: the channel hash byte of a valid #name."""
        self._hash_of = hash_of

    def _days_before(self, now, days):
        return (datetime.fromtimestamp(now) - timedelta(days=days)).strftime("%Y-%m-%d")

    def ensure_builtin_names(self, now: float) -> None:
        with self._lock, self._db:
            self._db.executemany(
                "INSERT OR IGNORE INTO channel_names (name, hash, source, state, added_at)"
                " VALUES (?,?, 'builtin', 'candidate', ?)",
                [(n, self._hash_of(n), now) for n in BUILTIN_CHANNELS])

    def channel_names_by_hash(self) -> dict:
        """hash byte -> [name, ...] for every stored name (candidate or confirmed)."""
        out = {}
        with self._lock:
            for r in self._db.execute("SELECT name, hash FROM channel_names ORDER BY name"):
                out.setdefault(r["hash"], []).append(r["name"])
        return out

    def pending_names(self, since) -> list:
        """Candidates added after ``since`` (all candidates when None): (name, hash)."""
        with self._lock:
            rows = self._db.execute(
                "SELECT name, hash FROM channel_names WHERE state='candidate'"
                " AND (? IS NULL OR added_at > ?) ORDER BY name", (since, since)).fetchall()
        return [(r["name"], r["hash"]) for r in rows]

    def channel_hash_sets(self) -> tuple:
        """(hash bytes heard, hash bytes with a confirmed name)."""
        with self._lock:
            heard = {r[0] for r in self._db.execute("SELECT hash FROM channel_hashes")}
            named = {r[0] for r in self._db.execute(
                "SELECT DISTINCT hash FROM channel_names WHERE state='confirmed'")}
        return heard, named

    def record_packets(self, group_rows, scoped_rows, passes, tags, cursors,
                       now: float, sources=None) -> dict:
        """One transaction for a poll's packet lists, so a crash part-way counts nothing
        twice: ``group_rows`` [(hash, ts, day)] count per channel hash; ``scoped_rows``
        [(day, scoped)] feed scoped_days (L8); ``passes`` [(name, packet_hash, at)] are
        confirmations (L5); ``tags`` new tag candidates (already capped per poll, L3);
        ``cursors`` {key: value} poll_state to save with them; ``sources`` {name: source}
        for passing names not stored yet (N5: list, region or search)."""
        with self._lock, self._db:
            db = self._db
            for h, ts, day in group_rows:
                db.execute(
                    "INSERT INTO channel_hashes (hash, first_heard, last_heard, packets)"
                    " VALUES (?,?,?,1) ON CONFLICT(hash) DO UPDATE SET"
                    " first_heard=MIN(first_heard, excluded.first_heard),"
                    " last_heard=MAX(last_heard, excluded.last_heard), packets=packets+1",
                    (h, ts, ts))
                db.execute(
                    "INSERT INTO channel_days (hash, day, packets) VALUES (?,?,1)"
                    " ON CONFLICT(hash, day) DO UPDATE SET packets=packets+1", (h, day))
            for day, scoped in scoped_rows:
                db.execute(
                    "INSERT INTO scoped_days (day, scoped, unscoped) VALUES (?,?,?)"
                    " ON CONFLICT(day) DO UPDATE SET scoped=scoped+excluded.scoped,"
                    " unscoped=unscoped+excluded.unscoped",
                    (day, int(bool(scoped)), int(not scoped)))
            confirmed = self._confirm_many(passes, now, sources)
            added = self._add_tags(tags, now)
            for key, value in cursors.items():
                self._set_state(key, value)
        return {"confirmed": confirmed, "tags_added": added}

    def confirm(self, passes, now: float, sources=None) -> int:
        """Record probe passes outside a poll's batch (the retest, the search). Returns
        new confirmations."""
        with self._lock, self._db:
            return self._confirm_many(passes, now, sources)

    def _confirm_many(self, passes, now, sources=None):
        """L5: a name gains one confirmation per distinct packet_hash; relay copies (the
        same packet_hash) count once. Returns how many names became confirmed.

        N5: a name in ``sources`` that is not stored yet (an unstored list, region or
        search candidate) gets its row with its first pass; a pass for any other unknown
        name (one evicted meanwhile) is dropped."""
        db, newly, inserted = self._db, 0, False
        for name, packet_hash, at in passes:
            if db.execute("SELECT 1 FROM channel_names WHERE name=?", (name,)).fetchone() \
                    is None:
                source = (sources or {}).get(name)
                if source not in _AUTO_SOURCES:
                    continue
                db.execute(
                    "INSERT INTO channel_names (name, hash, source, state, added_at)"
                    " VALUES (?,?,?, 'candidate', ?)", (name, self._hash_of(name), source, now))
                inserted = True
            cur = db.execute("INSERT OR IGNORE INTO channel_seen (name, packet_hash, at)"
                             " VALUES (?,?,?)", (name, packet_hash, at))
            if cur.rowcount != 1:
                continue
            db.execute("UPDATE channel_names SET confirmations=confirmations+1 WHERE name=?",
                       (name,))
            newly += db.execute(
                "UPDATE channel_names SET state='confirmed', confirmed_at=? WHERE name=?"
                " AND state='candidate' AND confirmations>=?",
                (now, name, CONFIRMATIONS_NEEDED)).rowcount
        if inserted:
            self._evict_tags()
        return newly

    def _add_tags(self, tags, now):
        """New ``tag`` candidates, then L3 eviction: past CANDIDATES_MAX names, the ones
        found automatically (harvested, list, region, search) go first (candidates before
        confirmed, oldest first). Built-in and operator names are never evicted."""
        db, added = self._db, 0
        for name in tags:
            added += db.execute(
                "INSERT OR IGNORE INTO channel_names (name, hash, source, state, added_at)"
                " VALUES (?,?, 'tag', 'candidate', ?)",
                (name, self._hash_of(name), now)).rowcount
        self._evict_tags()
        return added

    def _evict_tags(self):
        db = self._db
        total = db.execute("SELECT COUNT(*) FROM channel_names").fetchone()[0]
        if total <= CANDIDATES_MAX:
            return
        gone = [r[0] for r in db.execute(
            "SELECT name FROM channel_names WHERE source IN (%s)" % ",".join(
                "?" * len(_AUTO_SOURCES)) +
            " ORDER BY state='confirmed', added_at, name LIMIT ?",
            (*_AUTO_SOURCES, total - CANDIDATES_MAX))]
        db.executemany("DELETE FROM channel_names WHERE name=?", [(n,) for n in gone])
        db.executemany("DELETE FROM channel_seen WHERE name=?", [(n,) for n in gone])

    def add_operator_name(self, name: str, now: float) -> dict:
        """L3/L11, N1: the name as given and lowercased (one name when they are the same;
        the pair counts once towards OPERATOR_NAMES_MAX). An existing automatically found
        name becomes operator-owned (never evicted); a built-in one stays built-in.
        ValueError past OPERATOR_NAMES_MAX operator names. Returns the given name's row."""
        variants = [name] if name.lower() == name else [name, name.lower()]
        with self._lock, self._db:
            db = self._db
            rows = {v: db.execute("SELECT source, state FROM channel_names WHERE name=?",
                                  (v,)).fetchone() for v in variants}
            if any(r is None or r["source"] in _AUTO_SOURCES for r in rows.values()):
                self._check_operator_room(name)
            for v, row in rows.items():
                if row is None:
                    db.execute(
                        "INSERT INTO channel_names (name, hash, source, state, added_at)"
                        " VALUES (?,?, 'operator', 'candidate', ?)", (v, self._hash_of(v), now))
                elif row["source"] in _AUTO_SOURCES:
                    db.execute("UPDATE channel_names SET source='operator' WHERE name=?", (v,))
            self._evict_tags()
            row = rows[name]
            return {"name": name, "state": row["state"] if row is not None else "candidate"}

    def _check_operator_room(self, name):
        """At most OPERATOR_NAMES_MAX operator names, counting a name and its case
        variants once (N1). ``name`` (or a variant of it) already added always fits."""
        low = {r[0] for r in self._db.execute(
            "SELECT DISTINCT lower(name) FROM channel_names WHERE source='operator'")}
        if name.lower() not in low and len(low) >= OPERATOR_NAMES_MAX:
            raise ValueError("at most %d channel names can be added" % OPERATOR_NAMES_MAX)

    def remove_operator_name(self, name: str) -> bool:
        """Only names the operator added can be removed (built-in and found ones can be
        hidden instead). N1: removes the operator's case variants of the name too (they
        were added together)."""
        with self._lock, self._db:
            gone = [r[0] for r in self._db.execute(
                "SELECT name FROM channel_names WHERE lower(name)=? AND source='operator'",
                (name.lower(),))]
            self._db.executemany("DELETE FROM channel_names WHERE name=?",
                                 [(n,) for n in gone])
            self._db.executemany("DELETE FROM channel_seen WHERE name=?", [(n,) for n in gone])
            return bool(gone)

    def hide_name(self, name: str) -> bool:
        """L2: hide one name. False: no such name."""
        with self._lock, self._db:
            return self._db.execute("UPDATE channel_names SET hidden=1 WHERE name=?",
                                    (name,)).rowcount == 1

    def reveal_name(self, name: str) -> bool:
        """Unhide and unmask one name, and its hash byte's own hidden flag. False: no such
        name."""
        with self._lock, self._db:
            row = self._db.execute("SELECT hash FROM channel_names WHERE name=?",
                                   (name,)).fetchone()
            if row is None:
                return False
            self._db.execute("UPDATE channel_names SET hidden=0, revealed=1 WHERE name=?",
                             (name,))
            self._db.execute("DELETE FROM hidden_hashes WHERE hash=?", (row[0],))
            return True

    def hide_hash(self, h: int) -> None:
        """Hide a hash byte's row (named or not) and every name with that byte."""
        with self._lock, self._db:
            self._db.execute("INSERT OR IGNORE INTO hidden_hashes (hash) VALUES (?)", (h,))
            self._db.execute("UPDATE channel_names SET hidden=1 WHERE hash=?", (h,))

    def reveal_hash(self, h: int) -> None:
        """Unhide a hash byte's row, and unhide and unmask every name with that byte."""
        with self._lock, self._db:
            self._db.execute("DELETE FROM hidden_hashes WHERE hash=?", (h,))
            self._db.execute("UPDATE channel_names SET hidden=0, revealed=1 WHERE hash=?",
                             (h,))

    def channel_rows(self, now: float, days: int) -> dict:
        """What the runtime `channels` block is built from (analytics.channels_view)."""
        cut = self._days_before(now, days)
        with self._lock:
            hashes = [dict(r) for r in self._db.execute("SELECT * FROM channel_hashes")]
            day_rows = [dict(r) for r in self._db.execute(
                "SELECT hash, day, packets FROM channel_days WHERE day >= ?"
                " ORDER BY day", (cut,))]
            names = [dict(r) for r in self._db.execute(
                "SELECT name, hash, source, state, confirmations, confirmed_at, added_at,"
                " hidden, revealed FROM channel_names")]
            hidden = {r[0] for r in self._db.execute("SELECT hash FROM hidden_hashes")}
        return {"hashes": hashes, "days": day_rows, "names": names, "hidden_hashes": hidden}

    # ---- regions (Revision 4; L6, L7, L8) ----
    def region_names(self) -> list:
        with self._lock:
            return [r[0] for r in self._db.execute("SELECT name FROM regions ORDER BY name")]

    def upsert_regions(self, wanted, now: float) -> None:
        """``wanted`` [(name, source)] in priority order (served, then neighbours by how
        many declare them). Names keep their strongest source. Past REGION_CANDIDATES_MAX,
        names nobody declares now (and the operator did not add) are evicted oldest
        first; whatever still does not fit is not added (L6)."""
        with self._lock, self._db:
            db = self._db
            rows = db.execute("SELECT name, source, added_at FROM regions").fetchall()
            current = {r["name"]: r["source"] for r in rows}
            declared = {n for n, _ in wanted}
            evictable = sorted(((r["added_at"], r["name"]) for r in rows
                                if r["source"] != "operator" and r["name"] not in declared),
                               reverse=True)  # pop() takes the oldest
            for name, source in wanted:
                old = current.get(name)
                if old is not None:
                    if _REGION_RANK[source] > _REGION_RANK.get(old, 0):
                        db.execute("UPDATE regions SET source=? WHERE name=?", (source, name))
                        current[name] = source
                    continue
                if len(current) >= REGION_CANDIDATES_MAX:
                    if not evictable:
                        continue
                    victim = evictable.pop()[1]
                    db.execute("DELETE FROM regions WHERE name=?", (victim,))
                    del current[victim]
                db.execute("INSERT INTO regions (name, source, added_at) VALUES (?,?,?)",
                           (name, source, now))
                current[name] = source

    def add_operator_region(self, name: str, now: float) -> None:
        """ValueError when REGION_CANDIDATES_MAX names are already operator-added."""
        with self._lock, self._db:
            db = self._db
            if db.execute("UPDATE regions SET source='operator' WHERE name=?",
                          (name,)).rowcount:
                return
            total = db.execute("SELECT COUNT(*) FROM regions").fetchone()[0]
            if total >= REGION_CANDIDATES_MAX:
                victim = db.execute("SELECT name FROM regions WHERE source != 'operator'"
                                    " ORDER BY added_at, name LIMIT 1").fetchone()
                if victim is None:
                    raise ValueError("at most %d regions" % REGION_CANDIDATES_MAX)
                db.execute("DELETE FROM regions WHERE name=?", (victim[0],))
            db.execute("INSERT INTO regions (name, source, added_at) VALUES (?, 'operator', ?)",
                       (name, now))

    def remove_operator_region(self, name: str) -> bool:
        """Only operator-added regions; a name a neighbour still declares comes back on the
        next poll as a neighbour one."""
        with self._lock, self._db:
            return bool(self._db.execute("DELETE FROM regions WHERE name=? AND"
                                         " source='operator'", (name,)).rowcount)

    def node_names(self, pubkeys) -> dict:
        """pubkey -> stored (sanitised) node name, for the given pubkeys."""
        keys = sorted(set(pubkeys))
        out = {}
        with self._lock:
            for i in range(0, len(keys), 500):
                chunk = keys[i:i + 500]
                out.update((r[0], r[1]) for r in self._db.execute(
                    "SELECT pubkey, name FROM nodes_seen WHERE pubkey IN (%s)"
                    % ",".join("?" * len(chunk)), chunk))
        return out

    def operator_regions(self) -> list:
        with self._lock:
            return [r[0] for r in self._db.execute(
                "SELECT name FROM regions WHERE source='operator' ORDER BY name")]

    def unsampled(self, packet_hashes) -> set:
        """The given (lowercase) packet hashes not yet in region_seen."""
        hashes = sorted(set(packet_hashes))
        seen = set()
        with self._lock:
            for i in range(0, len(hashes), 500):
                chunk = hashes[i:i + 500]
                seen.update(r[0] for r in self._db.execute(
                    "SELECT packet_hash FROM region_seen WHERE packet_hash IN (%s)"
                    % ",".join("?" * len(chunk)), chunk))
        return set(hashes) - seen

    def record_sample(self, packet_hash: str, name, at: float, day: str) -> bool:
        """One sampled packet (L7): ``name`` is its one matching region or None. Counted
        once per packet_hash. True if it was new."""
        with self._lock, self._db:
            new = self._db.execute(
                "INSERT OR IGNORE INTO region_seen (packet_hash, name, at) VALUES (?,?,?)",
                (packet_hash, name, at)).rowcount == 1
            if new and name is not None:
                self._db.execute(
                    "INSERT INTO region_days (name, day, packets) VALUES (?,?,1)"
                    " ON CONFLICT(name, day) DO UPDATE SET packets=packets+1", (name, day))
            return new

    def region_rows(self, now: float, days: int) -> dict:
        """What the runtime `regions` block is built from (analytics.regions_view)."""
        cut = self._days_before(now, days)
        week = now - 7 * DAY_S
        with self._lock:
            db = self._db
            day_rows = [dict(r) for r in db.execute(
                "SELECT name, day, packets FROM region_days WHERE day >= ? ORDER BY day",
                (cut,))]
            last = {r[0]: r[1] for r in db.execute(
                "SELECT name, MAX(at) FROM region_seen WHERE name IS NOT NULL GROUP BY name")}
            scoped = [dict(r) for r in db.execute(
                "SELECT day, scoped, unscoped FROM scoped_days WHERE day >= ? ORDER BY day",
                (cut,))]
            total, unmatched = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(name IS NULL), 0) FROM region_seen"
                " WHERE at >= ?", (week,)).fetchone()
        return {"days": day_rows, "last_seen": last, "scoped": scoped,
                "sampled_7d": total, "unmatched_7d": unmatched}

    # ---- poll state (cursors, the last retest) ----
    def get_state(self, key: str):
        with self._lock:
            row = self._db.execute("SELECT value FROM poll_state WHERE key=?",
                                   (key,)).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row[0])
        except ValueError:
            return None

    def set_state(self, key: str, value) -> None:
        with self._lock, self._db:
            self._set_state(key, value)

    def _set_state(self, key, value):
        self._db.execute("INSERT INTO poll_state (key, value) VALUES (?,?) ON CONFLICT(key)"
                         " DO UPDATE SET value=excluded.value", (key, json.dumps(value)))

    def prune_mesh(self, now: float) -> dict:
        """Retention for channels and regions (Revision 4)."""
        out = {}
        seen_cut = now - SEEN_KEEP_DAYS * DAY_S
        with self._lock, self._db:
            db = self._db
            out["channel_days"] = db.execute(
                "DELETE FROM channel_days WHERE day < ?",
                (self._days_before(now, CHANNEL_DAYS_KEEP),)).rowcount
            out["channel_seen"] = db.execute("DELETE FROM channel_seen WHERE at < ?",
                                             (seen_cut,)).rowcount
            out["region_days"] = db.execute(
                "DELETE FROM region_days WHERE day < ?",
                (self._days_before(now, REGION_DAYS_KEEP),)).rowcount
            out["region_seen"] = db.execute("DELETE FROM region_seen WHERE at < ?",
                                            (seen_cut,)).rowcount
            out["scoped_days"] = db.execute(
                "DELETE FROM scoped_days WHERE day < ?",
                (self._days_before(now, SCOPED_DAYS_KEEP),)).rowcount
        return out
