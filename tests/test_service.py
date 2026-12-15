import asyncio
import json
import logging
import os
import socket
import time

import pytest

from meshlens import constants as C
from meshlens.manager import PluginManager, manager_socket
from meshlens.service import Service
from meshlens.token import TokenStore

NOW = 1_797_030_900.0
DAY = 86400.0
TOKEN = "a1b2c3d4" * 8  # openHop's shape: 64 hex chars
TOKEN_ID = 7


class Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


def cmd_id(offset_s: float = 0, suffix: str = "abc") -> str:
    return "c-%013d-%s" % (int((NOW + offset_s) * 1000), suffix)


def make(openhop, *, clock=None, mono=None, **kw) -> Service:
    kw.setdefault("manager", PluginManager(openhop.socket_path))
    return Service(openhop.data, clock=clock or Clock(NOW), monotonic=mono or Clock(1000.0),
                   **kw)


def write_config(openhop, **config) -> None:
    (openhop.data / "config.json").write_text(json.dumps(config))


def runtime(openhop) -> dict:
    return json.loads((openhop.data / "runtime.json").read_text())


def pk(prefix: str, fill: str) -> str:
    return (prefix + fill * 64)[:64]


def advert(pubkey, ctype="Repeater", *, ago=3600.0, lat=None, lon=None, name="node",
           first_ago=None):
    return {"pubkey": pubkey, "node_name": name, "is_repeater": ctype == "Repeater",
            "contact_type": ctype, "latitude": lat, "longitude": lon,
            "first_seen": NOW - (first_ago if first_ago is not None else ago),
            "last_seen": NOW - ago, "rssi": -90, "snr": 5.0, "advert_count": 3,
            "route_type": 1, "zero_hop": False}


def closed_port_url() -> str:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return "http://127.0.0.1:%d" % port


async def connected(openhop, openhop_http, **kw) -> Service:
    """A service whose config points at the fake openHop and that holds a stored token."""
    write_config(openhop, openhop_url=openhop_http.url, **kw.pop("config", {}))
    TokenStore(openhop.data).save(TOKEN, TOKEN_ID)
    service = make(openhop, **kw)
    await service.reload_config()
    return service


async def run_cmd(service, action, args=None, suffix="abc", **extra):
    cmd = {"id": cmd_id(suffix=suffix), "action": action, **extra}
    if args is not None:
        cmd["args"] = args
    return await service.handle_command(cmd)


# ---------------------------------------------------------------------- config

async def test_defaults_without_config(openhop):
    service = make(openhop)
    await service.reload_config()
    assert service.openhop_url == C.DEFAULT_OPENHOP_URL
    assert service.poll_minutes == C.POLL_MINUTES_DEFAULT
    assert (service.map_tiles, service.companion_trails) == (False, False)
    assert service.problems == []
    rt = runtime(openhop)
    assert rt["connection"] == {"state": "disconnected", "token_id": None, "error": None,
                                "last_poll": None, "next_poll": None,
                                "token_in_config": False}
    assert rt["settings"] == {"map_tiles": False, "companion_trails": False}


@pytest.mark.parametrize("config, problem", [
    ({"openhop_url": "http://example.com:8000"}, "openhop_url"),
    ({"openhop_url": "https://127.0.0.1:8000"}, "openhop_url"),
    ({"openhop_url": "http://127.0.0.1:8000/api"}, "openhop_url"),
    ({"openhop_url": "http://user@127.0.0.1:8000"}, "openhop_url"),
    ({"openhop_url": "http://127.0.0.1"}, "openhop_url"),
    ({"openhop_url": 8000}, "openhop_url"),
    ({"poll_minutes": 0}, "poll_minutes"),
    ({"poll_minutes": 61}, "poll_minutes"),
    ({"poll_minutes": 5.5}, "poll_minutes"),
    ({"poll_minutes": True}, "poll_minutes"),
    ({"map_tiles": "yes"}, "map_tiles"),
    ({"map_tiles": 1}, "map_tiles"),
    ({"companion_trails": None}, "companion_trails"),
])
async def test_bad_config_values_fall_back_with_a_problem(openhop, config, problem):
    write_config(openhop, **config)
    service = make(openhop)
    await service.reload_config()
    assert service.openhop_url == C.DEFAULT_OPENHOP_URL
    assert service.poll_minutes == C.POLL_MINUTES_DEFAULT
    assert (service.map_tiles, service.companion_trails) == (False, False)
    found = [p for p in service.problems if p.startswith(problem)]
    assert found
    value = next(iter(config.values()))
    if isinstance(value, str) and "127.0.0.1" not in value:
        assert value not in found[0]  # a rejected value is never echoed


