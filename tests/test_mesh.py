"""Channel discovery and region detection (docs/DESIGN.md Revisions 3-4, L1-L11), end to end
through the service against the fake openHop, with real packets from openhop_core."""

from __future__ import annotations

import json
import logging
import os

import pytest

import mesh_vectors as V
from meshlens import constants as C
from meshlens import mesh as M
from meshlens._vendor.meshkit import channels as mk_channels
from meshlens.mesh import hash_of
from meshlens.store import Store
from test_service import NOW, TOKEN, Clock, connected, run_cmd, runtime, write_config

DAY = 86400.0
PK1, PK2, PK3 = "a1" * 32, "b2" * 32, "c3" * 32


@pytest.fixture(autouse=True)
def no_pauses(monkeypatch):
    """The retest sleeps RETEST_PAUSE_S between pages; record the pauses instead."""
    pauses: list[float] = []
    monkeypatch.setattr(M, "_sleep", pauses.append)
    return pauses


def gt(channel, text, ago, *, sender="alice", **kw):
    """A real group-text row on ``channel``, heard ``ago`` seconds before NOW."""
    payload = V.group_text(channel, sender, text, ts=int(NOW - ago))
    return V.row(V.GRP_TXT, payload, NOW - ago, **kw)


def entry(rt, channel=None, *, h=None):
    h = "%02x" % hash_of(channel) if h is None else h
    return next((e for e in rt["channels"]["list"] if e["hash"] == h), None)


def requests(server, path):
    return [r for r in server.requests if r["path"] == path]


async def poll_at(service, clock, t):
    clock.t = t
    await service.poll()
    return runtime_of(service)


def runtime_of(service):
    return json.loads((service.data_dir / "runtime.json").read_text())


# ---------------------------------------------------------------------- channels

async def test_public_channel_is_named_by_its_fixed_key(openhop, openhop_http):
    assert hash_of("Public") == 0x11 == V.group_text("Public", "a", "b")[0]
    openhop_http.packets = [gt("Public", "one", 600), gt("Public", "two", 500)]
    service = await connected(openhop, openhop_http)
    await service.poll()
    pub = entry(runtime(openhop), h="11")
    assert (pub["name"], pub["state"], pub["source"]) == ("Public", "confirmed", "builtin")
    assert pub["packets_24h"] == 2
    assert await run_cmd(service, "hide", {"name": "Public"}, suffix="a") == {
        "ok": True, "result": {"name": "Public", "hidden": True}}
    assert entry(runtime(openhop), h="11")["hidden"] is True
    assert await run_cmd(service, "reveal", {"name": "Public"}, suffix="b") == {
        "ok": True, "result": {"name": "Public", "revealed": True}}
    assert entry(runtime(openhop), h="11")["name"] == "Public"


async def test_builtin_name_is_confirmed_by_two_packets_and_counted(openhop, openhop_http):
    openhop_http.packets = [gt("#bot", "one", 600), gt("#bot", "two", 500),
                            V.row(5, bytes([0x99]) + os.urandom(40), NOW - 400)]
    service = await connected(openhop, openhop_http)
    await service.poll()
    rt = runtime(openhop)
    assert rt["connection"]["state"] == "connected"
    bot = entry(rt, "#bot")
    assert bot["name"] == "#bot" and bot["state"] == "confirmed" and bot["source"] == "builtin"
    assert (bot["packets_24h"], bot["packets_7d"]) == (2, 2)
    assert (bot["first_heard"], bot["last_heard"]) == (NOW - 600, NOW - 500)
    assert bot["days"] == [{"day": M.day_of(NOW - 500), "packets": 2}]
    assert (bot["masked"], bot["hidden"]) == (False, False)
    private = entry(rt, h="99")
    assert (private["name"], private["state"], private["source"]) == (None, "unnamed", None)


async def test_relay_copies_confirm_once_and_count_once(openhop, openhop_http):
    """L5: two rows with the same packet_hash (a relay copy, a duplicate) are one packet."""
    first = gt("#bot", "only one", 600)
    copy = dict(first, id=first["id"] + 1, timestamp=NOW - 590, is_duplicate=1)
    openhop_http.packets = [first, copy]
    service = await connected(openhop, openhop_http)
    await service.poll()
    bot = entry(runtime(openhop), "#bot")
    assert bot["state"] == "candidate" and bot["packets_7d"] == 1

    # A late duplicate heard after the cursor moved on is still the same packet.
    clock = service._clock
    openhop_http.packets.append(dict(first, id=first["id"] + 2, timestamp=NOW + 200))
    rt = await poll_at(service, clock, NOW + 300)
    assert entry(rt, "#bot")["packets_7d"] == 1
    assert entry(rt, "#bot")["state"] == "candidate"


