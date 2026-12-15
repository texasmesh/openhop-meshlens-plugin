"""SQLite store for Mesh Lens (WAL, secure_delete). See docs/DESIGN.md, Revision 1."""

import os
import sqlite3
import threading
from datetime import datetime, timedelta

from .analytics import DAY_S, day_start, haversine_m, sanitize_advert
from .constants import (
    CENSUS_KEEP_DAYS, COMPANION_TRAIL_DAYS, CONTACT_TYPES, NODES_SEEN_MAX,
    PAGE_LIMIT_MAX, POSITION_MIN_MOVE_M, POSITIONS_KEEP_DAYS,
    POSITIONS_PER_NODE_MAX, PUBKEY_RE, TRAIL_TYPES_DEFAULT,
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
"""

_EFF_FIRST = "MIN(first_seen_ours, first_seen_openhop)"
_VIEWS = {  # fixed fragments only; never built from input
    "new_today": f"{_EFF_FIRST} >= :since",
    "new_week": f"{_EFF_FIRST} >= :since",
    "new_since_install":
        f"{_EFF_FIRST} >= (SELECT MIN(first_seen_ours) FROM nodes_seen)",
    "all": "1",
}
_ORDER = {"all": "last_seen DESC, pubkey", None: f"{_EFF_FIRST} DESC, pubkey"}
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

    def nodes_page(self, view, type, offset, limit, now: float) -> dict:
        """R12 query. Raises ValueError for an unknown view/type or a non-int arg."""
        if not isinstance(view, str) or view not in _VIEWS:
            raise ValueError("unknown view")
        if not isinstance(type, str) or (type != "all" and type not in CONTACT_TYPES):
            raise ValueError("unknown type")
        offset = max(0, _int_arg(offset, "offset"))
        limit = min(max(_int_arg(limit, "limit"), 1), PAGE_LIMIT_MAX)
        since = day_start(now) if view == "new_today" else now - 7 * DAY_S
        where = f"({_VIEWS[view]}) AND (:type = 'all' OR type = :type)"
        order = _ORDER.get(view, _ORDER[None])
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
