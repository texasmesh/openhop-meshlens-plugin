"""Finding names with no outside help (docs/DESIGN.md Revision 6, N7-N11): 7 days of
in-memory samples, the re-search, the 6-character search, the dictionary and compound
names. Every name here is synthetic or comes from Mesh Lens's own lists."""

from __future__ import annotations

import gzip
import json
import logging
import os
import shutil
import subprocess
import sys
import time

import pytest

import mesh_vectors as V
from meshlens import constants as C
from meshlens import names as N
from meshlens.mesh import hash_of
from meshlens.store import Store
from test_mesh import entry, gt, poll_at, requests
from test_names import ROOT, TABLE, _index_of, finish_search_to, random_payload, stored
from test_service import NOW, connected, run_cmd, runtime

DAY = 86400.0
WORDS = N.Dictionary()


@pytest.fixture(autouse=True)
def pauses(monkeypatch):
    import meshlens.mesh as M
    slept: list[float] = []
    monkeypatch.setattr(M, "_sleep", slept.append)
    return slept


def in_dictionary(name: str) -> bool:
    return any(name in names for _, names in WORDS.iter_bytes({hash_of(name)}))


def on_no_list(name: str) -> bool:
    return name not in TABLE.names_for(hash_of(name)) and not in_dictionary(name)


def finish_sweep(service, *, max_slices: int = 200) -> None:
    for _ in range(max_slices):
        if not service.mesh.sweep.run_slice(budget_s=1.0):
            return
    raise AssertionError("the sweep did not finish")


def search_until(service, name: str, *, max_slices: int = 400) -> None:
    for _ in range(max_slices):
        row = stored(service).get(name)
        if row is not None and row["state"] == "confirmed":
            return
        assert service.search.run_slice()
    raise AssertionError("the search did not find %s" % name)


# ---------------------------------------------------------------------- N7 7 days of samples

async def test_n7_backfill_fills_samples_from_7_days_paged_backwards(openhop, openhop_http,
                                                                     monkeypatch, pauses):
    monkeypatch.setattr(C, "BACKFILL_PAGE", 2)
    old = [V.row(5, random_payload(h), NOW - 3 * DAY - h) for h in range(5)]
    older = [V.row(5, random_payload(99), NOW - 8 * DAY)]  # past 7 days: not asked for
    openhop_http.packets = old + older
    service = await connected(openhop, openhop_http)
    assert not service.mesh.samples_ready
    assert service.search.run_slice() is False  # nothing is new while samples load
    await service.poll()
    scans = [r for r in requests(openhop_http, "/api/filtered_packets")
             if float(r["query"]["start_timestamp"][0]) == NOW - 7 * DAY]
    # The end bound is inclusive (as openHop's <=): each page re-reads its boundary row.
    assert 3 <= len(scans) <= C.BACKFILL_PAGES_MAX
    assert all(r["query"]["type"] == ["5"] and r["query"]["limit"] == ["2"] for r in scans)
    ends = [float(r["query"]["end_timestamp"][0]) for r in scans[1:]]
    assert ends == sorted(ends, reverse=True)
    assert pauses == [C.BACKFILL_PAUSE_S] * (len(scans) - 1)
    assert service.mesh.samples_ready and service.mesh.backfilled
    assert set(service.mesh.samples.snapshot(None, NOW)) == set(range(5))
    # Samples only: nothing counted (the poll's 24 h window had none of them) ...
    heard_in_db, _ = service.store.channel_hash_sets()
    assert heard_in_db == set()
    # ... but the bytes count as heard for the finders, in memory.
    assert service.mesh.unnamed == frozenset(range(5))
    # Once per start.
    openhop_http.requests.clear()
    await poll_at(service, service._clock, NOW + 300)
    assert not [r for r in requests(openhop_http, "/api/filtered_packets")
                if float(r["query"]["start_timestamp"][0]) == NOW + 300 - 7 * DAY]