async def test_counts_survive_a_restart_without_double_counting(openhop, openhop_http):
    openhop_http.packets = [gt("#bot", "a", 600), gt("#bot", "b", 500)]
    service = await connected(openhop, openhop_http)
    await service.poll()
    again = await connected(openhop, openhop_http)  # a restart: same data dir
    await again.poll()
    assert entry(runtime(openhop), "#bot")["packets_7d"] == 2


async def test_too_many_pages_falls_back_to_the_recent_past(openhop, openhop_http,
                                                            monkeypatch, caplog):
    monkeypatch.setattr(C, "POLL_PAGES_MAX", 1)
    monkeypatch.setattr(C, "PACKETS_LIMIT_MAX", 2)
    openhop_http.packets = [gt("#bot", str(i), ago) for i, ago in
                            enumerate((5000, 4000, 3000, 300, 200))]
    service = await connected(openhop, openhop_http)
    await service.poll()
    assert runtime(openhop)["connection"]["state"] == "connected"
    assert entry(runtime(openhop), "#bot")["packets_7d"] == 2  # the last 600 s only
    assert "reading the last 600 s only" in caplog.text

    # Even the last 600 s is too many: the newest page alone, and the poll moves on.
    clock = service._clock
    openhop_http.packets += [gt("#bot", "x%d" % i, -100 - i) for i in range(4)]
    rt = await poll_at(service, clock, NOW + 300)
    assert rt["connection"]["state"] == "connected"
    assert entry(rt, "#bot")["packets_7d"] == 4


# ---------------------------------------------------------------------- L1 canary

async def test_l1_no_plaintext_payload_or_raw_packet_is_ever_kept(openhop, openhop_http,
                                                                  caplog):
    caplog.set_level(logging.DEBUG)
    marker, sender = "CANARY-7f3e9b-text", "canary-sender-q8"
    rows = [gt("#bot", f"{marker} #weather #zzqx9k7m2v", ago, sender=sender,
               region="#tx-dfw") for ago in (900, 800)]
    rows += [gt("#weather", f"{marker} again", 700, sender=sender),
             gt("#weather", f"{marker} more", 650, sender=sender)]
    openhop_http.packets = rows
    openhop_http.scopes = {PK1: {"scopes": "#tx-dfw", "responded_at": NOW - 60,
                                 "status": "ok", "queried_at": NOW - 60}}
    service = await connected(openhop, openhop_http, config={"channel_tags": True})
    await service.poll()
    for n, (action, args) in enumerate([
            ("add_name", {"name": "#ops"}), ("hide", {"name": "#bot"}),
            ("reveal", {"hash": "%02x" % hash_of("#bot")}), ("add_region", {"name": "usa"}),
            ("remove_name", {"name": "#ops"})]):
        assert (await run_cmd(service, action, args, suffix="m%d" % n))["ok"]
    service.write_runtime()
    rt = runtime(openhop)
    assert entry(rt, "#bot")["state"] == "confirmed"
    assert entry(rt, "#weather")["state"] == "confirmed"
    assert rt["regions"]["sampled"]["total_7d"] == 2  # the raw packets were fetched

    secrets = [marker, sender]
    for r in rows:
        secrets += [r["payload"], r["payload"].upper(), r["raw_packet"], r["raw_packet"].upper()]
    for name in os.listdir(openhop.data):  # the db, its WAL and shm, runtime, mailbox
        data = (openhop.data / name).read_bytes()
        for s in secrets:
            assert s.encode() not in data, (name, s[:20])
    blob = json.dumps(service.results) + caplog.text
    for s in secrets:
        assert s not in blob


# ---------------------------------------------------------------------- L2 tags, masks, hide

async def test_l2_tags_are_harvested_only_when_enabled(openhop, openhop_http):
    openhop_http.packets = [gt("#bot", "see #weather and #newchan", 600),
                            gt("#bot", "and #NewChan2", 500)]
    service = await connected(openhop, openhop_http)
    await service.poll()
    assert service.store.get_state("cursor5") is not None
    names = {n["name"] for n in service.store.channel_rows(NOW, 1)["names"]}
    assert "#newchan" not in names and runtime(openhop)["channels"]["tags_enabled"] is False

    service2 = await connected(openhop, openhop_http, config={"channel_tags": True})
    service2.store.set_state("cursor5", None)  # read the same packets again
    service2.store._db.execute("DELETE FROM channel_seen")
    await service2.poll()
    rows = {n["name"]: n for n in service2.store.channel_rows(NOW, 1)["names"]}
    assert rows["#newchan"]["source"] == "tag" and rows["#newchan2"]["source"] == "tag"
    assert rows["#weather"]["source"] == "builtin"  # a known name is not re-added
    rt = runtime(openhop)
    assert rt["channels"]["tags_enabled"] is True
    assert "#newchan" not in json.dumps(rt)  # unconfirmed harvested names are not shown


