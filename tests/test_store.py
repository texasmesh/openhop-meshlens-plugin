import os
from datetime import datetime, timedelta

import pytest

from meshlens import store as st
from meshlens.store import Store

NOW = 1_800_000_000.0
DAY = 86400.0
LAT, LON = 40.0, -75.0
M_PER_DEG_LAT = 111_195.0


def pk(c, i=0):
    return (c * 64)[:60] + f"{i:04x}"


def adv(key, type="Repeater", lat=LAT, lon=LON, first=NOW - 100, last=NOW - 50, name="n", count=1):
    return {"pubkey": key, "node_name": name, "contact_type": type, "latitude": lat,
            "longitude": lon, "first_seen": first, "last_seen": last, "advert_count": count}


@pytest.fixture
def s(tmp_path):
    store = Store(tmp_path / "meshlens.db")
    yield store
    store.close()


def count(s, table):
    return s._db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_pragmas_and_perms(tmp_path):
    p = tmp_path / "x.db"
    s = Store(p)
    assert s._db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert s._db.execute("PRAGMA secure_delete").fetchone()[0] == 1
    assert os.stat(p).st_mode & 0o777 == 0o600
    s.close()


def test_upsert_sanitizes_and_drops(s):
    n = s.upsert_nodes([adv(pk("a"), name="x\n‮<b>"), adv("bad"), "junk",
                        adv(pk("b"), type="Weird")], NOW)
    assert n == 2
    nodes = {x["pubkey"]: x for x in s.all_nodes()}
    assert nodes[pk("a")]["name"] == "x<b>"
    assert nodes[pk("b")]["type"] == "Other"


def test_first_seen_ours_survives_openhop_reset(s):
    k = pk("a")
    s.upsert_nodes([adv(k, first=NOW - 20 * DAY, last=NOW - 20 * DAY)], NOW - 20 * DAY)
    s.upsert_nodes([adv(k, first=NOW - 1000, last=NOW - 10)], NOW)  # openHop reset first_seen
    node = s.all_nodes()[0]
    assert node["first_seen_ours"] == NOW - 20 * DAY
    assert node["last_seen"] == NOW - 10
    # not "new this week" despite openHop's reset
    assert s.nodes_page("new_week", "all", 0, 10, NOW)["total"] == 0
    assert s.nodes_page("all", "all", 0, 10, NOW)["total"] == 1


def test_future_timestamps_clamped_and_last_seen_monotonic(s):
    k = pk("a")
    s.upsert_nodes([adv(k, first=NOW + 9e6, last=NOW + 9e6)], NOW)
    assert s.all_nodes()[0]["last_seen"] == NOW
    s.upsert_nodes([adv(k, last=NOW - 500)], NOW + 10)
    assert s.all_nodes()[0]["last_seen"] == NOW


def test_nodes_page_views(s):
    today = st.day_start(NOW)
    s.upsert_nodes([adv(pk("a"), first=NOW - 30 * DAY, last=NOW - 30 * DAY)], NOW - 40 * DAY)
    s.upsert_nodes([adv(pk("b"), first=today + 5, last=today + 5)], today + 6)
    s.upsert_nodes([adv(pk("c"), first=NOW - 3 * DAY, last=NOW - 3 * DAY)], NOW - 3 * DAY)
    def page(v, t="all"):
        return s.nodes_page(v, t, 0, 50, NOW)

    assert [n["pubkey"] for n in page("new_today")["nodes"]] == [pk("b")]
    assert [n["pubkey"] for n in page("new_week")["nodes"]] == [pk("b"), pk("c")]
    # install = first_seen_ours of 'a' (NOW-40d); all three are newer in openHop's eyes? a is not.
    assert page("all")["total"] == 3
    r = page("new_since_install")
    assert {n["pubkey"] for n in r["nodes"]} == {pk("a"), pk("b"), pk("c")}
    assert set(r["nodes"][0]) == {"pubkey", "name", "type", "lat", "lon", "first_seen",
                                  "first_seen_ours", "last_seen", "advert_count"}
    assert page("all", "Sensor")["total"] == 0
    assert page("all", "Repeater")["total"] == 3


def test_new_since_install_excludes_preexisting(s):
    # first poll: nodes openHop already knew about
    s.upsert_nodes([adv(pk("a"), first=NOW - 20 * DAY)], NOW - DAY)
    # later poll: a genuinely new node
    s.upsert_nodes([adv(pk("b"), first=NOW - 100, last=NOW - 100)], NOW)
    r = s.nodes_page("new_since_install", "all", 0, 10, NOW)
    assert [n["pubkey"] for n in r["nodes"]] == [pk("b")]