async def test_good_config_is_applied(openhop):
    write_config(openhop, schema_version=1, openhop_url="http://LOCALHOST:8123/",
                 poll_minutes=60, map_tiles=True, companion_trails=True,
                 greeting="ignored now", extra="kept and ignored")
    service = make(openhop)
    await service.reload_config()
    assert service.problems == []
    assert (service.openhop_url, service.poll_minutes) == ("http://localhost:8123", 60)
    assert runtime(openhop)["settings"] == {"map_tiles": True, "companion_trails": True}


async def test_invalid_json_is_a_problem(openhop):
    (openhop.data / "config.json").write_text("{nope")
    service = make(openhop)
    await service.reload_config()
    assert service.openhop_url == C.DEFAULT_OPENHOP_URL
    assert any("not valid JSON" in p for p in service.problems)


async def test_token_in_config_is_reported(openhop):
    service = make(openhop)
    write_config(openhop, poll_minutes=5, openhop_api={"token": TOKEN, "token_id": 1})
    await service.reload_config()
    assert runtime(openhop)["connection"]["token_in_config"] is True

    write_config(openhop, poll_minutes=5, note="short-not-a-token")
    await service.reload_config()
    assert runtime(openhop)["connection"]["token_in_config"] is False

    (openhop.data / "config.json").write_text('{"x": "%s", broken' % TOKEN)
    await service.reload_config()
    assert service.token_in_config is True  # even when the file is not valid JSON


# ---------------------------------------------------------------------- mailbox

async def test_ping_through_the_config_file(openhop):
    cid = cmd_id()
    write_config(openhop, _cmd={"id": cid, "action": "ping", "args": {}})
    service = make(openhop)
    await service.reload_config()
    assert runtime(openhop)["mailbox"]["results"][cid] == {
        "ok": True, "result": {"pong": True, "pings": 1}}


async def test_cmd_without_a_valid_id_is_a_problem(openhop):
    write_config(openhop, _cmd={"id": "nope", "action": "ping"})
    service = make(openhop)
    await service.reload_config()
    assert any(p.startswith("_cmd ignored") for p in service.problems)
    assert service.results == {}


async def test_each_id_runs_once_and_survives_a_restart(openhop):
    cmd = {"id": cmd_id(), "action": "ping"}
    first = make(openhop)
    assert (await first.handle_command(cmd))["ok"] is True
    assert await first.handle_command(cmd) is None  # same service: replay
    assert first.pings == 1

    second = make(openhop)  # a restart: a new Service on the same directory
    assert await second.handle_command(cmd) is None
    assert second.pings == 0
    assert second.results[cmd["id"]]["ok"] is True
    assert (await second.handle_command({"id": cmd_id(suffix="def"), "action": "ping"}))["ok"]


async def test_expired_and_future_ids_are_recorded_as_expired(openhop):
    service = make(openhop)
    for offset in (-C.CMD_MAX_AGE_S - 1, C.CMD_MAX_FUTURE_S + 1):
        cmd = {"id": cmd_id(offset), "action": "ping"}
        assert await service.handle_command(cmd) == {"ok": False, "error": "expired"}
    assert service.pings == 0
    for offset in (-C.CMD_MAX_AGE_S + 1, C.CMD_MAX_FUTURE_S - 1):
        assert (await service.handle_command({"id": cmd_id(offset, "in"), "action": "ping"}))["ok"]


