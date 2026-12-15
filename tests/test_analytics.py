import math

from meshlens import analytics as an
from meshlens.constants import COLLISION_GROUPS_MAX, MAP_NODES_MAX, NAME_MAX

NOW = 1_800_000_000.0
DAY = 86400.0


def pk(prefix, i=0):
    return (prefix + f"{i:02x}" + "0" * 64)[:64]


def row(**kw):
    base = {"pubkey": pk("ab"), "node_name": "n", "contact_type": "Repeater",
            "latitude": 40.0, "longitude": -75.0, "first_seen": 1.0, "last_seen": 2.0,
            "advert_count": 3}
    base.update(kw)
    return base


def node(prefix, i=0, ago=0.0, type="Repeater", name="x", lat=None, lon=None):
    return {"pubkey": pk(prefix, i), "name": name, "type": type, "lat": lat, "lon": lon,
            "last_seen": NOW - ago, "first_seen": NOW - ago, "advert_count": 1}


def test_pubkey_rules():
    up = an.sanitize_advert(row(pubkey=pk("AB").upper()))
    assert up["pubkey"] == pk("ab")
    for bad in ("zz" * 32, "ab" * 31, "ab" * 33, "", None, 5, "ab" * 31 + "a\n"):
        assert an.sanitize_advert(row(pubkey=bad)) is None
    assert an.sanitize_advert("nope") is None
    assert an.sanitize_advert({}) is None


def test_hostile_name():
    n = an.sanitize_advert(row(node_name="  <script>alert(1)</script>\n‮evil⁦x⁩\x00\x1b\x85\x9f "))
    assert n["name"] == "<script>alert(1)</script>evilx"[:NAME_MAX]
    assert "\n" not in n["name"] and "‮" not in n["name"]
    n = an.sanitize_advert(row(node_name="a‪‫‬‭‮⁦⁧⁨⁩b"))
    assert n["name"] == "ab"
    assert an.sanitize_advert(row(node_name="x" * 100))["name"] == "x" * NAME_MAX
    assert an.sanitize_advert(row(node_name="\ud800ok"))["name"] == "ok"
    assert an.sanitize_advert(row(node_name=None))["name"] == ""
    assert an.sanitize_advert(row(node_name=123))["name"] == ""
    assert an.sanitize_advert(row(node_name="  \n "))["name"] == ""


def test_position_rules():
    n = an.sanitize_advert(row(latitude=45.5, longitude=-120.25))
    assert (n["lat"], n["lon"]) == (45.5, -120.25)
    for lat, lon in [(0, 0), (0.0, 0.0), (91, 0), (-91, 5), (5, 181), (5, -181),
                     (math.nan, 5), (5, math.inf), (None, 5), ("4", "5"), (True, 5)]:
        n = an.sanitize_advert(row(latitude=lat, longitude=lon))
        assert (n["lat"], n["lon"]) == (None, None), (lat, lon)
    assert an.sanitize_advert(row(latitude=0, longitude=5))["lat"] == 0.0
    assert an.sanitize_advert(row(latitude=90, longitude=180))["lon"] == 180.0


def test_type_rules():
    for t in ("Repeater", "Chat Node", "Room Server", "Sensor"):
        assert an.sanitize_advert(row(contact_type=t))["type"] == t
    for t in ("repeater", "Bogus", None, 3, "<b>"):
        assert an.sanitize_advert(row(contact_type=t))["type"] == "Other"


def test_times_and_count():
    n = an.sanitize_advert(row(first_seen=10.5, last_seen=20))
    assert (n["first_seen"], n["last_seen"]) == (10.5, 20.0)
    n = an.sanitize_advert(row(first_seen=math.nan, last_seen=7.0))
    assert (n["first_seen"], n["last_seen"]) == (7.0, 7.0)
    n = an.sanitize_advert(row(first_seen="x", last_seen=math.inf))
    assert (n["first_seen"], n["last_seen"]) == (0.0, 0.0)
    assert all(math.isfinite(v) for v in (n["first_seen"], n["last_seen"]))
    assert an.sanitize_advert(row(advert_count=7))["advert_count"] == 7
    for bad in (-1, math.nan, "5", None, 2.5, True, math.inf):
        assert an.sanitize_advert(row(advert_count=bad))["advert_count"] == 0