@pytest.mark.parametrize("tag, masked_as", [
    ("#averyveryverylongname", "#av…"),   # > 16 characters
    ("#zx9q4k7w", "#zx…"),                # random-looking
    ("#ham", None),                            # neither: shown
])
async def test_l2_confirmed_tags_are_masked_until_revealed(openhop, openhop_http, tag,
                                                           masked_as):
    openhop_http.packets = [gt("#bot", f"join {tag}", 900),
                            gt(tag, "hi", 300), gt(tag, "there", 200)]
    service = await connected(openhop, openhop_http, config={"channel_tags": True})
    await service.poll()  # harvests the tag; new traffic on it confirms it
    clock = service._clock
    openhop_http.packets += [gt(tag, "again", -100), gt(tag, "more", -200)]
    rt = await poll_at(service, clock, NOW + 300)
    e = entry(rt, tag)
    assert e["state"] == "confirmed" and e["source"] == "tag"
    if masked_as is None:
        assert (e["name"], e["masked"]) == (tag, False)
        return
    assert (e["name"], e["masked"]) == (masked_as, True)
    assert tag not in json.dumps(rt)

    result = await run_cmd(service, "reveal", {"hash": e["hash"]}, suffix="r")
    assert result == {"ok": True, "result": {"hash": e["hash"], "revealed": True}}
    e = entry(runtime(openhop), tag)
    assert (e["name"], e["masked"], e["hidden"]) == (tag, False, False)


async def test_l2_hide_and_reveal_by_name_and_by_hash(openhop, openhop_http):
    openhop_http.packets = [gt("#bot", "a", 600), gt("#bot", "b", 500),
                            V.row(5, bytes([0x99]) + bytes(40), NOW - 400)]
    service = await connected(openhop, openhop_http)
    await service.poll()
    bot_hash = "%02x" % hash_of("#bot")

    assert await run_cmd(service, "hide", {"name": "#bot"}, suffix="a") == {
        "ok": True, "result": {"name": "#bot", "hidden": True}}
    e = entry(runtime(openhop), "#bot")
    assert (e["name"], e["hidden"], e["masked"]) == (None, True, False)
    assert await run_cmd(service, "reveal", {"name": "#bot"}, suffix="b") == {
        "ok": True, "result": {"name": "#bot", "revealed": True}}
    assert entry(runtime(openhop), "#bot")["name"] == "#bot"

    assert (await run_cmd(service, "hide", {"hash": bot_hash}, suffix="c"))["ok"]
    assert entry(runtime(openhop), "#bot")["hidden"] is True
    assert (await run_cmd(service, "reveal", {"hash": bot_hash}, suffix="d"))["ok"]
    assert entry(runtime(openhop), "#bot")["hidden"] is False

    # An unnamed ?99 row can be hidden (a hash-level flag) and shown again.
    assert await run_cmd(service, "hide", {"hash": "99"}, suffix="e") == {
        "ok": True, "result": {"hash": "99", "hidden": True}}
    assert entry(runtime(openhop), h="99")["hidden"] is True
    assert (await run_cmd(service, "reveal", {"hash": "99"}, suffix="f"))["ok"]
    assert entry(runtime(openhop), h="99")["hidden"] is False

    assert await run_cmd(service, "hide", {"name": "#nosuch"}, suffix="g") == {
        "ok": False, "error": "unknown channel name"}