async def test_n7_a_failed_backfill_is_tried_again_next_poll(openhop, openhop_http,
                                                             monkeypatch, caplog):
    import meshlens.service as S
    from meshlens.openhop import OpenHopError
    service = await connected(openhop, openhop_http)
    real, calls = S.OpenHopClient.packets, []

    def packets(self, ptype, since, limit, end_ts=None, route=None):
        if since == service._clock() - C.SAMPLES_BACKFILL_S:  # the backfill only
            calls.append(since)
            raise OpenHopError("HTTP 500")
        return real(self, ptype, since, limit, end_ts=end_ts, route=route)
    monkeypatch.setattr(S.OpenHopClient, "packets", packets)
    await service.poll()
    assert runtime(openhop)["connection"]["error"] is None  # the poll itself worked
    assert service.mesh.samples_ready and not service.mesh.backfilled
    assert "could not read the last 7 days" in caplog.text
    monkeypatch.setattr(S.OpenHopClient, "packets", real)
    await poll_at(service, service._clock, NOW + 300)
    assert service.mesh.backfilled and len(calls) == 1


async def test_n7_yo_style_name_heard_only_3_days_ago_is_found_by_the_search(openhop,
                                                                           openhop_http):
    """A 2-character name whose only packets are 3 days old: the 24 h poll never sees it,
    the 7-day backfill does, and the search names it."""
    assert on_no_list("#q7")
    openhop_http.packets = [gt("#q7", "hi", 3 * DAY), gt("#q7", "again", 3 * DAY + 60)]
    service = await connected(openhop, openhop_http)
    await service.poll()
    assert hash_of("#q7") in service.mesh.unnamed
    finish_search_to(service, "#q7")
    row = stored(service)["#q7"]
    assert (row["source"], row["state"], row["confirmations"]) == ("search", "confirmed", 2)
    service._recompute_mesh(NOW)
    service.write_runtime()
    e = entry(runtime(openhop), "#q7")
    assert (e["name"], e["source"], e["state"]) == ("#q7", "search", "confirmed")


# ---------------------------------------------------------------------- N8 the re-search

def _searcher(tmp_path, targets):
    store = Store(tmp_path / "s.db")
    store.set_channel_hasher(hash_of)
    found = []

    def record(passes, sources, now):
        found.append(sources)
        store.confirm(passes, now, sources)
    return store, found, record


def test_n8_a_byte_with_first_samples_after_the_search_passed_it_is_searched_again(tmp_path):
    q7 = V.group_text("#q7", "alice", "a", ts=int(NOW))
    other = random_payload(hash_of("#q7") ^ 0x55)
    targets = {other[0]: [("%016x" % 1, NOW, other)]}
    store, found, record = _searcher(tmp_path, targets)
    search = N.NameSearch(store, lambda now: dict(targets), record, clock=lambda: NOW)
    while search.status()["done"] <= _index_of("#q7") + 2000:
        assert search.run_slice(budget_s=0.01)
    passed = search.status()["done"]
    assert found == []  # #q7's byte had no samples when the search went past it
    targets[q7[0]] = [("%016x" % 2, NOW, q7)]
    assert search.run_slice(budget_s=0.05)
    assert found == [{"#q7": "search"}]  # the re-search found it at once
    assert search.status()["done"] > passed  # and the main search went on meanwhile
    row = store.channel_rows(NOW, 1)["names"][0]
    assert (row["name"], row["source"]) == ("#q7", "search")
    state = store.get_state("search")
    assert "%02x" % q7[0] in state["active"]


def test_n8_the_re_search_queue_and_pass_survive_a_restart(tmp_path):
    a, b = random_payload(10), random_payload(20)
    targets = {10: [("%016x" % 1, NOW, a)]}
    store, _, record = _searcher(tmp_path, targets)
    search = N.NameSearch(store, lambda now: dict(targets), record, clock=lambda: NOW)
    for _ in range(3):
        assert search.run_slice(budget_s=0.01)
    targets[20] = [("%016x" % 2, NOW, b)]
    assert search.run_slice(budget_s=0.01)  # byte 20 queued and its pass started
    s = store.get_state("search")
    assert s["pass"]["bytes"] == {"14": s["active"]["14"]} and s["pass"]["index"] > 0
    at = s["pass"]["index"]
    # A third byte while the pass runs: queued for the next pass.
    targets[30] = [("%016x" % 3, NOW, random_payload(30))]
    assert search.run_slice(budget_s=0.01)
    search.save()
    s = store.get_state("search")
    assert set(s["queue"]) == {"1e"} and s["pass"]["index"] > at
    again = N.NameSearch(store, lambda now: dict(targets), record, clock=lambda: NOW)
    assert again._state["pass"] == s["pass"] and again._state["queue"] == s["queue"]
    # Byte 20 loses its samples: its pass stops; when they come back it is queued again.
    del targets[20]
    assert again.run_slice(budget_s=0.01)
    assert again._state["pass"]["bytes"] == {"1e": again._state["pass"]["bytes"]["1e"]}
    targets[20] = [("%016x" % 4, NOW, b)]
    assert again.run_slice(budget_s=0.01)
    assert "14" in again._state["queue"]