@pytest.mark.parametrize("cmd, error", [
    ({"action": "ping", "args": {"loud": True}}, "unknown args: loud"),
    ({"action": "ping", "args": [1]}, "args must be an object"),
    ({"action": "ping", "colour": "red"}, "unknown keys: colour"),
    ({"action": "reboot"}, "unknown action"),
    ({"action": None}, "unknown action"),
    ({"action": "connect", "args": {"token": TOKEN, "token_id": 1, "x": 1}}, "unknown args: x"),
    ({"action": "disconnect", "args": {"all": True}}, "unknown args: all"),
    ({"action": "refresh", "args": {"force": True}}, "unknown args: force"),
    ({"action": "nodes", "args": {"order": "name"}}, "unknown args: order"),
    ({"action": "trail", "args": {"pubkey": "a" * 64, "n": 1}}, "unknown args: n"),
])
async def test_strict_command_schema(openhop, cmd, error):
    service = make(openhop)
    assert await service.handle_command({"id": cmd_id(), **cmd}) == {"ok": False, "error": error}
    assert service.pings == 0
    assert not (openhop.data / C.TOKEN_FILE).exists()


async def test_mailbox_keeps_the_last_200_ids_and_50_results(openhop):
    service = make(openhop)
    for n in range(C.MAILBOX_PROCESSED_KEPT + 5):
        await service.handle_command({"id": cmd_id(suffix="x%d" % n), "action": "ping"})
    saved = json.loads((openhop.data / "mailbox.json").read_text())
    assert len(saved["processed"]) == C.MAILBOX_PROCESSED_KEPT
    assert len(saved["results"]) == C.MAILBOX_RESULTS_KEPT
    assert saved["processed"][-1] == cmd_id(suffix="x%d" % (C.MAILBOX_PROCESSED_KEPT + 4))


# ---------------------------------------------------------------------- connect / disconnect

async def test_connect_tests_the_token_then_stores_it(openhop, openhop_http):
    write_config(openhop, openhop_url=openhop_http.url)
    service = make(openhop)
    await service.reload_config()
    result = await run_cmd(service, "connect", {"token": TOKEN, "token_id": TOKEN_ID})
    assert result == {"ok": True, "result": {"connected": True, "token_id": TOKEN_ID}}
    assert openhop_http.paths() == ["/api/stats"]
    headers = openhop_http.requests[0]["headers"]
    assert headers["x-api-key"] == TOKEN
    assert "authorization" not in headers
    record = TokenStore(openhop.data).load()
    assert (record["token"], record["token_id"]) == (TOKEN, TOKEN_ID)
    assert runtime(openhop)["connection"]["state"] == "connected"
    assert service._poll_requested  # an immediate poll follows

    await service.poll()
    assert set(openhop_http.paths()[1:]) == {"/api/adverts_by_contact_type",
                                             "/api/filtered_packets", "/api/neighbor_scopes"}
    assert all(r["headers"]["x-api-key"] == TOKEN for r in openhop_http.requests)


@pytest.mark.parametrize("args, error", [
    ({"token": "short", "token_id": 1}, "token must be"),
    ({"token": TOKEN + "!", "token_id": 1}, "token must be"),
    ({"token": 12345, "token_id": 1}, "token must be"),
    ({"token_id": 1}, "token must be"),
    ({"token": TOKEN, "token_id": 0}, "token_id must be"),
    ({"token": TOKEN, "token_id": True}, "token_id must be"),
    ({"token": TOKEN, "token_id": "7"}, "token_id must be"),
    ({"token": TOKEN}, "token_id must be"),
])
async def test_connect_rejects_bad_args_without_calling_openhop(openhop, openhop_http, args,
                                                                error):
    write_config(openhop, openhop_url=openhop_http.url)
    service = make(openhop)
    await service.reload_config()
    result = await run_cmd(service, "connect", args)
    assert result["ok"] is False and result["error"].startswith(error)
    assert openhop_http.requests == []
    assert not (openhop.data / C.TOKEN_FILE).exists()


async def test_connect_failing_stores_nothing(openhop, openhop_http):
    write_config(openhop, openhop_url=openhop_http.url)
    service = make(openhop)
    await service.reload_config()
    openhop_http.status = 401
    result = await run_cmd(service, "connect", {"token": TOKEN, "token_id": 1}, suffix="a")
    assert result == {"ok": False, "error": "openHop rejected the token (HTTP 401)"}
    assert not (openhop.data / C.TOKEN_FILE).exists()

    write_config(openhop, openhop_url=closed_port_url())
    await service.reload_config()
    result = await run_cmd(service, "connect", {"token": TOKEN, "token_id": 1}, suffix="b")
    assert result == {"ok": False, "error": "could not reach openHop: connection failed"}
    assert not (openhop.data / C.TOKEN_FILE).exists()
    assert runtime(openhop)["connection"]["state"] == "disconnected"
    assert not service._poll_requested