@pytest.mark.parametrize("args, error", [
    ({"hash": "g1"}, "hash must be 2 lowercase hex characters"),
    ({"hash": "a"}, "hash must be 2 lowercase hex characters"),
    ({"hash": "abc"}, "hash must be 2 lowercase hex characters"),
    ({"hash": "A1"}, "hash must be 2 lowercase hex characters"),
    ({"hash": 161}, "hash must be 2 lowercase hex characters"),
    ({"hash": "a1", "name": "#bot"}, "give exactly one of name or hash"),
    ({}, "give exactly one of name or hash"),
    ({"name": "#Bot"}, "unknown channel name"),  # N1: valid, just not known
    ({"name": "bot"}, "name must be # and 1-31 of A-Z, a-z, 0-9, _ or -"),
    ({"name": "#böt"}, "name must be # and 1-31 of A-Z, a-z, 0-9, _ or -"),
    ({"name": []}, "name must be # and 1-31 of A-Z, a-z, 0-9, _ or -"),
    ({"name": {}}, "name must be # and 1-31 of A-Z, a-z, 0-9, _ or -"),
    ({"name": 11}, "name must be # and 1-31 of A-Z, a-z, 0-9, _ or -"),
    ({"other": 1}, "unknown args: other"),
])
@pytest.mark.parametrize("action", ["hide", "reveal"])
async def test_hide_reveal_args_are_strict(openhop, openhop_http, action, args, error):
    service = await connected(openhop, openhop_http)
    assert await run_cmd(service, action, args) == {"ok": False, "error": error}


# ---------------------------------------------------------------------- L3 caps

async def test_l3_at_most_50_new_tags_per_poll(openhop, openhop_http):
    rows = []
    for m in range(4):  # meshkit returns at most 16 tags per message
        tags = " ".join("#t%d-%d" % (m, i) for i in range(16))
        rows.append(gt("#bot", tags, 900 - m))
    openhop_http.packets = rows
    service = await connected(openhop, openhop_http, config={"channel_tags": True})
    await service.poll()
    tags = [n for n in service.store.channel_rows(NOW, 1)["names"] if n["source"] == "tag"]
    assert len(tags) == C.CANDIDATES_NEW_PER_POLL


def test_l3_candidate_cap_evicts_harvested_oldest_first(tmp_path, monkeypatch):
    import meshlens.store as S
    monkeypatch.setattr(S, "CANDIDATES_MAX", 12)
    store = Store(tmp_path / "s.db")
    store.set_channel_hasher(hash_of)
    store.ensure_builtin_names(NOW)  # the builtins
    store.add_operator_name("#mine", NOW)
    store.record_packets([], [], [], ["#old1", "#old2"], {}, NOW)
    # #old1 gets confirmed: confirmed harvested names go after candidates.
    store.confirm([("#old1", "%016x" % 1, NOW), ("#old1", "%016x" % 2, NOW)], NOW)
    store.record_packets([], [], [], ["#new1", "#new2", "#new3", "#new4"], {}, NOW + 10)
    names = {n["name"] for n in store.channel_rows(NOW, 1)["names"]}
    assert len(names) == 12
    assert "#old2" not in names and {"#old1", "#mine", *C.BUILTIN_CHANNELS} <= names
    store.record_packets([], [], [], ["#new5"], {}, NOW + 20)
    names = {n["name"] for n in store.channel_rows(NOW, 1)["names"]}
    assert "#new1" not in names and "#old1" in names  # candidates first, oldest first


async def test_l3_operator_names_are_capped(openhop, openhop_http, monkeypatch):
    import meshlens.store as S
    monkeypatch.setattr(S, "OPERATOR_NAMES_MAX", 2)
    service = await connected(openhop, openhop_http)
    assert await run_cmd(service, "add_name", {"name": "#a"}, suffix="a") == {
        "ok": True, "result": {"name": "#a", "state": "candidate"}}
    assert (await run_cmd(service, "add_name", {"name": "#b"}, suffix="b"))["ok"]
    assert await run_cmd(service, "add_name", {"name": "#c"}, suffix="c") == {
        "ok": False, "error": "at most 2 channel names can be added"}
    rt = runtime(openhop)
    assert rt["channels"]["candidates"]["operator"] == ["#a", "#b"]
    assert await run_cmd(service, "remove_name", {"name": "#a"}, suffix="d") == {
        "ok": True, "result": {"removed": True}}
    assert await run_cmd(service, "remove_name", {"name": "#bot"}, suffix="e") == {
        "ok": True, "result": {"removed": False}}  # built-in: hide it instead
    assert await run_cmd(service, "remove_name", {"name": "#a"}, suffix="f") == {
        "ok": True, "result": {"removed": False}}


# ---------------------------------------------------------------------- L4 retest