def test_nodes_page_validation_and_clamp(s):
    s.upsert_nodes([adv(pk("a", i)) for i in range(5)], NOW)
    for view, typ in [("bogus", "all"), ("all", "bogus"), (None, "all"), ("all", None),
                      ("ALL", "all"), ("all", "repeater"), ("all", ["all"])]:
        with pytest.raises(ValueError):
            s.nodes_page(view, typ, 0, 10, NOW)
    for off, lim in [("0", 10), (0, "10"), (True, 10), (0, 1.5), (None, 1)]:
        with pytest.raises(ValueError):
            s.nodes_page("all", "all", off, lim, NOW)
    assert s.nodes_page("all", "all", 0, 10**9, NOW)["limit"] == st.PAGE_LIMIT_MAX
    assert s.nodes_page("all", "all", 0, 0, NOW)["limit"] == 1
    assert s.nodes_page("all", "all", 0, -5, NOW)["limit"] == 1
    r = s.nodes_page("all", "all", -3, 2, NOW)
    assert r["offset"] == 0 and len(r["nodes"]) == 2 and r["total"] == 5
    assert len(s.nodes_page("all", "all", 4, 2, NOW)["nodes"]) == 1


def test_sql_injection_has_no_effect(s):
    s.upsert_nodes([adv(pk("a"))], NOW)
    evil = ["all'; DROP TABLE nodes_seen; --", "1 OR 1=1", "all\" OR \"1\"=\"1"]
    for e in evil:
        with pytest.raises(ValueError):
            s.nodes_page(e, "all", 0, 10, NOW)
        with pytest.raises(ValueError):
            s.nodes_page("all", e, 0, 10, NOW)
        assert s.trail(e)["points"] == []
        with pytest.raises(ValueError):
            s.nodes_page("all", "all", e, 10, NOW)
    assert s.trail(pk("a") + "'; DROP TABLE positions;--")["points"] == []
    assert count(s, "nodes_seen") == 1
    assert s.nodes_page("all", "all", 0, 10, NOW)["total"] == 1
    # hostile names are data, not SQL
    s.upsert_nodes([adv(pk("b"), name="'); DROP TABLE nodes_seen;--")], NOW)
    assert count(s, "nodes_seen") == 2


def move(lat, meters):
    return lat + meters / M_PER_DEG_LAT


def test_trail_threshold_50m(s):
    k = pk("a")
    s.upsert_nodes([adv(k, lat=LAT)], NOW)
    s.upsert_nodes([adv(k, lat=move(LAT, 30))], NOW + 1)    # under 50 m
    s.upsert_nodes([adv(k, lat=move(LAT, 40))], NOW + 2)    # still < 50 m from LAT
    assert len(s.trail(k)["points"]) == 1
    s.upsert_nodes([adv(k, lat=move(LAT, 80))], NOW + 3)    # > 50 m from last stored point
    pts = s.trail(k)["points"]
    assert len(pts) == 2 and pts[1]["ts"] == NOW + 3
    assert s.trail(k)["pubkey"] == k
    assert s.trail_pubkeys() == {k}


def test_trail_threshold_is_from_last_stored_point(s):
    k = pk("a")
    # steps of 40 m: stored at 0 and 80; 120 is only 40 m from the last stored point
    for i, m in enumerate([0, 40, 80, 120]):
        s.upsert_nodes([adv(k, lat=move(LAT, m))], NOW + i)
    assert len(s.trail(k)["points"]) == 2


def test_trail_types(s):
    keys = {t: pk(c) for t, c in [("Repeater", "a"), ("Room Server", "b"),
                                  ("Chat Node", "c"), ("Sensor", "d")]}
    def feed(now):
        for i, (t, k) in enumerate(keys.items()):
            s.upsert_nodes([adv(k, type=t, lat=move(LAT, 1000 * now))], NOW + now)
    feed(0), feed(1)
    assert len(s.trail(keys["Repeater"])["points"]) == 2
    assert len(s.trail(keys["Room Server"])["points"]) == 2
    assert s.trail(keys["Chat Node"])["points"] == []
    assert s.trail(keys["Sensor"])["points"] == []
    assert count(s, "positions") == 4
    s.set_trail_types(["Repeater", "Room Server", "Chat Node", "Sensor", "Bogus"])
    feed(2)
    assert len(s.trail(keys["Chat Node"])["points"]) == 1
    assert len(s.trail(keys["Sensor"])["points"]) == 1
    s.set_trail_types(("Repeater",))
    assert s.trail(keys["Room Server"])["points"] == []  # not kept now
    assert s.trail_pubkeys() == {keys["Repeater"]}