async def test_disconnect_deletes_the_token_and_stops_polling(openhop, openhop_http):
    service = await connected(openhop, openhop_http)
    await service.poll()
    assert runtime(openhop)["connection"]["state"] == "connected"
    result = await run_cmd(service, "disconnect")
    assert result == {"ok": True, "result": {"disconnected": True}}
    assert not (openhop.data / C.TOKEN_FILE).exists()
    conn = runtime(openhop)["connection"]
    assert (conn["state"], conn["token_id"], conn["next_poll"]) == ("disconnected", None, None)
    before = len(openhop_http.requests)
    await service.poll()
    assert len(openhop_http.requests) == before
    assert service._next_due is None


async def test_a_poll_in_flight_does_not_undo_a_disconnect(openhop, openhop_http):
    service = await connected(openhop, openhop_http)
    openhop_http.hang["/api/adverts_by_contact_type"] = 10
    openhop_http.status = 401
    task = asyncio.create_task(service.poll())
    while not openhop_http.requests:
        await asyncio.sleep(0.01)
    assert (await run_cmd(service, "disconnect"))["ok"]
    openhop_http.release.set()
    await asyncio.wait_for(task, 5)
    assert service.connection["state"] == "disconnected"  # not "rejected"
    assert service._next_due is None


async def test_a_stored_token_is_picked_up_at_start(openhop, openhop_http):
    TokenStore(openhop.data).save(TOKEN, TOKEN_ID)
    service = make(openhop)
    assert service.connection["state"] == "connected"
    assert service.connection["token_id"] == TOKEN_ID
    assert service._poll_requested


async def test_an_unsafe_token_file_is_a_problem_and_not_used(openhop):
    TokenStore(openhop.data).save(TOKEN, TOKEN_ID)
    os.chmod(openhop.data / C.TOKEN_FILE, 0o644)
    service = make(openhop)
    assert service.connection["state"] == "disconnected"
    assert any("0600" in p for p in service.problems)
    service.write_runtime()
    assert any("0600" in p for p in runtime(openhop)["problems"])


# ---------------------------------------------------------------------- polling

async def test_polling_fills_runtime(openhop, openhop_http):
    rep_a, rep_b = pk("ab", "1"), pk("ab", "2")
    openhop_http.adverts = {
        "Repeater": [advert(rep_a, lat=52.1, lon=4.3, name="Alpha"),
                     advert(rep_b, ago=10 * DAY, name="Bravo")],
        "Chat Node": [advert(pk("cc", "3"), "Chat Node", lat=52.0, lon=4.0)],
        "Room Server": [advert(pk("dd", "4"), "Room Server")],
        "Sensor": [advert(pk("ee", "5"), "Sensor", lat=0, lon=0),
                   {"pubkey": "not hex"}, "not a row"],
    }
    service = await connected(openhop, openhop_http)
    await service.poll()
    queries = sorted((r["query"]["contact_type"][0], r["query"]["hours"][0])
                     for r in openhop_http.requests
                     if r["path"] == "/api/adverts_by_contact_type")
    assert queries == sorted((t, str(C.POLL_HOURS)) for t in C.CONTACT_TYPES)

    rt = runtime(openhop)
    assert rt["connection"] == {"state": "connected", "token_id": TOKEN_ID, "error": None,
                                "last_poll": NOW, "next_poll": NOW + 300,
                                "token_in_config": False}
    assert rt["summary"]["nodes_total"] == 5
    assert rt["summary"]["by_type"] == {"Repeater": 2, "Chat Node": 1, "Room Server": 1,
                                        "Sensor": 1}
    assert rt["summary"]["with_position"] == 2
    groups = rt["collisions"]["1"]
    assert [g["prefix"] for g in groups] == ["ab"]
    assert {n["pubkey"]: n["active"] for n in groups[0]["nodes"]} == {rep_a: True,
                                                                      rep_b: False}
    assert rt["collisions"]["2"] == rt["collisions"]["3"] == []
    assert sorted(n["name"] for n in rt["map"]["nodes"]) == ["Alpha", "node"]
    assert rt["census"]["days"] == [{"day": time.strftime("%Y-%m-%d", time.localtime(NOW)),
                                     "Repeater": 1, "Chat Node": 1, "Room Server": 1,
                                     "Sensor": 1}]


