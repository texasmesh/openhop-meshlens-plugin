"""The service: reads config.json, answers its `_cmd` mailbox, polls openHop, writes runtime.json.

Five loops share one asyncio event loop: the config poll, the heartbeat, the plugin manager
check, the openHop poller and the name finders: the short-name search (Revision 5, N4) and
the dictionary and compound sweep (Revision 6, N10-N11), which take turns. Everything that
can block (the manager socket, openHop's HTTP API, the SQLite store, a search slice) runs
in a thread, so nothing can delay the heartbeat. See
docs/DESIGN.md (Revision 1) and docs/CONTRACT.md for every file shape.

The openHop API token is administrator-equivalent (R2, R4). It is read from the token file
only when a request needs it, is never kept on the service, and never reaches runtime.json,
mailbox.json, a `_cmd` result, a problem or a log line.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import __version__
from . import analytics
from . import constants as C
from .manager import ManagerError, PluginManager, manager_socket
from .mesh import MeshPoller, canonical_region, valid_channel_name
from . import names as N
from .names import NameSearch, pause_after
from .openhop import OpenHopAuthError, OpenHopClient, OpenHopError, check_openhop_url
from .store import Store
from .token import (
    TokenStore,
    TokenStoreError,
    token_like_in,
    validate_token,
    validate_token_id,
)

logger = logging.getLogger(__name__)

_CMD_KEYS = {"id", "action", "args"}
_COMPANION_TRAIL_TYPES = ("Chat Node", "Sensor")
_NODES_DEFAULTS = {"view": "all", "type": "all", "offset": 0, "limit": 50,
                   "sort": None, "dir": None}
_ACTION_ARGS = {"ping": (), "connect": ("token", "token_id"), "disconnect": (),
                "refresh": (), "nodes": tuple(_NODES_DEFAULTS), "trail": ("pubkey",),
                "add_name": ("name",), "remove_name": ("name",), "hide": ("name", "hash"),
                "reveal": ("name", "hash"), "add_region": ("name",),
                "remove_region": ("name",)}
_HASH_RE = re.compile(r"[0-9a-f]{2}")  # use fullmatch
_CHANNEL_NAME_ERROR = "name must be # and 1-31 of A-Z, a-z, 0-9, _ or -"
_REGION_NAME_ERROR = "name must be 1-30 of a-z, 0-9, _ or -, with an optional leading #"
_ERROR_MAX = 120


def _empty_views() -> dict[str, Any]:
    return {
        "summary": analytics.summary([], 0.0),
        "census": {"days": []},
        "collisions": {"1": [], "2": [], "3": []},
        "map": {"nodes": []},
        "channels": [],
        "regions": analytics.regions_view(
            {"days": [], "last_seen": {}, "scoped": [], "sampled_7d": 0, "unmatched_7d": 0},
            0.0),
    }


class Service:
    def __init__(self, data_dir: Path | str, *, manager: PluginManager | None = None,
                 clock: Callable[[], float] = time.time,
                 monotonic: Callable[[], float] = time.monotonic):
        self.data_dir = Path(data_dir)
        self.manager = manager or PluginManager(manager_socket(self.data_dir))
        self._clock = clock
        self._mono = monotonic  # scheduling only: immune to wall-clock jumps
        # openHop gives the plugin its own id; PLUGIN_ID is the fallback for local runs.
        self._plugin_id = os.environ.get("OPENHOP_PLUGIN_ID") or C.PLUGIN_ID
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()  # the poller: a poll was requested or the schedule moved
        self._raw_config: str | None = None
        self.openhop_url = C.DEFAULT_OPENHOP_URL
        self.poll_minutes = C.POLL_MINUTES_DEFAULT
        self.map_tiles = False
        self.companion_trails = False
        self.channel_tags = False
        self.token_in_config = False
        self._config_problems: list[str] = []
        self.pings = 0
        self.manager_info: dict[str, Any] = {
            "reachable": False, "error": None, "state": None, "checked_at": None}
        self.processed, self.results = self._load_mailbox()
        # When each result was recorded, for MAILBOX_RESULT_TTL_S (loaded ones count from now).
        self._result_at: dict[str, float] = {cid: self._clock() for cid in self.results}

        self.store = Store(self.data_dir / C.STORE_FILE)
        self.mesh = MeshPoller(self.store, clock=self._clock)
        self.store.ensure_builtin_names(self._clock())
        self.search = NameSearch(self.store, self.mesh.search_targets, self.mesh.record_found,
                                 ready=lambda: self.mesh.samples_ready, clock=self._clock)
        self.tokens = TokenStore(self.data_dir)
        self.views = _empty_views()  # replaced whole (never mutated) after each recompute
        self.connection: dict[str, Any] = {
            "state": "disconnected", "token_id": None, "error": None,
            "last_poll": None, "next_poll": None}
        # Bumped by connect and disconnect: a poll in flight across either must not
        # overwrite the new connection state with its (old token's) outcome.
        self._token_gen = 0
        self._poll_requested = False
        self._next_due: float | None = None       # monotonic; None = nothing scheduled
        self._last_poll_mono: float | None = None  # start of the last poll attempt
        self._backoff_s = C.UNREACHABLE_BACKOFF_S
        record = self.tokens.load()
        if record is not None:
            # Provisional until the first poll (run() polls at once) says otherwise.
            self.connection.update(state="connected", token_id=record["token_id"])
            self._poll_requested = True

    @property
    def problems(self) -> list[str]:
        problems = list(self._config_problems)
        if self.tokens.problem:
            problems.append(self.tokens.problem)
        return problems

    def _interval_s(self) -> float:
        return self.poll_minutes * 60.0

    # ---------------------------------------------------------------- run / stop

    async def run(self) -> None:
        """Run until stop(). Writes runtime.json once more on the way out."""
        await self.reload_config()
        loops = [asyncio.create_task(coro) for coro in
                 (self._config_loop(), self._heartbeat_loop(), self._manager_loop(),
                  self._poll_loop(), self._search_loop())]
        await self._stop.wait()
        for task in loops:
            task.cancel()
        # A manager or openHop call still blocked in its thread is abandoned, not awaited:
        # the process exits right after (see main.py).
        await asyncio.gather(*loops, return_exceptions=True)
        try:
            await asyncio.to_thread(self.search.save)  # keep the search's progress
        except Exception:
            logger.exception("could not save the short-name search progress")
        self.write_runtime()

    def stop(self) -> None:
        """Ask run() to finish. Call it from the event loop (a signal handler does)."""
        self._stop.set()
        self._wake.set()

    async def _sleep(self, seconds: float) -> None:
        """Sleep, but wake at once on stop()."""
        try:
            await asyncio.wait_for(self._stop.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    async def _config_loop(self) -> None:
        while not self._stop.is_set():
            await self._sleep(C.CONFIG_POLL_S)
            await self.reload_config()

    async def _heartbeat_loop(self) -> None:
        """runtime.json is rewritten every few seconds: the UI reads its age as "alive"."""
        while not self._stop.is_set():
            self.write_runtime()
            await self._sleep(C.RUNTIME_HEARTBEAT_S)

    async def _search_loop(self) -> None:
        """N4/N8: one slice (<= SEARCH_SLICE_S) in a thread, then a sleep of three times as
        long, so the name finders together use at most SEARCH_DUTY of one core. The search
        and the dictionary and compound sweep take turns, a slice each. Idle (neither has
        anything to do): check again every SEARCH_IDLE_S."""
        jobs = (("short-name search", self.search.run_slice),
                ("dictionary and compound sweep", self.mesh.sweep.run_slice))
        turn = 0
        while not self._stop.is_set():
            worked = False
            for k in range(len(jobs)):
                label, job = jobs[(turn + k) % len(jobs)]
                start = time.perf_counter()
                try:
                    worked = await asyncio.to_thread(job)
                except Exception:
                    logger.exception("%s slice failed", label)
                    worked = False
                if worked:
                    turn = (turn + k + 1) % len(jobs)
                    await self._sleep(pause_after(time.perf_counter() - start))
                    break
            if not worked:
                await self._sleep(C.SEARCH_IDLE_S)

    async def _manager_loop(self) -> None:
        """Ask openHop's plugin manager for our own status, every MANAGER_CHECK_S."""
        while not self._stop.is_set():
            await self._check_manager()
            await self._sleep(C.MANAGER_CHECK_S)

    async def _check_manager(self) -> None:
        info: dict[str, Any] = {"reachable": False, "error": None, "state": None}
        try:
            # The thread may block for up to the socket timeout; the heartbeat carries on.
            status = await asyncio.to_thread(self.manager.status, self._plugin_id)
            info.update(reachable=True, state=str(status.get("state", "")).lower() or None)
        except ManagerError as exc:
            info["error"] = str(exc)
        except Exception:
            logger.exception("manager check failed")
            info["error"] = "unexpected error talking to the plugin manager"
        info["checked_at"] = self._clock()
        self.manager_info = info
        self.write_runtime()

    # ---------------------------------------------------------------- poller

    async def _poll_loop(self) -> None:
        """Poll when one is requested (start-up, connect, refresh) or due; otherwise wait
        for the schedule, a wake-up or stop()."""
        try:
            await asyncio.to_thread(self._recompute, self._clock())  # views from the store
        except Exception:
            logger.exception("could not read the store")
        self.write_runtime()
        while not self._stop.is_set():
            due = self._next_due is not None and self._mono() >= self._next_due
            if self._poll_requested or due:
                self._poll_requested = False
                await self.poll()
                continue
            timeout = None
            if self._next_due is not None:
                timeout = max(self._next_due - self._mono(), 0.0)
                self.connection["next_poll"] = self._clock() + timeout
            self._wake.clear()  # no await since the checks above, so no wake-up is lost
            try:
                await asyncio.wait_for(self._wake.wait(), timeout)
            except asyncio.TimeoutError:
                pass

    def _request_poll(self) -> None:
        self._poll_requested = True
        self._wake.set()

    async def poll(self) -> None:
        """One poll: fetch, store, recompute, then update the connection state."""
        gen = self._token_gen
        record = self.tokens.load()  # re-read each time: the file is the source of truth
        if record is None:
            self.connection.update(state="disconnected", token_id=None, error=None,
                                   next_poll=None)
            self._next_due = None
            self.write_runtime()
            return
        url, trails, now = self.openhop_url, self.companion_trails, self._clock()
        tags = self.channel_tags
        self._last_poll_mono = self._mono()
        state, error = "connected", None
        try:
            await asyncio.to_thread(self._poll_blocking, url, record["token"], trails, now,
                                    tags)
        except OpenHopAuthError as exc:
            state, error = "rejected", "openHop rejected the token (%s)" % exc
        except OpenHopError as exc:
            state, error = "unreachable", str(exc)[:_ERROR_MAX]
        except Exception:
            logger.exception("poll failed")
            state, error = self.connection["state"], "poll failed (see the plugin log)"
        if gen != self._token_gen:  # connected or disconnected meanwhile: theirs wins
            self.write_runtime()
            return
        if (state, error) != (self.connection["state"], self.connection["error"]):
            if error:
                logger.warning("openHop poll: %s", error)
            else:
                logger.info("openHop poll: %s", state)
        self.connection.update(state=state, error=error, token_id=record["token_id"])
        if state == "unreachable":
            delay = min(self._backoff_s, self._interval_s())
            self._backoff_s = min(self._backoff_s * 2, self._interval_s())
        else:
            delay = self._interval_s()
            self._backoff_s = C.UNREACHABLE_BACKOFF_S
        if error is None:
            self.connection["last_poll"] = now  # the last successful poll
        self._next_due = self._mono() + delay
        self.connection["next_poll"] = self._clock() + delay
        self.write_runtime()

    def _poll_blocking(self, url: str, token: str, companion_trails: bool, now: float,
                       channel_tags: bool = False) -> None:
        """In a thread. The adverts of all four types, the packet lists and the neighbour
        scopes are fetched before anything is stored, so a failed fetch changes nothing
        (and never takes the day's census from partial data). Then: header samples and
        the retest (Revision 4 steps 3-4), each request one at a time."""
        client = OpenHopClient(url, token)
        rows: list[dict] = []
        for contact_type in C.CONTACT_TYPES:
            rows.extend(client.adverts(contact_type, C.POLL_HOURS))
        fetched = self.mesh.fetch(client, now)
        self.mesh.backfill(client, now)  # N7: once per start, the last 7 days of samples
        self.store.set_trail_types(self._trail_types(companion_trails))
        self.store.upsert_nodes(rows, now)
        day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
        if not self.store.has_census(day):
            since = now - analytics.DAY_S
            counts = {t: 0 for t in C.CONTACT_TYPES}
            for node in self.store.all_nodes():
                if node["type"] in counts and node["last_seen"] >= since:
                    counts[node["type"]] += 1
            self.store.snapshot_census(day, counts)
        self.mesh.apply(fetched, now, channel_tags)
        self.mesh.sample(client, fetched, now)
        self.mesh.retest(client, now)
        self.store.prune(now, companion_trails)
        self.store.prune_mesh(now)
        self._recompute(now)

    def _recompute(self, now: float) -> None:
        """In a thread. Builds the runtime views and swaps them in at once."""
        nodes = self.store.all_nodes()
        self.views = {
            "summary": analytics.summary(nodes, now),
            "census": {"days": self.store.census_days(C.CENSUS_RUNTIME_DAYS)},
            "collisions": analytics.collisions(nodes, now),
            "map": {"nodes": analytics.map_nodes(nodes, now, self.store.trail_pubkeys())},
            **self._mesh_views(now),
        }

    def _recompute_mesh(self, now: float) -> None:
        """In a thread. Only the channels and regions views (after a channel `_cmd`)."""
        self.views = {**self.views, **self._mesh_views(now)}

    def _mesh_views(self, now: float) -> dict[str, Any]:
        """In a thread: everything the channels and regions blocks need from the store."""
        rows = self.store.channel_rows(now, C.CHANNEL_DAYS_RUNTIME)
        pending, last = self.mesh.retest_due(now)
        regions = analytics.regions_view(
            self.store.region_rows(now, C.CHANNEL_DAYS_RUNTIME), now)
        mesh = self.mesh
        names = self.store.node_names(
            e["pubkey"] for v in mesh.declared.values() for e in v)
        regions["served"] = list(mesh.served)
        regions["declared"] = [
            {"name": n, "served_here": n in mesh.served,
             "neighbours": [{"pubkey": e["pubkey"], "name": names.get(e["pubkey"]),
                             "responded_at": e["responded_at"]} for e in v]}
            for n, v in sorted(mesh.declared.items())]
        regions["operator"] = self.store.operator_regions()
        return {
            "channels": analytics.channels_view(rows, now),
            "regions": regions,
            # The page says "N names are waiting to be checked": count what the operator or chat
            # supplied, not the thousands of list/region names the hourly retest also tries.
            "pending": sum(1 for _, _, src in pending
                           if src not in (N.SOURCE_LIST, N.SOURCE_REGION)),
            "last_retest": last,
            "operator_names": sorted(n["name"] for n in rows["names"]
                                     if n["source"] == "operator"),
            "names_total": len(rows["names"]),
        }

    @staticmethod
    def _trail_types(companion_trails: bool) -> tuple[str, ...]:
        return C.TRAIL_TYPES_DEFAULT + (_COMPANION_TRAIL_TYPES if companion_trails else ())

    # ---------------------------------------------------------------- config

    async def reload_config(self) -> None:
        """Re-read config.json when it changed; apply it and run its `_cmd`, if any."""
        try:
            raw = (self.data_dir / "config.json").read_text(encoding="utf-8")
        except FileNotFoundError:
            raw = ""
        except OSError:
            logger.warning("could not read config.json")
            return
        if raw == self._raw_config:
            return
        self._raw_config = raw
        config, problems, token_in_config = self._parse_config(raw)
        self._apply_config(config)
        if token_in_config and not self.token_in_config:
            logger.warning("config.json contains a token-like value; re-save the settings")
        self.token_in_config = token_in_config
        cmd = config.get("_cmd")
        if cmd is not None:
            if self._cmd_id(cmd) is None:
                problems.append("_cmd ignored: it needs an id like c-<13 digits>-<suffix>")
            else:
                await self.handle_command(cmd)
        if problems != self._config_problems:
            for problem in problems:
                logger.warning("config: %s", problem)
        self._config_problems = problems
        self.write_runtime()

    def _apply_config(self, config: dict[str, Any]) -> None:
        old_minutes = self.poll_minutes
        self.openhop_url = config["openhop_url"]
        self.poll_minutes = config["poll_minutes"]
        self.map_tiles = config["map_tiles"]
        self.companion_trails = config["companion_trails"]
        self.channel_tags = config["channel_tags"]
        self.store.set_trail_types(self._trail_types(self.companion_trails))
        if (self.poll_minutes != old_minutes and self._next_due is not None
                and self._last_poll_mono is not None
                and self.connection["state"] != "unreachable"):
            # Move the next regular poll to the new interval (a backoff keeps its own).
            self._next_due = self._last_poll_mono + self._interval_s()
            self._wake.set()

    @staticmethod
    def _parse_config(raw: str) -> tuple[dict[str, Any], list[str], bool]:
        """Validate, never raise: a bad value falls back to its default and is reported.
        Also says whether a token-like value is anywhere in the file (R2a)."""
        config: dict[str, Any] = {}
        problems: list[str] = []
        token_in_config = False
        if raw.strip():
            try:
                loaded = json.loads(raw)
            except ValueError:
                loaded = None
                problems.append("config.json is not valid JSON; using the defaults")
                token_in_config = token_like_in(C.TOKEN_RE.findall(raw))
            if isinstance(loaded, dict):
                config = loaded  # unknown keys are kept and ignored
            elif loaded is not None:
                problems.append("config.json must be a JSON object; using the defaults")
            if loaded is not None:
                token_in_config = token_like_in(loaded)
        # A rejected value is never echoed: it could be anything, even a token.
        url = check_openhop_url(config.get("openhop_url", C.DEFAULT_OPENHOP_URL))
        if url is None:
            problems.append("openhop_url must be http://127.0.0.1, http://[::1] or "
                            "http://localhost with a port and no path; using "
                            + C.DEFAULT_OPENHOP_URL)
            url = C.DEFAULT_OPENHOP_URL
        minutes = config.get("poll_minutes", C.POLL_MINUTES_DEFAULT)
        low, high = C.POLL_MINUTES_RANGE
        # bool is an int in Python; True must not pass as 1.
        if not (type(minutes) is int and low <= minutes <= high):
            problems.append("poll_minutes must be a whole number from %d to %d" % (low, high))
            minutes = C.POLL_MINUTES_DEFAULT
        flags = {}
        for key in ("map_tiles", "companion_trails", "channel_tags"):
            value = config.get(key, False)
            if type(value) is not bool:
                problems.append("%s must be true or false" % key)
                value = False
            flags[key] = value
        return ({**config, "openhop_url": url, "poll_minutes": minutes, **flags},
                problems, token_in_config)

    # ---------------------------------------------------------------- mailbox

    @staticmethod
    def _cmd_id(cmd: Any) -> re.Match[str] | None:
        cid = cmd.get("id") if isinstance(cmd, dict) else None
        return C.CMD_ID_RE.match(cid) if isinstance(cid, str) else None

    async def handle_command(self, cmd: Any) -> dict[str, Any] | None:
        """Run one `_cmd` once. Returns its recorded result, or None when the id is unusable
        or was already processed (the config file keeps its `_cmd` until someone replaces it,
        so every poll and every restart sees the same one again).

        Only the config loop calls this, one command at a time, so an id cannot start twice
        while its action awaits a thread."""
        match = self._cmd_id(cmd)
        if match is None or cmd["id"] in self.processed:
            return None
        sent_at = int(match.group(1)) / 1000
        now = self._clock()
        if now - sent_at > C.CMD_MAX_AGE_S or sent_at - now > C.CMD_MAX_FUTURE_S:
            result: dict[str, Any] = _error("expired")
        else:
            try:
                result = await self._run_action(cmd)
            except Exception:
                logger.exception("a command failed")
                result = _error("internal error (see the plugin log)")
        # Remember the id before anything else can go wrong: at most once, never twice.
        self.processed = (self.processed + [cmd["id"]])[-C.MAILBOX_PROCESSED_KEPT:]
        self.results[cmd["id"]] = result
        self._result_at[cmd["id"]] = now
        self._trim_results(now)
        self._save_mailbox()
        self.write_runtime()
        return result

    async def _run_action(self, cmd: dict[str, Any]) -> dict[str, Any]:
        """The strict schema: only id, action and args; only known actions and args."""
        extra = sorted(str(k)[:40] for k in set(cmd) - _CMD_KEYS)
        if extra:
            return _error("unknown keys: " + ", ".join(extra))
        args = cmd.get("args", {})
        if not isinstance(args, dict):
            return _error("args must be an object")
        action = cmd.get("action")
        if not isinstance(action, str) or action not in _ACTION_ARGS:
            return _error("unknown action")
        unknown = sorted(str(k)[:40] for k in args if k not in _ACTION_ARGS[action])
        if unknown:
            return _error("unknown args: " + ", ".join(unknown))
        if action == "ping":
            self.pings += 1
            return _ok({"pong": True, "pings": self.pings})
        if action == "connect":
            return await self._connect(args)
        if action == "disconnect":
            return self._disconnect()
        if action == "refresh":
            return self._refresh()
        if action == "nodes":
            return await self._nodes(args)
        if action == "trail":
            return await self._trail(args)
        if action in ("hide", "reveal"):
            result = await self._hide_reveal(action, args)
        elif action in ("add_name", "remove_name"):
            result = await self._channel_name(action, args)
        else:
            result = await self._region(action, args)
        if result["ok"]:
            try:
                await asyncio.to_thread(self._recompute_mesh, self._clock())
            except Exception:
                logger.exception("could not rebuild the channel views")
        return result

    async def _channel_name(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        """L3/L11: operator channel names (at most OPERATOR_NAMES_MAX)."""
        name = args.get("name")
        if not valid_channel_name(name):
            return _error(_CHANNEL_NAME_ERROR)
        if action == "remove_name":
            removed = await asyncio.to_thread(self.store.remove_operator_name, name)
            return _ok({"removed": removed})
        try:
            row = await asyncio.to_thread(self.store.add_operator_name, name, self._clock())
        except ValueError as exc:
            return _error(str(exc)[:_ERROR_MAX])
        return _ok(row)

    async def _hide_reveal(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        """L2: exactly one of ``name`` or ``hash`` (the 2-hex byte of a channels.list row).
        By hash, every name with that byte and the row itself. ``hide`` sets hidden;
        ``reveal`` unhides and unmasks."""
        if ("name" in args) == ("hash" in args):
            return _error("give exactly one of name or hash")
        flag = "hidden" if action == "hide" else "revealed"
        if "hash" in args:
            h = args["hash"]
            if type(h) is not str or not _HASH_RE.fullmatch(h):
                return _error("hash must be 2 lowercase hex characters")
            fn = self.store.hide_hash if action == "hide" else self.store.reveal_hash
            await asyncio.to_thread(fn, int(h, 16))
            return _ok({"hash": h, flag: True})
        name = args["name"]
        if type(name) is not str or (
                not valid_channel_name(name) and name not in C.FIXED_KEY_CHANNELS):
            return _error(_CHANNEL_NAME_ERROR)
        fn = self.store.hide_name if action == "hide" else self.store.reveal_name
        if not await asyncio.to_thread(fn, name):
            return _error("unknown channel name")
        return _ok({"name": name, flag: True})

    async def _region(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        """L6/L11: operator region names, canonicalised to ``#name`` lowercase."""
        name = canonical_region(args.get("name"))
        if name is None:
            return _error(_REGION_NAME_ERROR)
        if action == "remove_region":
            removed = await asyncio.to_thread(self.store.remove_operator_region, name)
            return _ok({"removed": removed})
        try:
            await asyncio.to_thread(self.store.add_operator_region, name, self._clock())
        except ValueError as exc:
            return _error(str(exc)[:_ERROR_MAX])
        return _ok({"name": name})

    async def _connect(self, args: dict[str, Any]) -> dict[str, Any]:
        """Test the token against /api/stats; store it only if that works (R2a). Nothing
        about the token itself is ever put in a result."""
        token, token_id = args.get("token"), args.get("token_id")
        if not validate_token(token):
            return _error("token must be 20-200 characters of A-Z, a-z, 0-9, _ or -")
        if not validate_token_id(token_id):
            return _error("token_id must be a positive integer")
        url = self.openhop_url
        try:
            await asyncio.to_thread(lambda: OpenHopClient(url, token).stats())
        except OpenHopAuthError as exc:
            return _error("openHop rejected the token (%s)" % exc)
        except OpenHopError as exc:
            return _error("could not reach openHop: %s" % str(exc)[:_ERROR_MAX])
        try:
            self.tokens.save(token, token_id)
        except (TokenStoreError, ValueError) as exc:
            return _error(str(exc)[:_ERROR_MAX])
        self._token_gen += 1
        self._backoff_s = C.UNREACHABLE_BACKOFF_S
        self.connection.update(state="connected", token_id=token_id, error=None)
        logger.info("connected to openHop (token id %d)", token_id)
        self._request_poll()
        return _ok({"connected": True, "token_id": token_id})

    def _disconnect(self) -> dict[str, Any]:
        try:
            self.tokens.clear()
        except TokenStoreError as exc:
            return _error(str(exc)[:_ERROR_MAX])
        self._token_gen += 1
        self._next_due = None
        self._poll_requested = False
        self.connection.update(state="disconnected", token_id=None, error=None,
                               next_poll=None)
        logger.info("disconnected from openHop")
        return _ok({"disconnected": True})

    def _refresh(self) -> dict[str, Any]:
        if self.connection["state"] == "disconnected":
            return _error("not connected")
        if (self._last_poll_mono is not None
                and self._mono() - self._last_poll_mono < C.REFRESH_MIN_S):
            return _ok({"polled": False, "reason": "too soon"})
        self._request_poll()
        return _ok({"polled": True})

    async def _nodes(self, args: dict[str, Any]) -> dict[str, Any]:
        query = {**_NODES_DEFAULTS, **args}
        try:
            page = await asyncio.to_thread(
                self.store.nodes_page, query["view"], query["type"], query["offset"],
                query["limit"], self._clock(), query["sort"], query["dir"])
        except ValueError as exc:
            return _error(str(exc)[:_ERROR_MAX])
        return _ok_capped(page, "nodes")

    async def _trail(self, args: dict[str, Any]) -> dict[str, Any]:
        pubkey = args.get("pubkey")
        if not isinstance(pubkey, str) or not C.PUBKEY_RE.fullmatch(pubkey.lower()):
            return _error("pubkey must be 64 hex characters")
        try:
            trail = await asyncio.to_thread(self.store.trail, pubkey.lower())
        except ValueError as exc:
            return _error(str(exc)[:_ERROR_MAX])
        return _ok_capped(trail, "points")

    def _load_mailbox(self) -> tuple[list[str], dict[str, Any]]:
        """mailbox.json survives restarts, so a command is not run again after one."""
        try:
            data = json.loads((self.data_dir / "mailbox.json").read_text(encoding="utf-8"))
            processed, results = data["processed"], data["results"]
            if isinstance(processed, list) and isinstance(results, dict):
                return [str(i) for i in processed][-C.MAILBOX_PROCESSED_KEPT:], results
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            logger.warning("mailbox.json is unreadable; starting with an empty mailbox")
        return [], {}

    def _save_mailbox(self) -> None:
        self._write_json("mailbox.json", self._mailbox_payload())

    def _mailbox_payload(self) -> dict[str, Any]:
        return {"processed": self.processed, "results": self.results}

    # ---------------------------------------------------------------- runtime.json

    def runtime_payload(self) -> dict[str, Any]:
        views = self.views
        return {
            "version": __version__,
            "updated_at": self._clock(),
            "problems": self.problems,
            "manager": dict(self.manager_info),
            "connection": {**self.connection, "token_in_config": self.token_in_config},
            "summary": views["summary"],
            "census": views["census"],
            "collisions": views["collisions"],
            "map": views["map"],
            "settings": {"map_tiles": self.map_tiles,
                         "companion_trails": self.companion_trails},
            "channels": self._channels_block(views),
            "regions": self._regions_block(views),
            "mailbox": self._mailbox_payload(),
        }

    def _channels_block(self, views: dict[str, Any]) -> dict[str, Any]:
        pending, last = views.get("pending", 0), views.get("last_retest")
        if self.mesh.retest_running:
            state, next_at = "running", None
        elif pending:
            state = "pending"
            next_at = self.connection["next_poll"]
            if last is not None:
                next_at = max(last + C.RETEST_MIN_S, next_at or 0.0)
        else:
            state, next_at = "idle", None
        return {"tags_enabled": self.channel_tags,
                "retest": {"state": state, "next_at": next_at},
                "list": views["channels"],
                "candidates": {"operator": views.get("operator_names", []),
                               "pending": pending, "total": views.get("names_total", 0)},
                "search": self.search.status(),
                "table": {"names": self.mesh.table.count}}

    def _regions_block(self, views: dict[str, Any]) -> dict[str, Any]:
        reg = views["regions"]
        return {
            "served": reg.get("served", []),
            "declared": reg.get("declared", []),
            "traffic": reg["traffic"],
            "scope_share": reg["scope_share"],
            "sampled": {"last_poll": self.mesh.last_sampled, **reg["sampled"]},
            "operator": reg.get("operator", []),
        }

    def _trim_results(self, now: float) -> None:
        """Keep mailbox results few, small and recent: runtime.json is rewritten every
        heartbeat. Oldest go first: past MAILBOX_RESULTS_KEPT, past MAILBOX_RESULTS_MAX_BYTES
        in total, or older than MAILBOX_RESULT_TTL_S."""
        def drop_oldest() -> None:
            cid = next(iter(self.results))
            del self.results[cid]
            self._result_at.pop(cid, None)
        while self.results and now - self._result_at.get(next(iter(self.results)), now) \
                > C.MAILBOX_RESULT_TTL_S:
            drop_oldest()
        while len(self.results) > C.MAILBOX_RESULTS_KEPT:
            drop_oldest()
        while self.results and len(json.dumps(self.results)) > C.MAILBOX_RESULTS_MAX_BYTES:
            drop_oldest()

    def write_runtime(self) -> None:
        self._trim_results(self._clock())
        self._write_json("runtime.json", self.runtime_payload())

    def _write_json(self, name: str, payload: dict[str, Any]) -> None:
        """Atomic: write a temp file in the same directory, then rename it over the target, so
        a reader (the UI, a crash, a power cut) sees the old file or the new one, never half."""
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(prefix=f".{name}.", dir=self.data_dir)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.data_dir / name)
        except OSError as exc:
            logger.error("could not write %s: %s", name, exc.strerror or type(exc).__name__)
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass


def _ok(result: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "result": result}


def _error(message: str) -> dict[str, Any]:
    return {"ok": False, "error": message}


def _size(obj: Any) -> int:
    return len(json.dumps(obj).encode("utf-8"))


def _ok_capped(result: dict[str, Any], key: str) -> dict[str, Any]:
    """{"ok": true, "result"} of at most RESULT_MAX_BYTES (R12): when larger, the list under
    ``key`` is cut short and the result gets ``"truncated": true``."""
    entry = _ok(result)
    if _size(entry) <= C.RESULT_MAX_BYTES:
        return entry
    kept: list[Any] = []
    size = _size(_ok({**result, key: [], "truncated": True}))
    for item in result[key]:
        size += _size(item) + 2  # the ", " separator
        if size > C.RESULT_MAX_BYTES:
            break
        kept.append(item)
    return _ok({**result, key: kept, "truncated": True})