async def test_l4_retest_is_hourly_batched_and_bounded(openhop, openhop_http, monkeypatch,
                                                       no_pauses):
    # A name on no list: the 7-day samples (N7) would name a listed one before the retest.
    old = [gt("#zq-ops", "old %d" % i, 3 * DAY + i) for i in range(2)]
    openhop_http.packets = old + [gt("#bot", "noise %d" % i, 5 * DAY + i) for i in range(5)]
    clock = Clock(NOW)
    service = await connected(openhop, openhop_http, clock=clock)
    await service.poll()  # the built-in names are pending: the first retest runs now
    retests = [r for r in requests(openhop_http, "/api/filtered_packets")
               if float(r["query"]["start_timestamp"][0]) == NOW - 31 * DAY]
    assert len(retests) == 1 and retests[0]["query"]["type"] == ["5"]
    assert retests[0]["query"]["limit"] == ["1000"]
    assert runtime(openhop)["channels"]["retest"]["state"] == "idle"
    assert entry(runtime(openhop), "#zq-ops") is None

    clock.t = NOW + 60
    assert (await run_cmd(service, "add_name", {"name": "#zq-ops"}, suffix="ops"))["ok"]
    rt = runtime(openhop)
    assert rt["channels"]["candidates"]["pending"] == 1
    assert rt["channels"]["retest"] == {"state": "pending", "next_at": NOW + 3600}

    openhop_http.requests.clear()
    await poll_at(service, clock, NOW + 1800)  # within the hour: no scan
    assert all(float(r["query"]["start_timestamp"][0]) != NOW + 1800 - 31 * DAY
               for r in requests(openhop_http, "/api/filtered_packets"))
    assert entry(runtime(openhop), "#zq-ops") is None

    # Probe only pending names, only on rows with their hash byte (L4).
    probed = []
    real = mk_channels.probe_group_text

    def spy(secret, payload, *, harvest_tags=False):
        probed.append((secret, payload[0]))
        return real(secret, payload, harvest_tags=harvest_tags)
    monkeypatch.setattr(mk_channels, "probe_group_text", spy)
    monkeypatch.setattr(C, "RETEST_PAGE", 2)  # 7 old rows: several pages
    openhop_http.requests.clear()
    rt = await poll_at(service, clock, NOW + 3600)
    assert entry(rt, "#zq-ops")["state"] == "confirmed"
    assert {s for s, _ in probed} == {V.hashtag("#zq-ops")}
    assert {b for _, b in probed} == {hash_of("#zq-ops")}
    scans = [r for r in requests(openhop_http, "/api/filtered_packets")
             if float(r["query"]["start_timestamp"][0]) == NOW + 3600 - 31 * DAY]
    # The end bound is inclusive (as openHop's <=): each page re-reads its boundary row.
    assert 4 <= len(scans) <= C.RETEST_PAGES_MAX
    assert no_pauses == [C.RETEST_PAUSE_S] * (len(scans) - 1)
    ends = [float(r["query"]["end_timestamp"][0]) for r in scans[1:]]
    assert ends == sorted(ends, reverse=True)  # backwards
    assert rt["channels"]["retest"]["state"] == "idle"


async def test_l4_retest_stops_at_20_pages(openhop, openhop_http, monkeypatch, no_pauses):
    monkeypatch.setattr(C, "RETEST_PAGE", 1)
    openhop_http.packets = [gt("#bot", "n%d" % i, 2 * DAY + 60 * i) for i in range(30)]
    service = await connected(openhop, openhop_http)
    await service.poll()
    scans = [r for r in requests(openhop_http, "/api/filtered_packets")
             if float(r["query"]["start_timestamp"][0]) == NOW - 31 * DAY]
    assert len(scans) == C.RETEST_PAGES_MAX and len(no_pauses) == C.RETEST_PAGES_MAX - 1


# ---------------------------------------------------------------------- L6 regions

async def test_l6_hostile_scopes_never_break_the_pass(openhop, openhop_http):
    openhop_http.scopes = {
        PK1: {"scopes": "#tx-dfw,#tëst,$x,*,,TX-Plano, #ok ,#" + "a" * 31 + ",#Key",
              "responded_at": NOW - 60, "status": "ok", "queried_at": NOW - 60},
        PK2.upper(): {"scopes": ",".join("#r%d" % i for i in range(20)), "responded_at": None,
                      "status": "ok", "queried_at": NOW},
        "not-a-key": {"scopes": "#evil", "responded_at": 1, "status": "ok"},
        PK3: "not a dict",
        "c4" * 32: {"scopes": 5},
        "d5" * 32: {"scopes": "#tx-dfw", "responded_at": float("inf")},
    }
    openhop_http.served = "*,#tx-dfw,$private,#home"
    service = await connected(openhop, openhop_http)
    await service.poll()
    rt = runtime(openhop)
    assert rt["connection"]["state"] == "connected"
    reg = rt["regions"]
    assert reg["served"] == ["#tx-dfw", "#home"]
    declared = {d["name"]: d for d in reg["declared"]}
    assert {"#tx-dfw", "#tx-plano", "#ok"} <= set(declared)
    assert not {"#tëst", "$x", "*", "#evil", "#key", "#" + "a" * 31} & set(declared)
    assert sum(1 for n in declared if n.startswith("#r")) == C.SCOPES_PER_NEIGHBOUR_MAX
    dfw = declared["#tx-dfw"]
    assert dfw["served_here"] is True
    assert [(n["pubkey"], n["responded_at"]) for n in dfw["neighbours"]] == [
        (PK1, NOW - 60), ("d5" * 32, None)]
    assert declared["#r0"]["neighbours"][0]["pubkey"] == PK2  # lowercased