async def test_a_401_sets_rejected_and_keeps_the_token(openhop, openhop_http):
    service = await connected(openhop, openhop_http)
    openhop_http.status = 401
    await service.poll()
    conn = runtime(openhop)["connection"]
    assert conn["state"] == "rejected"
    assert conn["error"] == "openHop rejected the token (HTTP 401)"
    assert conn["token_id"] == TOKEN_ID and conn["last_poll"] is None
    assert conn["next_poll"] == NOW + 300
    assert (openhop.data / C.TOKEN_FILE).exists()  # Reconnect replaces it


async def test_unreachable_backs_off_from_60_s_capped_at_the_interval(openhop, openhop_http):
    service = await connected(openhop, openhop_http, config={"poll_minutes": 3})
    write_config(openhop, openhop_url=closed_port_url(), poll_minutes=3)
    await service.reload_config()
    delays = []
    for _ in range(4):
        await service.poll()
        delays.append(service.connection["next_poll"] - NOW)
    assert delays == [60, 120, 180, 180]
    assert service.connection["state"] == "unreachable"
    assert service.connection["error"] == "connection failed"

    write_config(openhop, openhop_url=openhop_http.url, poll_minutes=3)
    await service.reload_config()
    await service.poll()
    assert service.connection["state"] == "connected"
    assert service.connection["error"] is None
    assert service.connection["next_poll"] == NOW + 180

    write_config(openhop, openhop_url=closed_port_url(), poll_minutes=3)
    await service.reload_config()
    await service.poll()
    assert service.connection["next_poll"] == NOW + 60  # the backoff starts over


async def test_refresh_is_rate_limited(openhop, openhop_http):
    write_config(openhop, openhop_url=openhop_http.url)
    service = make(openhop)
    await service.reload_config()
    assert await run_cmd(service, "refresh", suffix="a") == {"ok": False,
                                                             "error": "not connected"}
    mono = Clock(1000.0)
    service = await connected(openhop, openhop_http, mono=mono)
    await service.poll()
    service._poll_requested = False
    assert await run_cmd(service, "refresh", suffix="b") == {
        "ok": True, "result": {"polled": False, "reason": "too soon"}}
    assert not service._poll_requested
    mono.t += C.REFRESH_MIN_S
    assert await run_cmd(service, "refresh", suffix="c") == {"ok": True,
                                                             "result": {"polled": True}}
    assert service._poll_requested


async def test_census_is_taken_once_per_day(openhop, openhop_http):
    clock = Clock(NOW)
    openhop_http.adverts = {"Repeater": [advert(pk("a1", "1")), advert(pk("a2", "2")),
                                         advert(pk("a3", "3"), ago=2 * DAY)]}
    service = await connected(openhop, openhop_http, clock=clock)
    await service.poll()
    openhop_http.adverts["Repeater"].append(advert(pk("a4", "4")))
    await service.poll()  # same day: the first snapshot stands
    days = runtime(openhop)["census"]["days"]
    assert [d["Repeater"] for d in days] == [2]

    clock.t += DAY
    await service.poll()
    days = runtime(openhop)["census"]["days"]
    assert len(days) == 2 and days[0]["day"] < days[1]["day"]
    assert days[1]["Repeater"] == 0  # nothing was heard in the trailing 24 h of day two


async def test_heartbeat_continues_while_openhop_hangs(openhop, openhop_http, monkeypatch):
    monkeypatch.setattr(C, "RUNTIME_HEARTBEAT_S", 0.05)
    openhop_http.hang["/api/adverts_by_contact_type"] = 30
    write_config(openhop, openhop_url=openhop_http.url)
    TokenStore(openhop.data).save(TOKEN, TOKEN_ID)
    service = Service(openhop.data, manager=PluginManager(openhop.socket_path))
    task = asyncio.create_task(service.run())
    rt_path = openhop.data / "runtime.json"
    seen = set()
    deadline = time.monotonic() + 3
    while len(seen) < 4 and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        if rt_path.exists():
            seen.add(json.loads(rt_path.read_text())["updated_at"])
    assert len(seen) >= 4, "runtime.json stopped being rewritten"
    assert "/api/adverts_by_contact_type" in openhop_http.paths()  # the poll is hanging
    started = time.monotonic()
    service.stop()
    await asyncio.wait_for(task, 2)  # stop() does not wait for the blocked openHop call
    assert time.monotonic() - started < 1
    openhop_http.release.set()  # frees the blocked thread so the test loop can close