def test_collisions_all_sizes_and_active():
    nodes = [
        node("a3", 1, ago=1 * DAY), node("a3", 2, ago=10 * DAY),       # share 1 byte
        node("a3c4", 3, ago=2 * DAY), node("a3c4", 4, ago=3 * DAY),    # share 2 bytes
        node("b1c2d3", 5, ago=1 * DAY), node("b1c2d3", 6, ago=1 * DAY),  # 3 bytes
        node("ff", 7),                                                # alone
    ]
    out = an.collisions(nodes, NOW)
    assert set(out) == {"1", "2", "3"}
    g1 = {g["prefix"]: g for g in out["1"]}
    assert set(g1) == {"a3", "b1"}
    assert len(g1["a3"]["nodes"]) == 4
    assert [g["prefix"] for g in out["1"]] == ["a3", "b1"]  # size desc
    assert {g["prefix"] for g in out["2"]} == {"a3c4", "b1c2"}
    assert [g["prefix"] for g in out["3"]] == ["b1c2d3"]
    # a3c4 group: 2 members; a3/b1 ordering stable
    act = {m["pubkey"]: m["active"] for m in g1["a3"]["nodes"]}
    assert act[pk("a3", 1)] is True and act[pk("a3", 2)] is False
    assert set(g1["a3"]["nodes"][0]) == {"pubkey", "name", "last_seen", "active"}


def test_collisions_filters():
    nodes = [node("a3", 1, ago=1 * DAY), node("a3", 2, ago=31 * DAY),
             node("c4", 3, type="Chat Node"), node("c4", 4, type="Chat Node")]
    out = an.collisions(nodes, NOW)
    assert out == {"1": [], "2": [], "3": []}


def test_collisions_cap_and_sort():
    nodes = []
    for i in range(COLLISION_GROUPS_MAX + 20):
        p = f"{i:04x}"
        nodes += [node(p, 1), node(p, 2)]
    nodes += [node("ffff", 8), node("ffff", 9), node("ffff", 10)]
    out = an.collisions(nodes, NOW)
    assert len(out["2"]) == COLLISION_GROUPS_MAX
    assert out["2"][0]["prefix"] == "ffff"  # biggest group first
    prefixes = [g["prefix"] for g in out["2"][1:]]
    assert prefixes == sorted(prefixes)


def test_map_nodes():
    nodes = [node("aa", 1, lat=1.0, lon=2.0), node("aa", 2),  # no position
             node("aa", 3, ago=40 * DAY, lat=1.0, lon=2.0),    # too old
             node("aa", 4, ago=DAY, lat=3.0, lon=4.0, type="Sensor")]
    out = an.map_nodes(nodes, NOW, {pk("aa", 4)})
    assert [m["pubkey"] for m in out] == [pk("aa", 1), pk("aa", 4)]
    assert [m["has_trail"] for m in out] == [False, True]
    assert set(out[0]) == {"pubkey", "name", "type", "lat", "lon", "last_seen", "first_seen",
                           "advert_count", "has_trail"}


def test_map_cap_keeps_newest():
    nodes = [node("aa", i, ago=i, lat=1.0, lon=2.0) for i in range(MAP_NODES_MAX + 5)]
    out = an.map_nodes(nodes, NOW, set())
    assert len(out) == MAP_NODES_MAX
    assert out[0]["pubkey"] == pk("aa", 0)


def seen(n, ours, theirs):
    return {**n, "first_seen_ours": ours, "first_seen": theirs}


def test_summary():
    today = an.day_start(NOW)
    nodes = [
        seen(node("aa", 1, lat=1.0, lon=2.0), today + 10, today + 10),
        seen(node("aa", 2, type="Chat Node"), NOW - 3 * DAY, NOW - 3 * DAY),
        # openHop reset its first_seen, ours is old: not new
        seen(node("aa", 3, type="Sensor"), NOW - 100 * DAY, NOW - 1),
        seen(node("aa", 4, type="Other"), NOW - 100 * DAY, NOW - 100 * DAY),
    ]
    s = an.summary(nodes, NOW)
    assert s["nodes_total"] == 4 and s["with_position"] == 1
    assert s["by_type"] == {"Repeater": 1, "Chat Node": 1, "Room Server": 0, "Sensor": 1}
    assert s["new_today"] == 1 and s["new_week"] == 2
    assert an.summary([], NOW)["nodes_total"] == 0


def test_haversine():
    assert an.haversine_m(10, 10, 10, 10) == 0
    d = an.haversine_m(0, 0, 0, 1)
    assert 111_000 < d < 111_400