async def test_l6_at_most_64_region_candidates(openhop, openhop_http):
    openhop_http.scopes = {("%02x" % i) * 32: {"scopes": ",".join(
        "#n%d-%d" % (i, j) for j in range(16)), "responded_at": NOW} for i in range(10)}
    service = await connected(openhop, openhop_http)
    assert (await run_cmd(service, "add_region", {"name": "mine"}))["ok"]
    await service.poll()
    names = service.store.region_names()
    assert len(names) == C.REGION_CANDIDATES_MAX and "#mine" in names
    assert len(runtime(openhop)["regions"]["declared"]) == C.REGION_CANDIDATES_MAX - 1


def _colliding_regions(ptype, payload):
    seen = {}
    for i in range(200000):
        name = "#c%d" % i
        c = V.code(name, ptype, payload)
        if c in seen:
            return seen[c], name
        seen[c] = name
    raise AssertionError("no collision")


async def test_l6_a_packet_matching_two_regions_counts_for_neither(openhop, openhop_http):
    payload = V.group_text("#bot", "alice", "x")
    a, b = _colliding_regions(V.GRP_TXT, payload)
    openhop_http.packets = [V.row(5, payload, NOW - 100, region=a)]
    service = await connected(openhop, openhop_http)
    for n, name in enumerate((a, b)):
        assert (await run_cmd(service, "add_region", {"name": name}, suffix="r%d" % n))["ok"]
    await service.poll()
    reg = runtime(openhop)["regions"]
    assert reg["sampled"] == {"last_poll": 1, "total_7d": 1, "unmatched_7d": 1}
    assert reg["traffic"] == []


# ---------------------------------------------------------------------- L7 / L8 / L10

async def test_l7_l8_l10_sampling_share_and_own_packets(openhop, openhop_http):
    advert = V.advert_payload()
    scoped = [gt("#bot", "s%d" % i, 1000 - i, region="#tx-dfw") for i in range(24)]
    scoped.append(V.row(4, advert, NOW - 500, region="#tx-dfw"))
    flood = [gt("#bot", "f%d" % i, 900 - i) for i in range(2)]
    own = gt("#bot", "mine", 800, region="#tx-dfw", transmitted=True, rssi=None)
    relayed = gt("#bot", "relayed", 790, route=1, transmitted=True, rssi=-80)
    openhop_http.packets = scoped + flood + [own, relayed]
    openhop_http.scopes = {PK1: {"scopes": "tx-dfw", "responded_at": NOW}}
    service = await connected(openhop, openhop_http)
    await service.poll()

    lookups = requests(openhop_http, "/api/packet_by_hash")
    assert len(lookups) == C.SAMPLES_PER_POLL
    listed = {r["packet_hash"] for r in scoped}
    for r in lookups:
        assert set(r["query"]) == {"packet_hash"}
        (h,) = r["query"]["packet_hash"]
        assert h in listed  # as listed (UPPERCASE), never a flood or own packet
    assert own["packet_hash"] not in {r["query"]["packet_hash"][0] for r in lookups}

    reg = runtime(openhop)["regions"]
    assert reg["sampled"] == {"last_poll": 20, "total_7d": 20, "unmatched_7d": 0}
    (dfw,) = reg["traffic"]
    assert dfw["name"] == "#tx-dfw" and dfw["packets_7d"] == 20
    # L8: the share counts every listed row by route, sampled or not; own excluded (L10).
    assert reg["scope_share"] == {"scoped_7d": 25, "unscoped_7d": 3}

    # Only this poll's own list is sampled: the 5 left over are not fetched later.
    openhop_http.requests.clear()
    await poll_at(service, service._clock, NOW + 300)
    assert requests(openhop_http, "/api/packet_by_hash") == []