# ---------------------------------------------------------------------- nodes / trail

@pytest.mark.parametrize("args, error", [
    ({"view": "bogus"}, "unknown view"),
    ({"view": 1}, "unknown view"),
    ({"type": "Robot"}, "unknown type"),
    ({"offset": "1"}, "offset must be an integer"),
    ({"limit": True}, "limit must be an integer"),
    ({"limit": 2.5}, "limit must be an integer"),
])
async def test_nodes_args_are_validated(openhop, args, error):
    service = make(openhop)
    assert await run_cmd(service, "nodes", args) == {"ok": False, "error": error}


async def test_nodes_and_trail(openhop, openhop_http):
    rep = pk("ab", "1")
    openhop_http.adverts = {"Repeater": [advert(rep, lat=52.1, lon=4.3)],
                            "Chat Node": [advert(pk("cc", "2"), "Chat Node")]}
    clock = Clock(NOW)
    service = await connected(openhop, openhop_http, clock=clock)
    await service.poll()
    openhop_http.adverts["Repeater"] = [advert(rep, lat=52.2, lon=4.3)]
    clock.t += 600
    await service.poll()

    result = await run_cmd(service, "nodes", {"view": "all", "type": "Repeater",
                                              "offset": 0, "limit": 500}, suffix="a")
    page = result["result"]
    assert (page["total"], page["offset"], page["limit"]) == (1, 0, C.PAGE_LIMIT_MAX)
    assert set(page["nodes"][0]) == {"pubkey", "name", "type", "lat", "lon", "first_seen",
                                     "first_seen_ours", "last_seen", "advert_count"}
    assert (await run_cmd(service, "nodes", {}, suffix="b"))["result"]["total"] == 2

    trail = (await run_cmd(service, "trail", {"pubkey": rep.upper()}, suffix="c"))["result"]
    assert trail["pubkey"] == rep
    assert [p["lat"] for p in trail["points"]] == [52.1, 52.2]
    empty = (await run_cmd(service, "trail", {"pubkey": pk("ff", "9")}, suffix="d"))
    assert empty == {"ok": True, "result": {"pubkey": pk("ff", "9"), "points": []}}


@pytest.mark.parametrize("args", [{}, {"pubkey": "ab"}, {"pubkey": "g" * 64},
                                  {"pubkey": 5}, {"pubkey": "a" * 65}])
async def test_trail_args_are_validated(openhop, args):
    service = make(openhop)
    assert await run_cmd(service, "trail", args) == {
        "ok": False, "error": "pubkey must be 64 hex characters"}


async def test_large_results_are_truncated_and_marked(openhop, openhop_http, monkeypatch):
    openhop_http.adverts = {"Repeater": [advert(pk("%02x" % i, "1"), name="n" * 32)
                                         for i in range(50)]}
    service = await connected(openhop, openhop_http)
    await service.poll()
    monkeypatch.setattr(C, "RESULT_MAX_BYTES", 4096)
    result = await run_cmd(service, "nodes", {"limit": 200})
    assert result["ok"] and result["result"]["truncated"] is True
    assert 0 < len(result["result"]["nodes"]) < 50
    assert result["result"]["total"] == 50
    assert len(json.dumps(result).encode()) <= 4096


# ---------------------------------------------------------------------- the token never leaks