def test_n8_bytes_seen_before_the_search_starts_need_no_re_search(tmp_path):
    targets = {7: [("%016x" % 1, NOW, random_payload(7))]}
    store, _, record = _searcher(tmp_path, targets)
    search = N.NameSearch(store, lambda now: targets, record, clock=lambda: NOW)
    assert search.run_slice(budget_s=0.01)
    assert search._state["queue"] == {} and search._state["pass"] is None
    assert search._state["active"] == {"07": 0}


async def test_n8_end_to_end_re_search_after_the_backfill(openhop, openhop_http):
    """A repeater whose search went past the 4-character names before this version: the
    backfill brings #q7's 3-day-old packets, and the re-search names it."""
    store = Store(openhop.data / C.STORE_FILE)
    store.set_state("search", {"version": C.SEARCH_VERSION, "length": 5, "index": 0,
                               "found": 0, "done": False})
    del store
    openhop_http.packets = [gt("#q7", "hi", 3 * DAY), gt("#q7", "again", 3 * DAY + 60)]
    service = await connected(openhop, openhop_http)
    await service.poll()
    search_until(service, "#q7")
    assert stored(service)["#q7"]["source"] == "search"
    assert service.search.status()["length"] == 5


async def test_n8_list_names_meet_new_samples_at_most_hourly(openhop, openhop_http):
    h = hash_of("#LongFast")
    openhop_http.packets = [V.row(5, random_payload(h), NOW - 600)]  # the byte, no match
    service = await connected(openhop, openhop_http)
    await service.poll()
    assert "#LongFast" not in stored(service)
    openhop_http.packets += [gt("#LongFast", "a", -100), gt("#LongFast", "b", -200)]
    await poll_at(service, service._clock, NOW + 300)  # new samples, names tried before
    assert "#LongFast" not in stored(service)
    rt = await poll_at(service, service._clock, NOW + 3700)  # the hourly re-try
    assert entry(rt, "#LongFast")["source"] == "list"
    assert stored(service)["#LongFast"]["state"] == "confirmed"


# ---------------------------------------------------------------------- N10 dictionary

def test_n10_dictionary_artifact_is_sound_and_streamed_by_byte():
    with gzip.open(N.DATA_DIR / C.WORDS_FILE, "rt", encoding="ascii") as f:
        header = json.loads(f.readline())
    assert header["version"] == C.WORDS_VERSION and 200_000 < header["count"] < 260_000
    assert set(header["sources"]) == {"web2", "propernames"}
    h = hash_of("#zymurgy")
    got = list(WORDS.iter_bytes({h, 3}))
    assert [b for b, _ in got] == sorted({h, 3})
    for b, names in got:
        assert names and all(hash_of(n) == b and C.CHANNEL_NAME_RE.fullmatch(n)
                             for n in names)
    assert "#zymurgy" in dict(got)[h]
    assert in_dictionary("#Brandon") and in_dictionary("#brandon")  # as given, lowercased
    assert not in_dictionary("#public")  # in the name list: not repeated
    assert list(WORDS.iter_bytes(())) == []