def test_no_position_no_trail(s):
    k = pk("a")
    s.upsert_nodes([adv(k, lat=0, lon=0)], NOW)
    assert count(s, "positions") == 0
    s.upsert_nodes([adv(k, lat=LAT)], NOW)
    s.upsert_nodes([adv(k, lat=0, lon=0)], NOW + 1)  # keeps last known position
    node = s.all_nodes()[0]
    assert node["lat"] == LAT


def test_census_idempotent_and_days(s):
    counts = {"Repeater": 3, "Chat Node": 5, "Room Server": 1, "Sensor": 0}
    assert s.snapshot_census("2026-01-02", counts) is True
    assert s.snapshot_census("2026-01-02", {"Repeater": 99}) is False
    assert count(s, "census") == 4
    assert s.has_census("2026-01-02") and not s.has_census("2026-01-03")
    s.snapshot_census("2026-01-01", {"Repeater": 1})
    s.snapshot_census("2026-01-03", counts)
    days = s.census_days(2)
    assert [d["day"] for d in days] == ["2026-01-02", "2026-01-03"]
    assert days[0] == {"day": "2026-01-02", **counts}
    assert len(s.census_days(90)) == 3
    assert s.census_days(0) == []
    with pytest.raises(ValueError):
        s.snapshot_census("not-a-day", counts)
    with pytest.raises(ValueError):
        s.snapshot_census("2026-01-04", {"Repeater": "x"})


def test_prune_census_400_days(s):
    today = datetime.fromtimestamp(NOW).date()
    def fmt(d):
        return (today - timedelta(days=d)).strftime("%Y-%m-%d")

    for d in (401, 400, 399, 0):
        s.snapshot_census(fmt(d), {"Repeater": 1})
    s.prune(NOW, True)
    assert [x["day"] for x in s.census_days(10)] == [fmt(400), fmt(399), fmt(0)]


def test_prune_position_retention(s):
    s.set_trail_types(["Repeater", "Room Server", "Chat Node", "Sensor"])
    keys = {t: pk(c) for t, c in [("Repeater", "a"), ("Room Server", "b"),
                                  ("Chat Node", "c"), ("Sensor", "d")]}
    for t, k in keys.items():
        s.upsert_nodes([adv(k, type=t, lat=LAT)], NOW - 100 * DAY)   # old
        s.upsert_nodes([adv(k, type=t, lat=LAT + 1)], NOW - 8 * DAY)  # 8 days
        s.upsert_nodes([adv(k, type=t, lat=LAT + 2)], NOW - DAY)     # fresh
    s.prune(NOW, True)
    def n(t):
        return len(s.trail(keys[t])["points"])

    assert n("Repeater") == 2 and n("Room Server") == 2  # 100d dropped, 8d kept
    assert n("Chat Node") == 1 and n("Sensor") == 1       # only the last day


def test_prune_companion_trails_off(s):
    s.set_trail_types(["Repeater", "Room Server", "Chat Node", "Sensor"])
    for t, c in [("Repeater", "a"), ("Chat Node", "c"), ("Sensor", "d")]:
        s.upsert_nodes([adv(pk(c), type=t)], NOW)
    assert count(s, "positions") == 3
    out = s.prune(NOW, False)
    assert out["companion_positions"] == 2
    assert count(s, "positions") == 1
    assert len(s.trail(pk("a"))["points"]) == 1


def test_cap_positions_per_node(s, monkeypatch):
    monkeypatch.setattr(st, "POSITIONS_PER_NODE_MAX", 5)
    k, k2 = pk("a"), pk("b")
    for i in range(12):
        s.upsert_nodes([adv(k, lat=move(LAT, 100 * i)), adv(k2, lat=move(LAT, 100 * i))],
                       NOW + i)
    s.prune(NOW + 20, True)
    pts = s.trail(k)["points"]
    assert len(pts) == 5
    assert [p["ts"] for p in pts] == [NOW + i for i in range(7, 12)]  # newest kept
    assert len(s.trail(k2)["points"]) == 5


def test_cap_nodes_seen_evicts_oldest(s, monkeypatch):
    monkeypatch.setattr(st, "NODES_SEEN_MAX", 5)
    for i in range(8):
        s.upsert_nodes([adv(pk("a", i), last=NOW - 1000 + i, first=NOW - 1000)], NOW)
    out = s.prune(NOW, True)
    assert out["nodes"] == 3
    left = {n["pubkey"] for n in s.all_nodes()}
    assert left == {pk("a", i) for i in range(3, 8)}
    assert count(s, "positions") == 5  # positions of evicted nodes are gone
    assert s.prune(NOW, True)["nodes"] == 0


