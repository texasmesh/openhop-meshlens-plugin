"""Pure analytics over advert rows (no I/O). See docs/DESIGN.md, Revision 1."""

import math
import re
from datetime import datetime

from .constants import (
    COLLISION_ACTIVE_DAYS, COLLISION_GROUPS_MAX, COLLISION_WINDOW_DAYS,
    CONTACT_TYPES, MAP_NODES_MAX, MAP_WINDOW_DAYS, NAME_MAX, PUBKEY_RE,
)

DAY_S = 86400.0
OTHER_TYPE = "Other"

# C0, DEL, C1, line/paragraph separators, bidi marks/embeddings/overrides/isolates,
# and lone surrogates (which cannot be encoded as UTF-8).
_STRIP_RE = re.compile(
    "[\u0000-\u001f\u007f-\u009f؜‎‏  "
    "‪-‮⁦-⁩\ud800-\udfff]")


def _num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = float(v)
    return v if math.isfinite(v) else None


def clean_name(v) -> str:
    if not isinstance(v, str):
        return ""
    return _STRIP_RE.sub("", v).strip()[:NAME_MAX].strip()


def _position(lat, lon):
    lat, lon = _num(lat), _num(lon)
    if lat is None or lon is None:
        return None, None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None, None
    if lat == 0.0 and lon == 0.0:
        return None, None
    return lat, lon


def _count(v) -> int:
    n = _num(v)
    if n is None or n < 0 or n != int(n):
        return 0
    return min(int(n), 2 ** 62)


def sanitize_advert(row) -> "dict | None":
    """Return a clean node dict or None if the row must be dropped (R7)."""
    if not isinstance(row, dict):
        return None
    pk = row.get("pubkey")
    if not isinstance(pk, str):
        return None
    pk = pk.strip().lower()
    if not PUBKEY_RE.match(pk):
        return None
    ctype = row.get("contact_type")
    if ctype not in CONTACT_TYPES:
        ctype = OTHER_TYPE
    lat, lon = _position(row.get("latitude"), row.get("longitude"))
    first, last = _num(row.get("first_seen")), _num(row.get("last_seen"))
    first = first if first is not None and first >= 0 else None
    last = last if last is not None and last >= 0 else None
    if first is None:
        first = last if last is not None else 0.0
    if last is None:
        last = first
    return {"pubkey": pk, "name": clean_name(row.get("node_name")), "type": ctype,
            "lat": lat, "lon": lon, "first_seen": first, "last_seen": last,
            "advert_count": _count(row.get("advert_count"))}


def haversine_m(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371008.8 * math.asin(min(1.0, math.sqrt(a)))


def day_start(now: float) -> float:
    """Epoch seconds of local midnight at or before `now`."""
    return datetime.fromtimestamp(now).replace(
        hour=0, minute=0, second=0, microsecond=0).timestamp()


def effective_first_seen(node) -> float:
    """Earliest of our own and openHop's first-seen (robust to openHop resets)."""
    vals = [v for v in (node.get("first_seen_ours"), node.get("first_seen"))
            if isinstance(v, (int, float))]
    return min(vals) if vals else 0.0


def collisions(nodes, now: float) -> dict:
    """Repeaters heard in the window sharing the first N bytes of their pubkey."""
    cutoff = now - COLLISION_WINDOW_DAYS * DAY_S
    active_cutoff = now - COLLISION_ACTIVE_DAYS * DAY_S
    reps = [n for n in nodes if n.get("type") == "Repeater" and n["last_seen"] >= cutoff]
    out = {}
    for size in (1, 2, 3):
        buckets = {}
        for n in reps:
            buckets.setdefault(n["pubkey"][:2 * size], []).append(n)
        groups = []
        for prefix, members in buckets.items():
            if len(members) < 2:
                continue
            members.sort(key=lambda m: (-m["last_seen"], m["pubkey"]))
            groups.append({"prefix": prefix, "nodes": [
                {"pubkey": m["pubkey"], "name": m["name"], "last_seen": m["last_seen"],
                 "active": m["last_seen"] >= active_cutoff} for m in members]})
        groups.sort(key=lambda g: (-len(g["nodes"]), g["prefix"]))
        out[str(size)] = groups[:COLLISION_GROUPS_MAX]
    return out


def map_nodes(nodes, now: float, trail_pubkeys) -> list:
    cutoff = now - MAP_WINDOW_DAYS * DAY_S
    trail_pubkeys = set(trail_pubkeys)
    sel = [n for n in nodes if n.get("lat") is not None and n.get("lon") is not None
           and n["last_seen"] >= cutoff]
    sel.sort(key=lambda n: (-n["last_seen"], n["pubkey"]))
    return [{"pubkey": n["pubkey"], "name": n["name"], "type": n["type"],
             "lat": n["lat"], "lon": n["lon"], "last_seen": n["last_seen"],
             "first_seen": effective_first_seen(n) or None,
             "advert_count": n.get("advert_count"),
             "has_trail": n["pubkey"] in trail_pubkeys} for n in sel[:MAP_NODES_MAX]]


def summary(nodes, now: float) -> dict:
    """Counts over all stored nodes. Type "Other" counts in nodes_total only.

    new_today: first seen since local midnight; new_week: in the last 7 days
    (by effective_first_seen, so an install's first poll does not flood it).
    """
    by_type = {t: 0 for t in CONTACT_TYPES}
    today, week = day_start(now), now - 7 * DAY_S
    total = pos = new_today = new_week = 0
    for n in nodes:
        total += 1
        if n.get("type") in by_type:
            by_type[n["type"]] += 1
        if n.get("lat") is not None and n.get("lon") is not None:
            pos += 1
        f = effective_first_seen(n)
        new_today += f >= today
        new_week += f >= week
    return {"nodes_total": total, "with_position": pos, "by_type": by_type,
            "new_today": new_today, "new_week": new_week}