def test_n10_a_damaged_dictionary_gives_what_it_can(tmp_path, caplog):
    good = (N.DATA_DIR / C.WORDS_FILE).read_bytes()
    path = tmp_path / "w.gz"
    path.write_bytes(good[: len(good) // 2])  # cut short
    got = list(N.Dictionary(path).iter_bytes(range(256)))
    assert got and got[-1][0] < 255
    assert "dictionary is missing or unreadable" in caplog.text
    assert list(N.Dictionary(tmp_path / "missing.gz").iter_bytes({1})) == []
    path.write_bytes(gzip.compress(b'{"version": 9}\n=00\nab\n'))
    assert list(N.Dictionary(path).iter_bytes({0})) == []


async def test_n10_dictionary_word_is_found_and_labelled(openhop, openhop_http):
    assert in_dictionary("#zymurgy") and "#zymurgy" not in TABLE.names_for(
        hash_of("#zymurgy"))
    openhop_http.packets = [gt("#zymurgy", "a", 2 * DAY), gt("#zymurgy", "b", 2 * DAY + 9)]
    service = await connected(openhop, openhop_http)
    await service.poll()
    assert "#zymurgy" not in stored(service)  # the poll does not try the dictionary
    finish_sweep(service)
    row = stored(service)["#zymurgy"]
    assert (row["source"], row["state"]) == ("dictionary", "confirmed")
    service._recompute_mesh(NOW)
    service.write_runtime()
    e = entry(runtime(openhop), "#zymurgy")
    assert (e["name"], e["source"], e["masked"]) == ("#zymurgy", "dictionary", False)


# ---------------------------------------------------------------------- N11 compounds

def test_n11_tokens_and_compounds():
    tokens = N.load_tokens()
    assert {"sa", "satx", "atx", "dfw", "okc"} <= set(tokens.places)
    assert {"tx", "ca", "ny"} <= set(tokens.states) and len(tokens.states) >= 50
    assert {"mesh", "bot", "wx", "ride", "alerts", "emcomm"} <= set(tokens.pieces)
    assert N.region_tokens(["#tx-san-antonio"]) == ["tx", "san", "antonio", "ts", "sa", "tsa"]
    names = set(N.compounds(["zq"], ["mesh", "bot"], ["meshy"]))
    assert {"#zqmesh", "#zq-mesh", "#zq_mesh", "#meshzq", "#mesh-zq", "#bot_zq",
            "#meshymesh", "#meshy-bot", "#zqvszq", "#zqvzq", "#meshvsmesh"} <= names
    assert all(C.CHANNEL_NAME_RE.fullmatch(n) for n in names)
    long = list(N.compounds(["a" * 27], ["mesh"], ["b" * 29]))  # too long ones are left out
    assert "#" + "a" * 27 + "-mesh" not in long and "#" + "a" * 27 + "mesh" in long
    assert all(C.CHANNEL_NAME_RE.fullmatch(n) for n in long)


def test_n11_a_bad_tokens_file_is_tolerated(tmp_path, caplog):
    path = tmp_path / "t.txt"
    path.write_text("[places]\nok\nBAD\n[nope]\nx\n[pieces]\nmesh\n")
    tokens = N.load_tokens(path)
    assert tokens == N.Tokens(("ok",), (), ("mesh",))
    assert "tokens are missing or partly unreadable" in caplog.text
    assert N.load_tokens(tmp_path / "missing") == N.Tokens((), (), ())


async def test_n11_compound_names_are_found_and_labelled(openhop, openhop_http):
    region_part = "#qrkvillemesh"  # a part of an operator region, plus the piece "mesh"
    token_piece = "#okc-ride"      # a curated place token, "-", a curated piece
    word_piece = "#musicwx"         # a name-list word plus a piece
    initials = "#qvbot"            # the initials of a region's parts, plus "bot"
    for name in (region_part, token_piece, word_piece, initials):
        assert on_no_list(name), name
    openhop_http.packets = [gt(n, "x %d" % i, DAY + 60 * k + i)
                            for k, n in enumerate((region_part, token_piece, word_piece,
                                                   initials)) for i in range(2)]
    service = await connected(openhop, openhop_http)
    assert (await run_cmd(service, "add_region", {"name": "qrkville-vale"}))["ok"]
    await service.poll()
    finish_sweep(service)
    rows = stored(service)
    for name in (region_part, token_piece, word_piece, initials):
        assert (rows[name]["source"], rows[name]["state"]) == ("compound", "confirmed"), name
    service._recompute_mesh(NOW)
    service.write_runtime()
    assert entry(runtime(openhop), "#okc-ride")["source"] == "compound"


async def test_n11_a_new_region_sweeps_the_samples_again_at_once(openhop, openhop_http):
    openhop_http.packets = [gt("#zqxmesh", "a", 600), gt("#zqxmesh", "b", 500)]
    service = await connected(openhop, openhop_http)
    await service.poll()
    finish_sweep(service)
    assert "#zqxmesh" not in stored(service)
    assert service.mesh.sweep.run_slice() is False  # swept; nothing new
    assert (await run_cmd(service, "add_region", {"name": "us-zqx"}))["ok"]
    finish_sweep(service)
    assert stored(service)["#zqxmesh"]["source"] == "compound"


def _sweep(entries, *, clock, inputs=None, words=None):
    found = []
    sweep = N.CandidateSweep(lambda now: entries, inputs or (lambda: ("s", [], [], [])),
                             lambda passes, sources, now: found.append(dict(sources)),
                             words or N.Dictionary(), clock=clock)
    return sweep, found


def test_n8_sweep_tries_new_bytes_at_once_and_new_samples_hourly():
    t = [NOW]
    h = hash_of("#zymurgy")
    entries = {h: [("%016x" % 1, NOW, random_payload(h), 1)]}
    sweep, found = _sweep(entries, clock=lambda: t[0])
    while sweep.run_slice(budget_s=1.0):
        pass
    assert found == []
    real = V.group_text("#zymurgy", "alice", "a", ts=int(NOW))
    entries[h].append(("%016x" % 2, NOW, real, 2))
    t[0] = NOW + 600
    assert sweep.run_slice() is False  # a byte already swept: new samples wait
    other = hash_of("#yo")
    entries[other] = [("%016x" % 3, NOW, random_payload(other), 3)]
    while sweep.run_slice(budget_s=1.0):  # a new byte goes at once, alone
        pass
    assert found == []
    t[0] = NOW + C.RESWEEP_S + 1
    while sweep.run_slice(budget_s=1.0):
        pass
    assert found == [{"#zymurgy": "dictionary"}]


def test_n10_n11_sweep_slices_stay_within_budget():
    """Worst case: every hash byte unnamed with 8 samples."""
    entries = {h: [("%016x" % (h * 8 + i), NOW, random_payload(h), h * 8 + i)
                   for i in range(8)] for h in range(256)}
    tokens = N.load_tokens()
    sweep, _ = _sweep(entries, clock=lambda: NOW, inputs=lambda: (
        "s", tokens.places + tokens.states, tokens.pieces, TABLE.words()))
    for _ in range(3):
        start = time.perf_counter()
        cpu = time.thread_time()
        assert sweep.run_slice()
        elapsed, used = time.perf_counter() - start, time.thread_time() - cpu
        assert elapsed <= C.SEARCH_SLICE_S + 0.05
        pause = N.pause_after(elapsed)
        assert used / (elapsed + pause) <= C.SEARCH_DUTY + 0.01


def test_n8_search_slice_with_a_re_search_stays_within_budget(tmp_path):
    targets = {h: [("%016x" % (h * 8 + i), NOW, random_payload(h)) for i in range(8)]
               for h in range(256)}
    store, _, record = _searcher(tmp_path, targets)
    store.set_state("search", {"version": C.SEARCH_VERSION, "length": 6, "index": 10 ** 6,
                               "found": 0, "done": False})
    search = N.NameSearch(store, lambda now: targets, record, clock=lambda: NOW)
    for _ in range(3):
        start = time.perf_counter()
        assert search.run_slice()
        assert time.perf_counter() - start <= C.SEARCH_SLICE_S + 0.05
    assert search._state["pass"] is not None and search.status()["done"] > 10 ** 6


# ---------------------------------------------------------------------- L1 canary (N7)

async def test_l1_n7_backfilled_samples_never_leave_process_memory(openhop, openhop_http,
                                                                   caplog):
    """The 7-day backfill, the re-search, the dictionary and compound sweep: no payload,
    plaintext or sender reaches the DB (or its WAL), runtime.json, mailbox.json, a log, a
    result or the search cursor."""
    caplog.set_level(logging.DEBUG)
    marker, sender = "CANARY-n7-9b1e-text", "canary-sender-n7"
    names = ["#q7", "#q7", "#zymurgy", "#zymurgy", "#okc-ride", "#okc-ride",
             "#zzunknownzz", "#zzunknownzz"]
    rows = [gt(ch, f"{marker} {i}", 3 * DAY + 10 * i, sender=sender)
            for i, ch in enumerate(names)]
    rows += [V.row(5, random_payload(h), NOW - 5 * DAY + h) for h in range(0, 256, 17)]
    openhop_http.packets = rows
    store = Store(openhop.data / C.STORE_FILE)
    store.set_state("search", {"version": C.SEARCH_VERSION, "length": 5, "index": 0,
                               "found": 0, "done": False})
    del store
    service = await connected(openhop, openhop_http, config={"channel_tags": True})
    await service.poll()
    search_until(service, "#q7")
    finish_sweep(service)
    service.search.save()
    await poll_at(service, service._clock, NOW + 300)
    service.write_runtime()
    got = stored(service)
    assert {"#q7", "#zymurgy", "#okc-ride"} <= {n for n, r in got.items()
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


# ---------------------------------------------------------------------- runtime contract

async def test_runtime_search_length_and_new_sources(openhop, openhop_http):
    service = await connected(openhop, openhop_http)
    store = service.store
    store.confirm([("#zymurgy", "%016x" % 1, NOW), ("#zymurgy", "%016x" % 2, NOW)], NOW,
                  {"#zymurgy": "dictionary"})
    store.confirm([("#okc-ride", "%016x" % 3, NOW)], NOW, {"#okc-ride": "compound"})
    sources = {r["name"]: r["source"] for r in store.channel_rows(NOW, 1)["names"]}
    assert sources["#zymurgy"] == "dictionary" and sources["#okc-ride"] == "compound"
    service.search._state.update(length=6, index=5)
    service.search._publish()
    service.write_runtime()
    s = runtime(openhop)["channels"]["search"]
    assert (s["length"], s["done"], s["total"]) == (6, 5, 36 ** 6)


# ---------------------------------------------------------------------- the table script

def test_make_channel_table_check_verifies_the_dictionary_on_its_own(tmp_path):
    script = ROOT / "scripts" / "make_channel_table.py"
    words = tmp_path / "words.txt.gz"
    shutil.copy(N.DATA_DIR / C.WORDS_FILE, words)
    empty = tmp_path / "nodict"
    empty.mkdir()
    base = [sys.executable, str(script), "--check", "--words", str(words),
            "--dict-dir", str(empty)]  # as in CI: no /usr/share/dict
    ok = subprocess.run(base, capture_output=True, text=True)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "words.txt.gz is sound" in ok.stdout and "tokens.txt is sound" in ok.stdout

    text = gzip.decompress(words.read_bytes()).decode("ascii")
    lines = text.split("\n")
    first_word = next(i for i, line in enumerate(lines) if i > 1 and not line.startswith("="))

    def broken(new_lines):
        words.write_bytes(gzip.compress("\n".join(new_lines).encode("ascii"), mtime=0))
        out = subprocess.run(base, capture_output=True, text=True)
        assert out.returncode == 1, out.stdout
        return out.stdout

    other = next(line for line in lines[first_word + 2:] if line.startswith("="))
    misfiled = lines[:first_word] + [lines[lines.index(other) + 1]] + lines[first_word + 1:]
    out = broken(misfiled)
    assert "not under its hash byte" in out or "out of order" in out
    assert "not a valid dictionary word" in broken(
        lines[:first_word] + ["b@d"] + lines[first_word + 1:])
    on_list = [lines[0], "=%02x" % hash_of("#public"), "public", ""]
    header = json.loads(lines[0])
    header["count"] = 1
    on_list[0] = json.dumps(header, sort_keys=True)
    assert "is in channel_names.txt" in broken(on_list)
    assert "header says" in broken(lines[:first_word] + lines[first_word + 1:])
    assert "bad header" in broken(["{}"] + lines[1:])
    words.write_bytes(b"not gzip")
    out = subprocess.run(base, capture_output=True, text=True)
    assert out.returncode == 1 and "not gzip'd ASCII" in out.stdout

    tokens = tmp_path / "tokens.txt"
    tokens.write_text("[places]\nOK\n[pieces]\n")
    shutil.copy(N.DATA_DIR / C.WORDS_FILE, words)
    out = subprocess.run(base + ["--tokens", str(tokens)], capture_output=True, text=True)
    assert out.returncode == 1 and "not a valid token" in out.stdout
    assert "no [states] tokens" in out.stdout and "no [pieces] tokens" in out.stdout


@pytest.mark.skipif(not os.path.isfile("/usr/share/dict/web2"),
                    reason="needs the dictionary sources (macOS, the BSDs)")
def test_make_channel_table_rebuilds_the_same_dictionary(tmp_path):
    script = ROOT / "scripts" / "make_channel_table.py"
    words = tmp_path / "words.txt.gz"
    out = subprocess.run([sys.executable, str(script), "--table", str(tmp_path / "t.json"),
                          "--words", str(words)], capture_output=True, text=True)
    assert out.returncode == 0, out.stdout + out.stderr
    # Compare the content, not the gzip bytes: zlib builds differ between Pythons.
    assert gzip.decompress(words.read_bytes()) == \
        gzip.decompress((N.DATA_DIR / C.WORDS_FILE).read_bytes())