def test_secure_delete_scrubs(tmp_path):
    p = tmp_path / "x.db"
    s = Store(p)
    s.upsert_nodes([adv(pk("a"), name="SECRETNAME")], NOW)
    s._db.execute("DELETE FROM nodes_seen")
    s._db.commit()
    s._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    s.close()
    assert b"SECRETNAME" not in p.read_bytes()


def test_reopen_persists(tmp_path):
    p = tmp_path / "x.db"
    s = Store(p)
    s.upsert_nodes([adv(pk("a"))], NOW)
    s.close()
    s = Store(p)
    assert len(s.all_nodes()) == 1
    s.close()


def _sort_fixture(s):
    rows = [("a", "bravo", "Repeater", 100, 10, 5), ("b", "Alpha", "Sensor", 300, 30, 1),
            ("c", "", "Chat Node", 200, 20, 9), ("d", None, "Room Server", 400, 40, 7),
            ("e", "charlie", "Repeater", 50, 50, 5)]
    for c, name, typ, first, last, cnt in rows:
        s.upsert_nodes([adv(pk(c), type=typ, name=name, first=NOW - first, last=NOW - last,
                            count=cnt)], NOW)
        s._db.execute("UPDATE nodes_seen SET first_seen_ours = ? WHERE pubkey = ?",
                      (NOW - first, pk(c)))
    s._db.commit()


def _order(s, sort, dir, offset=0, limit=50):
    page = s.nodes_page("all", "all", offset, limit, NOW, sort, dir)
    return [n["pubkey"][0] for n in page["nodes"]]


def test_nodes_page_sort_columns_both_directions(s):
    _sort_fixture(s)
    assert _order(s, "name", "asc") == ["b", "a", "e", "c", "d"]  # empty/missing last
    assert _order(s, "name", "desc") == ["e", "a", "b", "c", "d"]
    assert _order(s, "type", "asc") == ["c", "a", "e", "d", "b"]  # Repeater tie: pubkey
    assert _order(s, "type", "desc") == ["b", "d", "a", "e", "c"]


def test_nodes_page_sort_times_and_adverts(s):
    _sort_fixture(s)
    nodes = s.nodes_page("all", "all", 0, 50, NOW)["nodes"]
    by_first = {n["pubkey"][0]: n["first_seen_ours"] for n in nodes}
    asc = _order(s, "first_heard", "asc")
    assert [by_first[k] for k in asc] == sorted(by_first.values())
    assert _order(s, "first_heard", "desc") == asc[::-1]
    by_last = {n["pubkey"][0]: n["last_seen"] for n in nodes}
    want = sorted(by_last.values())
    assert [by_last[k] for k in _order(s, "last_heard", "desc")] == want[::-1]
    assert [by_last[k] for k in _order(s, "last_heard", "asc")] == want


def test_nodes_page_sort_nulls_last_both_ways(s):
    _sort_fixture(s)
    # only names can be empty (other columns are NOT NULL): "" and a missing name sort last
    assert _order(s, "adverts", "desc") == ["c", "d", "a", "e", "b"]   # 9, 7, then 5/5 by pubkey, 1
    for d in ("asc", "desc"):
        assert _order(s, "name", d)[-2:] == ["c", "d"]


def test_nodes_page_sort_paging_stable(s):
    for i in range(7):  # all share one type and one advert count: only pubkey breaks ties
        s.upsert_nodes([adv(pk("a", i), name="same", count=3)], NOW)
    for sort in ("name", "type", "adverts"):
        for d in ("asc", "desc"):
            whole = _order(s, sort, d)
            paged = _order(s, sort, d, 0, 3) + _order(s, sort, d, 3, 3) + _order(s, sort, d, 6, 3)
            assert paged == whole and len(whole) == 7


def test_nodes_page_sort_rejects_bad_values(s):
    for bad in ("pubkey", "name; DROP TABLE nodes_seen", "", 5, ["name"]):
        with pytest.raises(ValueError):
            s.nodes_page("all", "all", 0, 10, NOW, bad, "asc")
    for bad in ("up", "ASC", "", 1):
        with pytest.raises(ValueError):
            s.nodes_page("all", "all", 0, 10, NOW, "name", bad)


def test_nodes_page_default_order_unchanged(s):
    _sort_fixture(s)
    assert _order(s, None, None) == ["a", "c", "b", "d", "e"]      # all: last_seen DESC
    assert _order(s, "name", None) == _order(s, "name", "asc")
    s2 = [n["pubkey"][0] for n in s.nodes_page("new_week", "all", 0, 50, NOW)["nodes"]]
    assert s2 == ["e", "a", "c", "b", "d"]                         # new_*: first heard DESC
