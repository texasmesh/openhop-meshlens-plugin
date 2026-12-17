"""More channel names (docs/DESIGN.md Revision 5, N1-N6): mixed-case names, the bundled
name table, region-derived names, the short-name search and the in-memory samples."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import mesh_vectors as V
from meshlens import analytics
from meshlens import constants as C
from meshlens import names as N
from meshlens._vendor.meshkit import channels as mk_channels
from meshlens.mesh import MeshPoller, hash_of
from meshlens.store import Store
from test_mesh import PK1, entry, gt, poll_at, requests, runtime_of
from test_service import NOW, TOKEN, connected, run_cmd, runtime, write_config

ROOT = Path(__file__).resolve().parents[1]
DAY = 86400.0
TABLE = N.NameTable.load()


@pytest.fixture(autouse=True)
def no_pauses(monkeypatch):
    import meshlens.mesh as M
    monkeypatch.setattr(M, "_sleep", lambda s: None)


def stored(service) -> dict:
    return {n["name"]: n for n in service.store.channel_rows(NOW, 1)["names"]}


def finish_search_to(service, name: str, *, max_slices: int = 200) -> None:
    """Run search slices until the cursor has passed ``name`` (phase 4 only)."""
    target = _index_of(name)
    for _ in range(max_slices):
        if service.search.status()["done"] > target:
            return
        assert service.search.run_slice()
    raise AssertionError("the search did not reach %s" % name)


def _index_of(name: str) -> int:
    body, alpha = name[1:], C.SEARCH_ALPHABET_4
    index = sum(len(alpha) ** n for n in range(1, len(body)))  # the shorter names first
    num = 0
    for c in body:
        num = num * len(alpha) + alpha.index(c)
    return index + num


def random_payload(h: int) -> bytes:
    return bytes([h]) + os.urandom(2 + 32)


# ---------------------------------------------------------------------- N2 the table

def test_table_hashes_match_meshkit_and_the_names_file():
    raw = json.loads((N.DATA_DIR / C.CHANNEL_TABLE_FILE).read_text())
    assert raw["version"] == 1 and raw["count"] == TABLE.count
    assert 3000 <= TABLE.count <= 10000
    for key, names in raw["by_hash"].items():
        for name in names:
            assert C.CHANNEL_NAME_RE.fullmatch(name)
            secret = mk_channels.hashtag_secret(name)
            assert N.secret_of(name) == secret
            assert "%02x" % mk_channels.channel_hash_byte(secret) == key
            assert N.hash_byte(secret) == int(key, 16)


def test_table_lookup_by_hash_byte_and_casings():
    for name in ("#LongFast", "#longfast", "#Public", "#public", "#TX", "#tx", "#texas",
                 "#SanAntonio", "#san-antonio", "#ARES", "#skywarn", "#emergency"):
        assert name in TABLE.names_for(hash_of(name)), name
    assert all(hash_of(n) == 0x42 for n in TABLE.names_for(0x42))
    assert TABLE.names_for(0x42) and TABLE.names_for(999) == ()


@pytest.mark.parametrize("content", ["", "{", '{"version": 2, "by_hash": {}}',
                                     '{"version": 1, "by_hash": {"zz": ["#a"]}}',
                                     '{"version": 1, "by_hash": []}'])
def test_a_bad_table_is_an_empty_one(tmp_path, caplog, content):
    path = tmp_path / "t.json"
    path.write_text(content)
    table = N.NameTable.load(path)
    assert table.count == 0 and table.names_for(1) == ()
    assert "channel name table is missing or unreadable" in caplog.text
    assert N.NameTable.load(tmp_path / "missing.json").count == 0


def test_make_channel_table_check(tmp_path):
    script = ROOT / "scripts" / "make_channel_table.py"
    ok = subprocess.run([sys.executable, str(script), "--check"], capture_output=True,
                        text=True)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "up to date" in ok.stdout

    names, table = tmp_path / "names.txt", tmp_path / "table.json"
    names.write_text("#! a comment\n#Bot\n\n#bot\n")
    args = [sys.executable, str(script), "--names", str(names), "--table", str(table)]
    assert subprocess.run(args + ["--check"], capture_output=True).returncode == 1  # missing
    assert subprocess.run(args, capture_output=True).returncode == 0
    data = json.loads(table.read_text())
    assert data["count"] == 2 and data["version"] == 1
    assert data["by_hash"]["%02x" % hash_of("#Bot")] == ["#Bot"] or \
        "#Bot" in data["by_hash"]["%02x" % hash_of("#Bot")]
    assert subprocess.run(args + ["--check"], capture_output=True).returncode == 0
    names.write_text("#Bot\n#bot\n#new\n")  # stale table
    stale = subprocess.run(args + ["--check"], capture_output=True, text=True)
    assert stale.returncode == 1 and "out of date" in stale.stdout
    for bad in ("#bot\n#bot\n", "#bo t\n", "bot\n", "#" + "a" * 32 + "\n", "#böt\n"):
        names.write_text(bad, encoding="utf-8")
        assert subprocess.run(args, capture_output=True).returncode != 0, bad


# ---------------------------------------------------------------------- N1 case

async def test_n1_mixed_case_name_found_by_the_table_not_as_lowercase(openhop, openhop_http):
    """A real #LongFast packet opens with #LongFast's key only; the table has both
    casings, and only the one that opens the packets is stored."""
    assert {"#LongFast", "#longfast"} <= set(TABLE.names_for(hash_of("#LongFast"))) | set(
        TABLE.names_for(hash_of("#longfast")))
    assert hash_of("#LongFast") != hash_of("#longfast")
    openhop_http.packets = [gt("#LongFast", "hi", 600), gt("#LongFast", "there", 500)]
    service = await connected(openhop, openhop_http)
    await service.poll()
    rt = runtime(openhop)
    e = entry(rt, "#LongFast")
    assert (e["name"], e["state"], e["source"], e["masked"]) == (
        "#LongFast", "confirmed", "list", False)
    rows = stored(service)
    assert "#LongFast" in rows and "#longfast" not in rows
    assert rows["#LongFast"]["confirmations"] == 2


async def test_n1_operator_names_are_tried_as_given_and_lowercased(openhop, openhop_http,
                                                                   monkeypatch):
    import meshlens.store as S
    monkeypatch.setattr(S, "OPERATOR_NAMES_MAX", 2)
    service = await connected(openhop, openhop_http)
    assert await run_cmd(service, "add_name", {"name": "#MyChan"}, suffix="a") == {
        "ok": True, "result": {"name": "#MyChan", "state": "candidate"}}
    rows = stored(service)
    assert rows["#MyChan"]["source"] == rows["#mychan"]["source"] == "operator"
    assert runtime(openhop)["channels"]["candidates"]["operator"] == ["#MyChan", "#mychan"]
    # The pair counts once towards the cap.
    assert (await run_cmd(service, "add_name", {"name": "#Other"}, suffix="b"))["ok"]
    assert (await run_cmd(service, "add_name", {"name": "#third"}, suffix="c"))["error"] == \
        "at most 2 channel names can be added"
    assert (await run_cmd(service, "add_name", {"name": "#MYCHAN"}, suffix="d"))["ok"]
    # #Bot: a new operator name; its lowercase twin #bot stays built-in.
    monkeypatch.setattr(S, "OPERATOR_NAMES_MAX", 10)
    assert (await run_cmd(service, "add_name", {"name": "#Bot"}, suffix="e"))["ok"]
    rows = stored(service)
    assert rows["#Bot"]["source"] == "operator" and rows["#bot"]["source"] == "builtin"
    assert await run_cmd(service, "remove_name", {"name": "#MyChan"}, suffix="f") == {
        "ok": True, "result": {"removed": True}}
    rows = stored(service)
    assert not {"#MyChan", "#mychan", "#MYCHAN"} & set(rows)
    assert (await run_cmd(service, "hide", {"name": "#Bot"}, suffix="g"))["ok"]


async def test_n1_operator_mixed_case_name_is_confirmed_by_the_retest(openhop, openhop_http):
    openhop_http.packets = [gt("#OpsNet", "old %d" % i, 3 * DAY + i) for i in range(2)]
    service = await connected(openhop, openhop_http)
    assert (await run_cmd(service, "add_name", {"name": "#OpsNet"}))["ok"]
    await service.poll()
    rows = stored(service)
    assert rows["#OpsNet"]["state"] == "confirmed"
    assert rows["#opsnet"]["state"] == "candidate"


# ---------------------------------------------------------------------- N3 regions

def test_region_derived_names():
    assert N.region_derived("#us-tx-austin") == [
        "#us-tx-austin", "#us", "#tx", "#austin", "#us-tx", "#ustx", "#tx-austin",
        "#txaustin", "#ustxaustin"]
    assert N.region_derived("#dfw") == ["#dfw"]
    assert N.region_derived("#a--b") == ["#a--b", "#a", "#b", "#a-b", "#ab"]
    assert all(C.CHANNEL_NAME_RE.fullmatch(n) for n in N.region_derived("#" + "ab-" * 10))


async def test_n3_region_derived_name_is_found_and_labelled(openhop, openhop_http):
    assert "#txaustin" not in TABLE.names_for(hash_of("#txaustin"))
    openhop_http.packets = [gt("#txaustin", "a", 600), gt("#txaustin", "b", 500)]
    service = await connected(openhop, openhop_http)
    await service.poll()  # no region known yet: unnamed
    assert entry(runtime(openhop), "#txaustin")["state"] == "unnamed"
    assert (await run_cmd(service, "add_region", {"name": "us-tx-austin"}))["ok"]
    rt = await poll_at(service, service._clock, NOW + 300)  # the samples are tested
    e = entry(rt, "#txaustin")
    assert (e["name"], e["state"], e["source"], e["masked"]) == (
        "#txaustin", "confirmed", "region", False)


async def test_n3_neighbour_declared_region_names_are_tried(openhop, openhop_http):
    openhop_http.packets = [gt("#dfw-north", "a", 600), gt("#dfw-north", "b", 500)]
    openhop_http.scopes = {PK1: {"scopes": "#us-dfw-north", "responded_at": NOW}}
    service = await connected(openhop, openhop_http)
    await service.poll()  # the scopes arrive after the probes: the next poll uses them
    rt = await poll_at(service, service._clock, NOW + 300)
    assert entry(rt, "#dfw-north")["source"] == "region"


# ---------------------------------------------------------------------- N5 storage rules

async def test_n5_unconfirmed_list_and_search_candidates_are_never_stored(openhop,
                                                                          openhop_http):
    # Traffic on every hash byte that no name opens: thousands of table names and every
    # short name are tried, and none is stored.
    openhop_http.packets = [V.row(5, random_payload(h), NOW - 600 + h) for h in range(256)]
    service = await connected(openhop, openhop_http)
    await service.poll()
    for _ in range(3):
        assert service.search.run_slice()
    assert service.search.status()["done"] > 1000
    names = stored(service)
    assert set(names) == set(C.BUILTIN_CHANNELS)
    assert len(service.mesh.samples) == 256
    rt = runtime(openhop)
    assert rt["channels"]["candidates"]["total"] == len(C.BUILTIN_CHANNELS)
    assert rt["channels"]["table"] == {"names": TABLE.count}


async def test_n5_one_passing_packet_stores_a_candidate_and_a_second_confirms(openhop,
                                                                              openhop_http):
    openhop_http.packets = [gt("#Public", "one", 600)]
    service = await connected(openhop, openhop_http)
    await service.poll()
    rows = stored(service)
    assert rows["#Public"]["source"] == "list" and rows["#Public"]["state"] == "candidate"
    assert rows["#Public"]["confirmations"] == 1
    openhop_http.packets.append(gt("#Public", "two", -100))
    await poll_at(service, service._clock, NOW + 300)
    assert stored(service)["#Public"]["state"] == "confirmed"


def test_n5_found_names_are_evicted_like_harvested_ones(tmp_path, monkeypatch):
    """L3 stays meaningful: list, region and search rows count towards CANDIDATES_MAX and
    go before built-in and operator names (candidates first, oldest first)."""
    import meshlens.store as S
    cap = len(C.BUILTIN_CHANNELS) + 3  # the builtins, #mine, and room for two found names
    monkeypatch.setattr(S, "CANDIDATES_MAX", cap)
    store = Store(tmp_path / "s.db")
    store.set_channel_hasher(hash_of)
    store.ensure_builtin_names(NOW)
    store.add_operator_name("#mine", NOW)
    store.confirm([("#Public", "%016x" % 1, NOW), ("#Public", "%016x" % 2, NOW)], NOW,
                  {"#Public": "list"})
    store.confirm([("#ab", "%016x" % 3, NOW + 1)], NOW + 1, {"#ab": "search"})
    store.confirm([("#tx", "%016x" % 4, NOW + 2)], NOW + 2, {"#tx": "region"})
    store.confirm([("#nosrc", "%016x" % 5, NOW + 3)], NOW + 3)  # unknown, no source: dropped
    names = {n["name"]: n for n in store.channel_rows(NOW, 1)["names"]}
    assert len(names) == cap and "#ab" not in names and "#nosrc" not in names
    assert names["#Public"]["state"] == "confirmed" and names["#tx"]["source"] == "region"
    assert {"#mine", *C.BUILTIN_CHANNELS} <= set(names)


def test_n5_sample_buffer_keeps_8_recent_per_hash_for_7_days():
    buf = N.SampleBuffer()
    for i in range(12):
        buf.add(7, "%016x" % i, NOW - 100 + i, b"\x07" + bytes([i]), NOW)
    buf.add(7, "%016x" % 11, NOW, b"dupe", NOW)  # a relay copy
    snap = buf.snapshot([7], NOW)[7]
    assert [p for p, _, _ in snap] == ["%016x" % i for i in range(4, 12)]
    buf.add(9, "%016x" % 99, NOW - 8 * DAY, b"\x09old", NOW)
    assert buf.snapshot([9], NOW) == {}
    assert buf.snapshot(None, NOW + 8 * DAY) == {} and len(buf) == 0
    assert "\\x07" not in repr(buf)


async def test_n5_list_and_region_names_join_the_history_retest(openhop, openhop_http,
                                                                monkeypatch):
    h = hash_of("#LongFast")
    # Heard recently (a packet no name opens), on #LongFast only 3 days ago.
    openhop_http.packets = [V.row(5, random_payload(h), NOW - 600)]
    openhop_http.packets += [gt("#LongFast", "old %d" % i, 3 * DAY + i) for i in range(2)]
    service = await connected(openhop, openhop_http)
    await service.poll()  # the first retest: built-in names and the heard bytes' list names
    assert stored(service)["#LongFast"]["state"] == "confirmed"
    assert stored(service)["#LongFast"]["source"] == "list"
    pending, _ = service.mesh.retest_due(NOW)
    assert [p for p in pending if p[2] == "list" and p[1] == h] == []  # retested once
    # A new heard byte brings its list names back to pending; a retest an hour later.
    openhop_http.packets.append(V.row(5, random_payload(h ^ 1), NOW + 100))
    await poll_at(service, service._clock, NOW + 300)
    pending, _ = service.mesh.retest_due(NOW + 300)
    assert {p[1] for p in pending if p[2] == "list"} == {h ^ 1}
    openhop_http.requests.clear()
    await poll_at(service, service._clock, NOW + 3700)
    scans = [r for r in requests(openhop_http, "/api/filtered_packets")
             if float(r["query"]["start_timestamp"][0]) == NOW + 3700 - 31 * DAY]
    assert scans and service.mesh.retest_due(NOW + 3700)[0] == []


# ---------------------------------------------------------------------- N4 the search

def _search(tmp_path, targets, **kw):
    store = Store(tmp_path / "s.db")
    store.set_channel_hasher(hash_of)
    found = []

    def record(passes, sources, now):
        found.append((passes, sources))
        store.confirm(passes, now, sources)
    return store, found, N.NameSearch(store, targets, record, clock=lambda: NOW, **kw)


def _samples(*channels_):
    out = {}
    for i, (channel, text) in enumerate(channels_):
        payload = V.group_text(channel, "alice", text, ts=int(NOW) - i)
        out.setdefault(payload[0], []).append(("%016x" % (i + 1), NOW - i, payload))
    return out


def test_search_finds_a_short_name_from_samples(tmp_path):
    targets = _samples(("#q7", "a"), ("#q7", "b"))
    store, found, search = _search(tmp_path, lambda now: targets)
    while search.status()["done"] <= _index_of("#q7"):
        assert search.run_slice()
    (passes, sources), = found
    assert sources == {"#q7": "search"} and {p[0] for p in passes} == {"#q7"}
    assert len(passes) == 2
    row = store.channel_rows(NOW, 1)["names"][0]
    assert (row["name"], row["source"], row["state"]) == ("#q7", "search", "confirmed")
    assert search.status()["found"] == 1 and search.status()["state"] == "running"
    assert search.status()["length"] == 4 and search.status()["total"] == 1727604


def test_search_cursor_resumes_after_a_restart_and_restarts_on_a_new_version(
        tmp_path, monkeypatch):
    targets = {5: [("%016x" % 1, NOW, random_payload(5))]}
    store, _, search = _search(tmp_path, lambda now: targets)
    assert search.run_slice(budget_s=0.02)
    first = search.status()["done"]
    assert 0 < first < 1727604
    assert search.run_slice(budget_s=0.02)  # not saved: within SEARCH_SAVE_S
    assert store.get_state("search")["index"] == first
    search.save()
    second = search.status()["done"]
    assert store.get_state("search")["index"] == second > first

    again = N.NameSearch(store, lambda now: targets, lambda *a: None, clock=lambda: NOW)
    assert again.status() == {"state": "idle", "done": second, "total": 1727604,
                              "length": 4, "found": 0}
    assert again.run_slice(budget_s=0.02) and again.status()["done"] > second

    monkeypatch.setattr(C, "SEARCH_VERSION", C.SEARCH_VERSION + 1)
    fresh = N.NameSearch(store, lambda now: targets, lambda *a: None, clock=lambda: NOW)
    assert fresh.status()["done"] == 0


def test_search_moves_to_5_then_6_characters_then_finishes_once(tmp_path):
    targets = {5: [("%016x" % 1, NOW, random_payload(5))]}
    store, _, search = _search(tmp_path, lambda now: targets)
    # Byte 05 has been searched all along (N8: nothing to search again for it).
    active = {"05": 0}
    store.set_state("search", {"version": C.SEARCH_VERSION, "length": 4, "active": active,
                               "index": 1727604 - 40, "found": 3, "done": False})
    search = N.NameSearch(store, lambda now: targets, lambda *a: None, clock=lambda: NOW)
    assert search.run_slice(budget_s=0.0)  # two chunks: the end of the phase
    assert search.run_slice(budget_s=0.0) and search.status()["length"] == 5
    assert store.get_state("search")["length"] == 5  # a phase change is saved at once
    total5, total6 = 38 ** 5, 36 ** 6
    assert search.status()["total"] == total5
    store.set_state("search", {"version": C.SEARCH_VERSION, "length": 5, "active": active,
                               "index": total5 - 38, "found": 3, "done": False})
    search = N.NameSearch(store, lambda now: targets, lambda *a: None, clock=lambda: NOW)
    assert search.run_slice(budget_s=0.0)
    assert search.status() == {"state": "running", "done": 0, "total": total6,
                               "length": 6, "found": 3}  # N9: then 6 characters
    assert store.get_state("search")["length"] == 6
    store.set_state("search", {"version": C.SEARCH_VERSION, "length": 6, "active": active,
                               "index": total6 - 36, "found": 3, "done": False})
    search = N.NameSearch(store, lambda now: targets, lambda *a: None, clock=lambda: NOW)
    assert search.run_slice(budget_s=0.0)
    assert search.status() == {"state": "done", "done": total6, "total": total6,
                               "length": 6, "found": 3}
    assert search.run_slice() is False  # it runs once
    again = N.NameSearch(store, lambda now: targets, lambda *a: None, clock=lambda: NOW)
    assert again.status()["state"] == "done" and again.run_slice() is False


def test_n9_a_search_finished_at_5_characters_goes_on_to_6(tmp_path):
    """A cursor saved by Revision 5's code (done after 5 characters, no N8 fields) carries on
    with 6 characters rather than starting again."""
    targets = {5: [("%016x" % 1, NOW, random_payload(5))]}
    store, _, _ = _search(tmp_path, lambda now: targets)
    store.set_state("search", {"version": C.SEARCH_VERSION, "length": 5, "index": 38 ** 5,
                               "found": 4, "done": True})
    search = N.NameSearch(store, lambda now: targets, lambda *a: None, clock=lambda: NOW)
    assert search.status() == {"state": "idle", "done": 0, "total": 36 ** 6, "length": 6,
                               "found": 4}


def test_n9_six_character_cursor_resumes_after_a_restart(tmp_path):
    targets = {5: [("%016x" % 1, NOW, random_payload(5))]}
    store, _, _ = _search(tmp_path, lambda now: targets)
    store.set_state("search", {"version": C.SEARCH_VERSION, "length": 6, "index": 1234567,
                               "found": 2, "done": False, "active": {"05": 9}})
    search = N.NameSearch(store, lambda now: targets, lambda *a: None, clock=lambda: NOW)
    assert search.status()["done"] == 1234567 and search.status()["length"] == 6
    assert search.run_slice(budget_s=0.02)
    moved = search.status()["done"]
    assert moved > 1234567
    search.save()
    again = N.NameSearch(store, lambda now: targets, lambda *a: None, clock=lambda: NOW)
    assert again.status() == {"state": "idle", "done": moved, "total": 36 ** 6, "length": 6,
                              "found": 2}
    assert again.run_slice(budget_s=0.02) and again.status()["done"] > moved
    # Byte 05 stayed active: nothing to search again.
    assert again._state["queue"] == {} and again._state["pass"] is None


def test_search_names_cover_the_whole_space_in_order(monkeypatch):
    seen = []

    class Spy(list):
        def append(self, item):
            seen.append(item)
    index = 0
    # A table that accepts every byte, with a MAC check and a probe that always pass.
    table = N.sample_table({h: [("p", NOW, bytes(3 + 16))] for h in range(256)})
    monkeypatch.setattr(N, "_hmac_digest", lambda key, msg, digest: bytes(32))
    monkeypatch.setattr(mk_channels, "probe_group_text", lambda secret, payload, **kw: (
        True, []))
    hits = Spy()
    while index < 36 + 36 * 3:
        index = N._chunk(4, index, table, hits)
    names = [n for n, _, _ in seen]
    assert names[:36] == ["#" + c for c in C.SEARCH_ALPHABET_4]
    assert names[36:40] == ["#aa", "#ab", "#ac", "#ad"] and names[-1] == "#c9"
    assert len(names) == len(set(names)) == 36 * 4


def test_search_skips_confirmed_and_unheard_hashes(tmp_path, monkeypatch):
    store = Store(tmp_path / "s.db")
    poller = MeshPoller(store)
    store.ensure_builtin_names(NOW)
    heard, named = hash_of("#q7"), hash_of("#bot")
    unheard = next(h for h in range(256) if h not in (heard, named))
    store.record_packets([(heard, NOW, "d"), (named, NOW, "d")], [], [], [], {}, NOW)
    store.confirm([("#bot", "%016x" % 1, NOW), ("#bot", "%016x" % 2, NOW)], NOW)
    poller.refresh_names()
    assert poller.unnamed == {heard}
    for h, ph in ((heard, "a"), (named, "b"), (unheard, "c")):
        poller.samples.add(h, ph * 16, NOW, random_payload(h), NOW)
    assert set(poller.search_targets(NOW)) == {heard}

    # Only the heard, unnamed byte's samples are checked (the MAC check comes first).
    probed = []
    real = N._hmac_digest
    byte_of = {payload[3:]: payload[0] for rows in poller.samples.snapshot(None, NOW).values()
               for _, _, payload in rows}

    def spy(key, msg, digest):
        probed.append(byte_of[msg])
        return real(key, msg, digest)
    monkeypatch.setattr(N, "_hmac_digest", spy)
    search = N.NameSearch(store, poller.search_targets, poller.record_found,
                          clock=lambda: NOW)
    assert search.run_slice(budget_s=0.05)
    assert probed and set(probed) == {heard}

    # Once its byte has a confirmed name, a hash is no longer searched; nothing left: idle.
    store.confirm([("#q7", "%016x" % 3, NOW), ("#q7", "%016x" % 4, NOW)], NOW,
                  {"#q7": "search"})
    poller.refresh_names()
    assert poller.search_targets(NOW) == {}
    assert search.run_slice() is False and search.status()["state"] == "idle"


def test_search_slices_stay_within_budget(tmp_path):
    """Worst case: every hash byte unnamed with 8 samples. Each slice ends within its
    budget plus one chunk, and the pause after it keeps the duty at 25 %."""
    targets = {h: [("%016x" % (h * 8 + i), NOW, random_payload(h)) for i in range(8)]
               for h in range(256)}
    _, _, search = _search(tmp_path, lambda now: targets)
    for _ in range(3):
        start = time.perf_counter()
        cpu = time.thread_time()
        assert search.run_slice()
        elapsed, used = time.perf_counter() - start, time.thread_time() - cpu
        assert elapsed <= C.SEARCH_SLICE_S + 0.05
        assert used <= elapsed + 0.01
        pause = N.pause_after(elapsed)
        assert used / (elapsed + pause) <= C.SEARCH_DUTY + 0.01
    assert N.pause_after(0.2) == pytest.approx(0.6)


def test_search_rolls_back_when_a_find_cannot_be_stored(tmp_path):
    targets = _samples(("#q7", "a"))

    def fail(*a):
        raise RuntimeError("disk full")
    store = Store(tmp_path / "s.db")
    search = N.NameSearch(store, lambda now: targets, fail, clock=lambda: NOW)
    with pytest.raises(RuntimeError):
        while True:
            search.run_slice()
    assert search._state["index"] <= _index_of("#q7")


# ---------------------------------------------------------------------- N6 masking

def _view(name, source, *, revealed=False):
    h = hash_of(name)
    rows = {"hashes": [{"hash": h, "first_heard": NOW, "last_heard": NOW, "packets": 2}],
            "days": [], "hidden_hashes": set(),
            "names": [{"name": name, "hash": h, "source": source, "state": "confirmed",
                       "confirmations": 2, "confirmed_at": NOW, "added_at": NOW,
                       "hidden": 0, "revealed": int(revealed)}]}
    (e,) = analytics.channels_view(rows, NOW)
    return e["name"], e["masked"]


@pytest.mark.parametrize("name, masked_as", [
    ("#q7z3k", "#q7…"),                        # random-looking
    ("#ab", None),                             # short and plain: shown
])
def test_n6_search_names_are_masked_like_tags(name, masked_as):
    if masked_as is None:
        assert _view(name, "search") == (name, False)
    else:
        assert _view(name, "search") == (masked_as, True)
        assert _view(name, "search", revealed=True) == (name, False)
        assert _view(name, "tag") == (masked_as, True)


@pytest.mark.parametrize("source", ["list", "region", "builtin", "operator"])
def test_n6_list_and_region_names_are_never_masked(source):
    for name in ("#zx9q4k7w", "#averyveryverylongname"):
        assert _view(name, source) == (name, False)


async def test_n6_search_name_end_to_end(openhop, openhop_http):
    openhop_http.packets = [gt("#q7", "a", 600), gt("#q7", "b", 500)]
    service = await connected(openhop, openhop_http)
    await service.poll()
    assert entry(runtime(openhop), "#q7")["state"] == "unnamed"
    finish_search_to(service, "#q7")
    service._recompute_mesh(NOW)
    service.write_runtime()
    rt = runtime(openhop)
    e = entry(rt, "#q7")
    assert (e["name"], e["state"], e["source"], e["masked"]) == (
        "#q7", "confirmed", "search", False)
    assert rt["channels"]["search"]["found"] == 1


# ---------------------------------------------------------------------- L1 canary (N5)

async def test_l1_n5_samples_never_leave_process_memory(openhop, openhop_http, caplog):
    """The sample buffer, the table, region names and the search: no payload, plaintext or
    sender reaches the DB (or its WAL), runtime.json, mailbox.json, a log or a result."""
    caplog.set_level(logging.DEBUG)
    marker, sender = "CANARY-n5-41c2-text", "canary-sender-n5"
    rows = [gt(ch, f"{marker} {i}", 900 - 10 * i, sender=sender)
            for i, ch in enumerate(["#LongFast", "#LongFast", "#q7", "#q7", "#txaustin",
                                    "#txaustin", "#zzunknownzz", "#zzunknownzz"])]
    rows += [V.row(5, random_payload(h), NOW - 300 + h) for h in range(0, 256, 17)]
    openhop_http.packets = rows
    service = await connected(openhop, openhop_http, config={"channel_tags": True})
    assert (await run_cmd(service, "add_region", {"name": "us-tx-austin"}, suffix="r"))["ok"]
    await service.poll()
    finish_search_to(service, "#q7")
    service.search.save()
    for n, (action, args) in enumerate([
            ("add_name", {"name": "#MyOps"}), ("hide", {"name": "#LongFast"}),
            ("reveal", {"hash": "%02x" % hash_of("#q7")})]):
        assert (await run_cmd(service, action, args, suffix="m%d" % n))["ok"]
    service.write_runtime()
    names = stored(service)
    assert {"#LongFast", "#q7", "#txaustin"} <= {n for n, r in names.items()
                                                 if r["state"] == "confirmed"}
    assert len(service.mesh.samples) >= 8  # the payloads are in memory ...

    secrets = [marker, sender]
    for r in rows:
        secrets += [r["payload"], r["payload"].upper(), r["raw_packet"]]
        secrets.append(bytes.fromhex(r["payload"]))
    for name in os.listdir(openhop.data):  # ... and nowhere else
        data = (openhop.data / name).read_bytes()
        for s in secrets:
            needle = s if isinstance(s, bytes) else s.encode()
            assert needle not in data, (name, str(s)[:20])
    blob = json.dumps(service.results) + caplog.text + json.dumps(runtime(openhop))
    blob += json.dumps(service.store.get_state("search"))
    for s in secrets:
        if isinstance(s, str):
            assert s not in blob


# ---------------------------------------------------------------------- the heartbeat

async def test_heartbeat_continues_while_the_search_runs(openhop, openhop_http, monkeypatch):
    from meshlens.manager import PluginManager
    from meshlens.service import Service
    from meshlens.token import TokenStore
    monkeypatch.setattr(C, "RUNTIME_HEARTBEAT_S", 0.05)
    monkeypatch.setattr(C, "SEARCH_IDLE_S", 0.05)
    t = time.time()
    # Every hash byte heard and unnamed, with 8 samples: the heaviest search there is.
    openhop_http.packets = [V.row(5, random_payload(h), t - 600 + h + i / 10, salt=str(i))
                            for h in range(256) for i in range(8)]
    write_config(openhop, openhop_url=openhop_http.url)
    TokenStore(openhop.data).save(TOKEN, 7)
    service = Service(openhop.data, manager=PluginManager(openhop.socket_path))
    task = asyncio.create_task(service.run())
    rt_path, stamps = openhop.data / "runtime.json", []
    deadline = time.monotonic() + 8
    running_since = None
    while time.monotonic() < deadline:
        await asyncio.sleep(0.02)
        if service.search.status()["state"] == "running" and running_since is None:
            running_since = time.monotonic()
        if running_since is not None:
            if rt_path.exists():
                at = json.loads(rt_path.read_text())["updated_at"]
                if not stamps or stamps[-1] != at:
                    stamps.append(at)
            if time.monotonic() - running_since > 2.0:
                break
    assert running_since is not None, "the search never started"
    done = service.search.status()["done"]
    service.stop()
    await asyncio.wait_for(task, 3)
    assert done > 0 and len(stamps) >= 15
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert max(gaps) < 0.5, max(gaps)
    assert service.store.get_state("search")["index"] >= done  # saved on the way out
    assert runtime_of(service)["channels"]["search"]["state"] in ("running", "idle")
