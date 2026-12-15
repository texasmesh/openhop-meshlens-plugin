"""Pure analytics over advert rows (no I/O). See docs/DESIGN.md, Revision 1."""

import math
import re
from datetime import datetime

from .constants import (
    CHANNEL_LIST_MAX, COLLISION_ACTIVE_DAYS, COLLISION_GROUPS_MAX, COLLISION_WINDOW_DAYS,
    CONTACT_TYPES, MAP_NODES_MAX, MAP_WINDOW_DAYS, MASK_LEN, NAME_MAX, PUBKEY_RE,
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


# ---------------------------------------------------------------- channels and regions

_VOWELS = set("aeiouy")
_MASKED_SOURCES = ("tag", "search")  # L2, N6


def looks_random(name: str) -> bool:
    """L2 heuristic for a harvested name that may be a private-ish key word: a hex-like run
    of 8+ with digits and letters, 5+ consonants in a row, 4+ digits among 3+ letters, or
    letters and digits alternating 3+ times (``zx9q4k``)."""
    body = name.lstrip("#")
    letters = [c for c in body if c.isalpha()]
    digits = sum(c.isdigit() for c in body)
    if len(body) >= 8 and all(c in "0123456789abcdef" for c in body) and digits and letters:
        return True
    run = best = 0
    for c in body:
        run = run + 1 if c.isalpha() and c not in _VOWELS else 0
        best = max(best, run)
    kinds = ["d" if c.isdigit() else "a" for c in body if c.isalnum()]
    switches = sum(1 for x, y in zip(kinds, kinds[1:]) if x != y)
    return best >= 5 or (digits >= 4 and len(letters) >= 3) or switches >= 3


def masked(name: str) -> str:
    return name[:3] + "\u2026"


def window_sum(by_day: dict, now: float, days: int) -> int:
    """Packets in the trailing ``days`` * 24 h from daily counts: whole days inside the
    window count fully, the day the window starts in counts pro rata."""
    start = now - days * DAY_S
    total = 0.0
    for day, n in by_day.items():
        d0 = datetime.strptime(day, "%Y-%m-%d").timestamp()
        d1 = datetime.fromtimestamp(d0 + 1.5 * DAY_S).replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp()  # next local midnight
        if d1 <= start or d0 > now:
            continue
        total += n * (1.0 if d0 >= start else (d1 - start) / (d1 - d0))
    return int(round(total))


def channels_view(rows: dict, now: float) -> list:
    """runtime `channels.list` (Revision 4): one entry per hash byte heard (or confirmed by
    a retest), named by its best name. L2/N6: harvested and searched names that are long or
    random-looking are masked until revealed (list and region names never are); a hidden
    row has no name."""
    by_hash: dict = {}
    for n in rows["names"]:
        by_hash.setdefault(n["hash"], []).append(n)
    days: dict = {}
    for r in rows["days"]:
        days.setdefault(r["hash"], {})[r["day"]] = r["packets"]
    heard = {r["hash"]: r for r in rows["hashes"]}
    hidden_hashes = rows.get("hidden_hashes", set())
    hashes = set(heard) | {h for h, ns in by_hash.items()
                           if any(n["state"] == "confirmed" for n in ns)}
    out = []
    for h in hashes:
        names = by_hash.get(h, [])
        conf = sorted((n for n in names if n["state"] == "confirmed"),
                      key=lambda n: (-n["confirmations"], n["confirmed_at"] or 0, n["name"]))
        cand = sorted((n for n in names if n["state"] == "candidate"
                       and n["source"] in ("builtin", "operator")), key=lambda n: n["name"])
        best = conf[0] if conf else (cand[0] if cand else None)
        state = "unnamed" if best is None else best["state"]
        hidden = h in hidden_hashes or bool(best and best["hidden"])
        mask = bool(best and not hidden and best["source"] in _MASKED_SOURCES
                    and not best["revealed"]
                    and (len(best["name"]) > MASK_LEN or looks_random(best["name"])))
        name = None
        if best is not None and not hidden:
            name = masked(best["name"]) if mask else best["name"]
        h_days = days.get(h, {})
        row = heard.get(h)
        out.append({
            "hash": "%02x" % h, "name": name, "masked": mask, "hidden": hidden,
            "source": best["source"] if best else None, "state": state,
            "packets_24h": window_sum(h_days, now, 1), "packets_7d": window_sum(h_days, now, 7),
            "first_heard": row["first_heard"] if row else None,
            "last_heard": row["last_heard"] if row else None,
            "days": [{"day": d, "packets": n} for d, n in sorted(h_days.items())]})
    out.sort(key=lambda e: (-e["packets_7d"], -(e["last_heard"] or 0), e["hash"]))
    return out[:CHANNEL_LIST_MAX]


def regions_view(rows: dict, now: float) -> dict:
    """runtime `regions.traffic`, `scope_share` and `sampled` (not `last_poll`)."""
    days: dict = {}
    for r in rows["days"]:
        days.setdefault(r["name"], {})[r["day"]] = r["packets"]
    traffic = [{"name": name, "packets_24h": window_sum(d, now, 1),
                "packets_7d": window_sum(d, now, 7),
                "last_seen": rows["last_seen"].get(name),
                "days": [{"day": k, "packets": v} for k, v in sorted(d.items())]}
               for name, d in days.items()]
    traffic.sort(key=lambda t: (-t["packets_7d"], t["name"]))
    scoped = {r["day"]: r["scoped"] for r in rows["scoped"]}
    unscoped = {r["day"]: r["unscoped"] for r in rows["scoped"]}
    return {"traffic": traffic,
            "scope_share": {"scoped_7d": window_sum(scoped, now, 7),
                            "unscoped_7d": window_sum(unscoped, now, 7)},
            "sampled": {"total_7d": rows["sampled_7d"], "unmatched_7d": rows["unmatched_7d"]}}
