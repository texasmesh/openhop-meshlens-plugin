"""Posting to incoming-webhook URLs (Discord, Slack, or any service that takes a JSON
POST), off the event loop. Ported from OpenBot's services/webhook.py and hardened for
relaying mesh text, which is attacker-controlled.

``WebhookWorker.enqueue`` only puts a message on a bounded queue (when full the message is
dropped and counted), so a slow or dead webhook never holds anything up. ``run`` takes
them one at a time and POSTs each in a thread: https only, no redirects (3xx is an
error), a 10 s timeout, at most 4 KiB of the response read. 2xx is ok. A 429 with a
Retry-After of at most 60 s is retried once after that wait; anything else is an error
with its status.

Every target has hourly budgets per class (``relay`` and ``event`` by default, 30 and 10)
counted separately, so a chatty relay can never use up the budget of operator events.

The URL is the secret (it carries the token): it is never logged, never in an error
message and never in ``summary()``, which has the target's name and host only.
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import math
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Deque, Dict, Iterable, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from . import __version__
from .sanitize import clean_name

log = logging.getLogger("meshkit.webhook")

FORMATS = ("generic", "discord", "slack")
BUDGETS = ("event", "relay")
DEFAULT_CAPS = {"event": 10, "relay": 30}  # per target, per hour
QUEUE_MAX = 50
TIMEOUT_S = 10.0
MAX_BYTES = 4096
URL_MAX = 500
NAME_MAX = 32
USERNAME_MAX = 80  # Discord's limit
TEXT_MAX = 2000  # Discord's content limit; applied to every format, after escaping
RETRY_AFTER_MAX = 60.0
HOUR_S = 3600.0
USER_AGENT = f"meshkit/{__version__}"

DISCORD_HOSTS = ("discord.com", "discordapp.com")
DISCORD_PATH = "/api/webhooks/"
SLACK_HOST = "hooks.slack.com"
DISCORD_SUPPRESS_EMBEDS = 4
_RESERVED_FIELDS = ("text", "event", "source")
_FIELD_KEY_MAX = 32

_DISCORD_ESCAPES = {c: "\\" + c for c in "\\*_~`|>[]()#-"}
_SLACK_ESCAPES = {"&": "&amp;", "<": "&lt;", ">": "&gt;"}
_GENERIC_ESCAPES = {"@": "@‍"}  # a mention can no longer match "@everyone"


# --------------------------------------------------------------------- URLs


def check_url(url: Any, fmt: str = "generic") -> Optional[str]:
    """The URL (trimmed) if it is acceptable for ``fmt``, else None.

    Every format: ``https``, a host, no userinfo (not even an empty ``@``), a valid port,
    no fragment, at most 500 characters, no whitespace or control characters.
    ``discord``: host discord.com or discordapp.com, no port, path under /api/webhooks/.
    ``slack``: host hooks.slack.com, no port. An unknown format is never acceptable.
    """
    if fmt not in FORMATS or not isinstance(url, str):
        return None
    url = url.strip()
    if not url or len(url) > URL_MAX or any(c.isspace() or ord(c) < 32 or c == "\x7f"
                                            for c in url):
        return None
    try:
        p = urlsplit(url)
        host = p.hostname
        port = p.port  # raises on a bad port
    except ValueError:
        return None
    if p.scheme != "https" or not host or "@" in p.netloc or p.fragment:
        return None
    if fmt == "discord":
        if host not in DISCORD_HOSTS or port is not None or \
                not p.path.startswith(DISCORD_PATH) or len(p.path) == len(DISCORD_PATH):
            return None
    elif fmt == "slack":
        if host != SLACK_HOST or port is not None or p.path in ("", "/"):
            return None
    return url


def host_of(url: str) -> str:
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


# --------------------------------------------------------------------- payloads


def _escape_capped(text: str, escapes: Mapping[str, str], limit: int) -> str:
    """``text`` with each character mapped through ``escapes``, cut at ``limit``
    characters without ever splitting an escape."""
    out: List[str] = []
    size = 0
    for ch in text:
        piece = escapes.get(ch, ch)
        if size + len(piece) > limit:
            break
        out.append(piece)
        size += len(piece)
    return "".join(out)


def markdown_escape_discord(s: str) -> str:
    """Backslash-escape Discord markdown (``\\ * _ ~ ` | > [ ] ( ) # -``), so mesh text
    renders literally: no masked links, headings, quotes, spoilers or code blocks."""
    return "".join(_DISCORD_ESCAPES.get(c, c) for c in s)


def _check_fields(fields: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    if fields is None:
        return {}
    if not isinstance(fields, Mapping):
        raise TypeError("fields must be a mapping")
    out: Dict[str, Any] = {}
    for key, value in fields.items():
        if type(key) is not str or not key or len(key) > _FIELD_KEY_MAX:
            raise ValueError("bad field name")
        if key in _RESERVED_FIELDS:
            raise ValueError(f"field {key!r} is reserved")
        if value is not None and type(value) not in (str, int, float, bool):
            raise ValueError(f"field {key!r} must be a str, number, bool or None")
        if type(value) is float and not math.isfinite(value):
            raise ValueError(f"field {key!r} must be finite")
        out[key] = value
    return out


def build_payload(fmt: str, text: str, event: str, *, username: Optional[str] = None,
                  fields: Optional[Mapping[str, Any]] = None) -> bytes:
    """The JSON body for one message. ``text`` is assumed hostile (run it through
    sanitize.relay_text first); ``username`` is the caller's fixed name, never mesh data.

    - discord: markdown escaped, at most 2000 characters, ``allowed_mentions`` parses
      nothing, ``flags`` 4 (no embeds), ``username`` if given, never an avatar_url.
    - slack: ``& < >`` escaped, link and media unfurling off.
    - generic: ``{"text", "event"[, "source"]}`` with U+200D after every ``@`` in text,
      plus ``fields`` (raw values such as channel and sender) merged in at top level.
      ``text``, ``event`` and ``source`` are reserved field names (ValueError).
    ``fields`` is only used by generic but is validated for every format.
    """
    if fmt not in FORMATS:
        raise ValueError("unknown webhook format")
    if not isinstance(text, str) or not isinstance(event, str):
        raise TypeError("text and event must be str")
    extra = _check_fields(fields)
    name = None
    if username is not None:
        name = clean_name(username, USERNAME_MAX)
        if not name:
            raise ValueError("bad username")
    body: Dict[str, Any]
    if fmt == "discord":
        body = {"content": _escape_capped(text, _DISCORD_ESCAPES, TEXT_MAX),
                "allowed_mentions": {"parse": []}, "flags": DISCORD_SUPPRESS_EMBEDS}
        if name:
            body["username"] = name
    elif fmt == "slack":
        body = {"text": _escape_capped(text, _SLACK_ESCAPES, TEXT_MAX),
                "unfurl_links": False, "unfurl_media": False}
    else:
        body = {"text": _escape_capped(text, _GENERIC_ESCAPES, TEXT_MAX), "event": event}
        if name:
            body["source"] = name
        body.update(extra)
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


# --------------------------------------------------------------------- transport


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # the 3xx surfaces as an HTTPError


class WebhookError(RuntimeError):
    """A short message with no URL in it ("HTTP 500", "timed out")."""


class _RetryLater(WebhookError):
    def __init__(self, delay: float):
        super().__init__("HTTP 429")
        self.delay = delay


def _retry_after(value: Any) -> Optional[float]:
    """Retry-After in seconds (delta-seconds only, not an HTTP date), if it is at most
    RETRY_AFTER_MAX; else None (not retried)."""
    if not isinstance(value, str):
        return None
    try:
        delay = float(value.strip())
    except ValueError:
        return None
    if not math.isfinite(delay) or delay < 0 or delay > RETRY_AFTER_MAX:
        return None
    return delay


def _post(url: str, data: bytes, timeout: float, allow_http: bool) -> int:
    """POST ``data``; the status on 2xx, else WebhookError (_RetryLater for an honoured
    429). Blocking."""
    if not allow_http and not url.startswith("https://"):
        raise WebhookError("not an https address")
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, data=data, method="POST", headers={
        "Content-Type": "application/json", "User-Agent": USER_AGENT})
    try:
        with opener.open(req, timeout=timeout) as resp:
            resp.read(MAX_BYTES)
            status = resp.status
    except urllib.error.HTTPError as exc:
        try:
            delay = _retry_after(exc.headers.get("Retry-After")) if exc.code == 429 else None
            exc.read(MAX_BYTES)
        finally:
            exc.close()
        if delay is not None:
            raise _RetryLater(delay) from None
        raise WebhookError("HTTP %d" % exc.code) from None
    except TimeoutError:
        raise WebhookError("timed out") from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise WebhookError("timed out") from None
        raise WebhookError("connection failed (%s)" % type(exc.reason).__name__) from None
    except OSError as exc:
        raise WebhookError("connection failed (%s)" % type(exc).__name__) from None
    if not 200 <= status < 300:
        raise WebhookError("HTTP %d" % status)
    return status


_sleep = asyncio.sleep  # module-level so tests can skip the Retry-After wait

# (target name, exhausted budget, messages dropped since the last notice) -> the text of
# a one-line notice to post to that target, or None for no notice.
PausedNotice = Callable[[str, str, int], Optional[str]]


def _blank(name: str, url: str, fmt: str) -> Dict[str, Any]:
    return {"name": name, "host": host_of(url), "format": fmt, "sent": 0, "failed": 0,
            "dropped": 0, "capped": {b: 0 for b in BUDGETS}, "retried": 0,
            "last_ok": None, "last_error": None, "last_error_at": None}


class WebhookWorker:
    """One queue and one delivery loop for every configured target.

    Simple use (operator events): ``configure([{"url", "name", "format"}])``, start
    ``run()`` as a task, ``enqueue(target, text)``. Relaying mesh text: pass
    ``budget="relay"`` so it is counted apart from events.
    """

    def __init__(self, *, username: Optional[str] = None, timeout: float = TIMEOUT_S,
                 allow_http: bool = False, queue_max: int = QUEUE_MAX,
                 caps: Optional[Mapping[str, int]] = None,
                 on_paused: Optional[PausedNotice] = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.username = username
        if username is not None:
            build_payload("generic", "", "", username=username)  # validates it
        self.timeout = timeout
        self.allow_http = allow_http  # tests only: a local http.server
        self.caps = dict(DEFAULT_CAPS)
        for budget, cap in (caps or {}).items():
            if budget not in BUDGETS or type(cap) is not int or cap < 0:
                raise ValueError("caps maps 'event'/'relay' to an int >= 0")
            self.caps[budget] = cap
        self._on_paused = on_paused
        self._clock = clock
        self._queue: "asyncio.Queue[Dict[str, Any]]" = asyncio.Queue(maxsize=queue_max)
        self._targets: Dict[str, Dict[str, Any]] = {}  # by URL, never shown
        self._stats: Dict[str, Dict[str, Any]] = {}  # by URL, never shown
        self._recent: Dict[Tuple[str, str], Deque[float]] = {}  # (URL, budget) -> times
        self._unreported: Dict[str, int] = {}  # by URL: drops since the last notice
        self._noticed_at: Dict[str, float] = {}  # by URL: when the last notice went out

    def __repr__(self) -> str:
        return f"WebhookWorker({len(self._targets)} targets)"

    # ---------------------------------------------------------------- config

    def configure(self, targets: Iterable[Mapping[str, Any]]) -> List[str]:
        """Set the targets, each ``{"url", "name", "format"}`` (other keys are ignored).

        Returns problems, which name the target but never its URL. A target with a bad
        URL for its format, an unknown format or a URL already listed is skipped. A kept
        URL keeps its counts and budgets.
        """
        problems: List[str] = []
        old, self._targets, self._stats = self._stats, {}, {}
        for i, t in enumerate(targets):
            raw_url = t.get("url")
            fmt = t.get("format") or "generic"
            name = clean_name(t.get("name"), NAME_MAX) or f"webhook {i + 1}"
            if fmt not in FORMATS:
                problems.append(f"webhook {name}: unknown format; skipped")
                continue
            url = self._accept(raw_url, fmt)
            if url is None:
                problems.append(f"webhook {name}: not a valid {fmt} webhook address; skipped")
                continue
            if url in self._targets:
                problems.append(f"webhook {name}: the same address is listed twice; skipped")
                continue
            self._targets[url] = {"url": url, "name": name, "format": fmt}
            row = old.get(url) or _blank(name, url, fmt)
            row["name"], row["format"] = name, fmt
            self._stats[url] = row
        for key in [k for k in self._recent if k[0] not in self._targets]:
            del self._recent[key]
        for table in (self._unreported, self._noticed_at):
            for url in [u for u in table if u not in self._targets]:
                del table[url]
        return problems

    def _accept(self, url: Any, fmt: str) -> Optional[str]:
        if self.allow_http and isinstance(url, str) and url.strip().startswith("http://"):
            ok = check_url("https://" + url.strip()[len("http://"):], "generic")
            return url.strip() if ok else None
        return check_url(url, fmt)

    def summary(self) -> List[Dict[str, Any]]:
        """Per target: name, host, format and counts. Never the URL."""
        return [dict(r, capped=dict(r["capped"])) for r in self._stats.values()]

    # ---------------------------------------------------------------- enqueue

    def enqueue(self, target: Mapping[str, Any], text: str, budget: str = "event", *,
                event: Optional[str] = None,
                fields: Optional[Mapping[str, Any]] = None) -> Optional[str]:
        """Queue ``text`` for ``target`` (a configured target's mapping; its ``url`` picks
        it). None when queued, else why not: "webhook not configured", "webhook hourly
        cap" or "webhook queue full".

        ``budget`` is "event" or "relay"; each has its own hourly cap per target. When a
        message is refused for its cap, ``on_paused`` is asked (at most once per target
        per hour) for a notice to post in its place; that notice is outside every budget.
        ``event`` (default: the budget name) and ``fields`` go into generic payloads.
        """
        if budget not in BUDGETS:
            raise ValueError("unknown budget")
        if not isinstance(text, str) or (event is not None and not isinstance(event, str)):
            raise TypeError("text and event must be str")
        extra = _check_fields(fields) or None  # a copy: later changes by the caller don't leak in
        url = str(target.get("url") or "") if isinstance(target, Mapping) else ""
        info = self._targets.get(url.strip())
        if info is None:
            return "webhook not configured"
        url, row = info["url"], self._stats[info["url"]]
        now = self._clock()
        recent = self._recent.setdefault((url, budget), collections.deque())
        while recent and now - recent[0] >= HOUR_S:
            recent.popleft()
        if len(recent) >= self.caps[budget]:
            row["capped"][budget] += 1
            self._paused(info, budget, now)
            return "webhook hourly cap"
        item = {"url": url, "format": info["format"], "text": text,
                "event": event if event is not None else budget, "fields": extra}
        try:
            self._queue.put_nowait(item)
        except asyncio.QueueFull:
            row["dropped"] += 1
            return "webhook queue full"
        recent.append(now)
        return None

    def _paused(self, info: Dict[str, Any], budget: str, now: float) -> None:
        url = info["url"]
        self._unreported[url] = self._unreported.get(url, 0) + 1
        last = self._noticed_at.get(url)
        if self._on_paused is None or (last is not None and now - last < HOUR_S):
            return
        self._noticed_at[url] = now
        dropped, self._unreported[url] = self._unreported[url], 0
        try:
            text = self._on_paused(info["name"], budget, dropped)
        except Exception as exc:  # a broken callback must not break enqueue
            log.error("webhook %s: paused-notice callback failed: %s", info["name"],
                      type(exc).__name__)
            return
        if not isinstance(text, str) or not text:
            return
        try:
            self._queue.put_nowait({"url": url, "format": info["format"], "text": text,
                                    "event": "paused", "fields": None})
        except asyncio.QueueFull:
            self._stats[url]["dropped"] += 1

    # ---------------------------------------------------------------- delivery

    async def run(self) -> None:
        while True:
            item = await self._queue.get()
            try:
                await self._deliver(item)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # never end the worker
                log.error("webhook delivery crashed: %s", type(exc).__name__)
            finally:
                self._queue.task_done()

    async def drain(self) -> None:
        """Wait until everything queued has been tried."""
        await self._queue.join()

    async def _deliver(self, item: Dict[str, Any]) -> None:
        row = self._stats.get(item["url"])
        if row is None:
            return  # the target was removed while this waited
        data = build_payload(item["format"], item["text"], item["event"],
                             username=self.username, fields=item["fields"])
        label = "%s (%s)" % (row["name"], row["host"])
        try:
            try:
                await asyncio.to_thread(_post, item["url"], data, self.timeout,
                                        self.allow_http)
            except _RetryLater as exc:
                row["retried"] += 1
                log.info("webhook %s: rate limited, retrying once in %.1f s", label,
                         exc.delay)
                await _sleep(exc.delay)
                await asyncio.to_thread(_post, item["url"], data, self.timeout,
                                        self.allow_http)  # a second 429 is a failure
        except WebhookError as exc:
            why = str(exc)
            row["failed"] += 1
            row["last_error"], row["last_error_at"] = why, self._clock()
            log.warning("webhook %s failed: %s", label, why)
            return
        row["sent"] += 1
        row["last_ok"] = self._clock()