async def test_l7_a_mismatching_response_is_discarded(openhop, openhop_http):
    payload = V.group_text("#bot", "alice", "x")
    good = V.row(5, payload, NOW - 100, region="#tx-dfw")
    lying = dict(good, raw_packet=V.frame(0, 4, payload, codes=(1, 0)).hex())  # type 4 header
    openhop_http.packets = [lying]
    openhop_http.scopes = {PK1: {"scopes": "#tx-dfw", "responded_at": NOW}}
    service = await connected(openhop, openhop_http)
    await service.poll()
    assert len(requests(openhop_http, "/api/packet_by_hash")) == 1
    assert runtime(openhop)["regions"]["sampled"]["total_7d"] == 0

    # Not found in openHop (pruned between the list and the lookup): skipped, and the
    # poll still succeeds.
    gone = V.row(5, V.group_text("#bot", "b", "y"), NOW + 100, region="#tx-dfw")
    listed = openhop_http.packet_rows
    openhop_http.packet_rows = lambda q: [r for r in [dict(gone)] if q["type"] == ["5"]] \
        if "end_timestamp" not in q else listed(q)
    openhop_http.packets = []
    rt = await poll_at(service, service._clock, NOW + 300)
    assert len(requests(openhop_http, "/api/packet_by_hash")) == 2
    assert rt["connection"]["state"] == "connected"
    assert rt["regions"]["sampled"]["total_7d"] == 0


# ---------------------------------------------------------------------- L9 on the wire

async def test_l9_every_request_of_a_full_poll_has_an_allowed_shape(openhop, openhop_http,
                                                                    monkeypatch):
    monkeypatch.setattr(C, "RETEST_PAGE", 1)
    openhop_http.packets = [gt("#bot", "a", 100, region="#x"), gt("#bot", "b", 2 * DAY)]
    openhop_http.scopes = {PK1: {"scopes": "#x", "responded_at": NOW}}
    service = await connected(openhop, openhop_http)
    await service.poll()
    seen = set()
    for r in openhop_http.requests:
        q = {k: v[0] for k, v in r["query"].items()}
        assert all(len(v) == 1 for v in r["query"].values())
        assert r["headers"]["x-api-key"] == TOKEN
        seen.add(r["path"])
        if r["path"] == "/api/filtered_packets":
            assert set(q) <= {"type", "limit", "start_timestamp", "end_timestamp", "route"}
            assert q["type"] in ("4", "5") and 1 <= int(q["limit"]) <= 1000
            for k in ("start_timestamp", "end_timestamp"):
                if k in q:
                    float(q[k])
        elif r["path"] == "/api/packet_by_hash":
            assert set(q) == {"packet_hash"} and len(q["packet_hash"]) == 16
            int(q["packet_hash"], 16)
        elif r["path"] == "/api/neighbor_scopes":
            assert q == {}
        else:
            assert r["path"] == "/api/adverts_by_contact_type"
            assert set(q) == {"contact_type", "hours"}
    assert seen == {"/api/adverts_by_contact_type", "/api/filtered_packets",
                    "/api/packet_by_hash", "/api/neighbor_scopes"}


# ---------------------------------------------------------------------- L11 regions cmds

async def test_region_commands(openhop, openhop_http):
    service = await connected(openhop, openhop_http)
    for n, (name, want) in enumerate([("TX-DFW", "#tx-dfw"), ("tx-dfw", "#tx-dfw"),
                                      ("#usa", "#usa")]):
        assert await run_cmd(service, "add_region", {"name": name}, suffix="a%d" % n) == {
            "ok": True, "result": {"name": want}}
    for n, bad in enumerate(["$x", "#tëst", "*", "", "#", "a" * 31, 5, None, "#a b"]):
        assert await run_cmd(service, "add_region", {"name": bad}, suffix="b%d" % n) == {
            "ok": False,
            "error": "name must be 1-30 of a-z, 0-9, _ or -, with an optional leading #"}
    assert runtime(openhop)["regions"]["operator"] == ["#tx-dfw", "#usa"]
    assert await run_cmd(service, "remove_region", {"name": "TX-DFW"}, suffix="c") == {
        "ok": True, "result": {"removed": True}}
    assert await run_cmd(service, "remove_region", {"name": "#nope"}, suffix="d") == {
        "ok": True, "result": {"removed": False}}
    assert await run_cmd(service, "add_region", {"name": "#x", "extra": 1}, suffix="e") == {
        "ok": False, "error": "unknown args: extra"}
    assert runtime(openhop)["regions"]["operator"] == ["#usa"]