async def test_the_token_never_reaches_runtime_results_or_logs(openhop, openhop_http, caplog):
    caplog.set_level(logging.DEBUG)
    openhop_http.adverts = {"Repeater": [advert(pk("ab", "1"), lat=1.0, lon=1.0)]}
    write_config(openhop, openhop_url=openhop_http.url)
    mono = Clock(1000.0)
    service = make(openhop, mono=mono)
    await service.reload_config()
    commands = [("connect", {"token": TOKEN[:-1] + "!", "token_id": 1}),  # bad args
                ("connect", {"token": TOKEN, "token_id": TOKEN_ID}),
                ("refresh", {}), ("nodes", {}), ("trail", {"pubkey": pk("ab", "1")})]
    for n, (action, args) in enumerate(commands):
        await run_cmd(service, action, args, suffix="a%d" % n)
        await service.poll()
        mono.t += C.REFRESH_MIN_S
    openhop_http.status = 401
    await service.poll()
    await run_cmd(service, "connect", {"token": TOKEN, "token_id": 9}, suffix="b1")
    openhop_http.status = 500
    await service.poll()
    await run_cmd(service, "connect", {"token": TOKEN, "token_id": 9}, suffix="b2")
    write_config(openhop, openhop_url=closed_port_url(), note=TOKEN)
    await service.reload_config()
    await service.poll()
    await run_cmd(service, "disconnect", {}, suffix="c1")

    assert len(service.results) == len(commands) + 3
    for result in service.results.values():
        assert TOKEN not in json.dumps(result)
    for name in os.listdir(openhop.data):
        if name not in ("config.json", C.TOKEN_FILE):  # incl. runtime, mailbox and the db
            assert TOKEN.encode() not in (openhop.data / name).read_bytes(), name
    assert runtime(openhop)["connection"]["token_in_config"] is True
    assert TOKEN not in caplog.text
    assert any("rejected" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------- plugin manager

async def test_manager_state_is_lowercased(openhop):
    service = make(openhop)
    await service._check_manager()
    info = service.runtime_payload()["manager"]
    assert (info["reachable"], info["error"], info["state"]) == (True, None, "running")
    assert info["checked_at"] == NOW
    assert openhop.requests[-1]["op"] == "status"
    assert openhop.requests[-1]["plugin_id"] == C.PLUGIN_ID


async def test_manager_errors_are_short_and_have_no_paths(openhop):
    openhop.fail["status"] = ("boom at /srv/secret/venv", 500)
    service = make(openhop)
    await service._check_manager()
    info = service.manager_info
    assert info["reachable"] is False and "/" not in info["error"]

    openhop.stop()  # nobody listening any more
    await service._check_manager()
    assert service.manager_info["reachable"] is False
    assert "/" not in service.manager_info["error"]


def test_manager_socket_follows_openhops_layout(openhop, monkeypatch):
    monkeypatch.delenv("OPENHOP_PLUGIN_SOCKET", raising=False)
    assert manager_socket(openhop.data) == openhop.socket_path
    monkeypatch.setenv("OPENHOP_PLUGIN_SOCKET", "/somewhere/else.sock")
    assert str(manager_socket(openhop.data)) == "/somewhere/else.sock"


async def test_heartbeat_continues_while_the_manager_hangs(openhop, monkeypatch):
    monkeypatch.setattr(C, "RUNTIME_HEARTBEAT_S", 0.05)
    openhop.delay["status"] = 30  # the manager never answers
    service = Service(openhop.data, manager=PluginManager(openhop.socket_path))
    task = asyncio.create_task(service.run())
    rt_path = openhop.data / "runtime.json"
    seen = set()
    deadline = time.monotonic() + 3
    while len(seen) < 4 and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        if rt_path.exists():
            seen.add(json.loads(rt_path.read_text())["updated_at"])
    assert len(seen) >= 4, "runtime.json stopped being rewritten"
    started = time.monotonic()
    service.stop()
    await asyncio.wait_for(task, 2)  # stop() does not wait for the blocked manager call
    assert time.monotonic() - started < 1
    openhop.stop()  # frees the blocked manager thread so the test loop can close


async def test_mailbox_results_are_trimmed_by_size_and_age(tmp_path, monkeypatch):
    """runtime.json is rewritten every heartbeat, so results stay small and short-lived."""
    from meshlens import service as svc_mod
    now = [1_800_000_000.0]
    svc = svc_mod.Service(tmp_path, clock=lambda: now[0])
    big = {"ok": True, "result": {"blob": "x" * 200_000}}
    for i in range(5):
        cid = "c-%d-big%d" % (int(now[0] * 1000), i)
        svc.results[cid] = big
        svc._result_at[cid] = now[0]
    svc._trim_results(now[0])
    import json
    assert len(json.dumps(svc.results)) <= C.MAILBOX_RESULTS_MAX_BYTES
    assert len(svc.results) == 2                      # 2 x 200 KB fit in 512 KB, 3 do not
    now[0] += C.MAILBOX_RESULT_TTL_S + 1
    svc._trim_results(now[0])
    assert svc.results == {}