async def test_add_name_validation_and_state(openhop, openhop_http):
    service = await connected(openhop, openhop_http)
    assert await run_cmd(service, "add_name", {"name": "#bot"}, suffix="a") == {
        "ok": True, "result": {"name": "#bot", "state": "candidate"}}
    for n, bad in enumerate(["bot", "#", "#" + "a" * 32, "#a b", "#bö", 1, None]):
        assert (await run_cmd(service, "add_name", {"name": bad}, suffix="b%d" % n))[
            "error"] == "name must be # and 1-31 of A-Z, a-z, 0-9, _ or -"
    assert runtime(openhop)["channels"]["candidates"]["operator"] == []  # #bot is built-in


# ---------------------------------------------------------------------- config and shape

async def test_channel_tags_config(openhop, openhop_http):
    service = await connected(openhop, openhop_http, config={"channel_tags": "yes"})
    assert service.channel_tags is False
    assert "channel_tags must be true or false" in service.problems
    write_config(openhop, openhop_url=openhop_http.url, channel_tags=True)
    await service.reload_config()
    assert service.channel_tags is True and runtime(openhop)["channels"]["tags_enabled"]


async def test_runtime_blocks_have_the_contract_shape(openhop, openhop_http):
    openhop_http.packets = [gt("#bot", "a", 600, region="#tx-dfw"), gt("#bot", "b", 500)]
    openhop_http.scopes = {PK1: {"scopes": "#tx-dfw", "responded_at": NOW}}
    service = await connected(openhop, openhop_http)
    await service.poll()
    rt = runtime(openhop)
    ch = rt["channels"]
    assert set(ch) == {"tags_enabled", "retest", "list", "candidates", "search", "table"}
    assert set(ch["search"]) == {"state", "done", "total", "length", "found"}
    assert ch["search"]["state"] in ("idle", "running", "done")
    assert ch["search"]["length"] in (4, 5)
    assert set(ch["table"]) == {"names"} and type(ch["table"]["names"]) is int
    assert set(ch["retest"]) == {"state", "next_at"}
    assert set(ch["candidates"]) == {"operator", "pending", "total"}
    assert set(ch["list"][0]) == {"hash", "name", "masked", "hidden", "source", "state",
                                  "packets_24h", "packets_7d", "first_heard", "last_heard",
                                  "days"}
    reg = rt["regions"]
    assert set(reg) == {"served", "declared", "traffic", "scope_share", "sampled", "operator"}
    assert set(reg["declared"][0]) == {"name", "neighbours", "served_here"}
    assert set(reg["declared"][0]["neighbours"][0]) == {"pubkey", "name", "responded_at"}
    assert set(reg["traffic"][0]) == {"name", "packets_24h", "packets_7d", "last_seen", "days"}
    assert set(reg["scope_share"]) == {"scoped_7d", "unscoped_7d"}
    assert set(reg["sampled"]) == {"last_poll", "total_7d", "unmatched_7d"}


async def test_runtime_blocks_exist_before_any_poll(openhop):
    from test_service import make
    service = make(openhop)
    await service.reload_config()
    rt = runtime(openhop)
    assert rt["channels"]["list"] == [] and rt["channels"]["retest"]["state"] in (
        "idle", "pending")
    assert rt["regions"]["declared"] == [] and rt["regions"]["sampled"]["last_poll"] == 0


async def test_heartbeat_continues_while_a_sample_lookup_hangs(openhop, openhop_http,
                                                               monkeypatch):
    import asyncio
    import time

    from meshlens.manager import PluginManager
    from meshlens.service import Service
    from meshlens.token import TokenStore
    monkeypatch.setattr(C, "RUNTIME_HEARTBEAT_S", 0.05)
    openhop_http.packets = [V.row(5, V.group_text("#bot", "a", "b"), time.time() - 10,
                                  region="#x")]
    openhop_http.hang["/api/packet_by_hash"] = 30
    write_config(openhop, openhop_url=openhop_http.url)
    TokenStore(openhop.data).save(TOKEN, 7)
    service = Service(openhop.data, manager=PluginManager(openhop.socket_path))
    task = asyncio.create_task(service.run())
    rt_path, seen = openhop.data / "runtime.json", set()
    deadline = time.monotonic() + 3
    while len(seen) < 4 and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        if rt_path.exists():
            seen.add(json.loads(rt_path.read_text())["updated_at"])
    assert len(seen) >= 4 and "/api/packet_by_hash" in openhop_http.paths()
    service.stop()
    await asyncio.wait_for(task, 2)
    openhop_http.release.set()
