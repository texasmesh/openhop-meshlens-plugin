"""A read-only client for openHop's HTTP API (Mesh Lens docs/DESIGN.md, Revision 1, R3-R5).
Stdlib only.

The token it carries is administrator-equivalent, so the client is deliberately narrow:

- R5: the base URL is ``http://`` to 127.0.0.1, ::1 or localhost with an explicit port, and
  the socket only ever connects to a loopback address (localhost is never resolved: it is
  tried as 127.0.0.1, then ::1). No proxy is consulted, no redirect is followed (3xx is an
  error), one deadline of HTTP_TIMEOUT_S covers connect, headers and body, and the body is
  capped at HTTP_MAX_BYTES.
- R3: GET only, only to the paths the plugin passed as ``allowed_paths`` (which may not
  include anything under /api/auth); the token is sent only as ``X-API-Key``.
- R4: errors are short strings built from status codes and fixed phrases ("HTTP 401",
  "connection failed"), never from exception text, headers or the token. They are raised
  with no ``__context__``/``__cause__`` and from a frame that holds no headers, and the
  token itself is kept in a wrapper whose repr is redacted.
"""

from __future__ import annotations

import contextlib
import functools
import http.client
import ipaddress
import json
import math
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Iterable, Iterator, Optional
from urllib.parse import quote, urlencode, urlsplit

from . import __version__
from .token import validate_token

# An opener takes (urllib.request.Request, timeout=float) and returns a response context
# manager with ``status`` (or ``code``), ``length`` and ``read1``/``read``, like urllib's.
# Tests may inject one; the default (_open_loopback) is the only one that enforces loopback.
Opener = Callable[..., Any]

HTTP_TIMEOUT_S = 10.0  # R5: one deadline for connect, headers and body
HTTP_MAX_BYTES = 8 * 1024 * 1024  # R5: response cap
CONTACT_TYPES = ("Repeater", "Chat Node", "Room Server", "Sensor")
STATS_PATH = "/api/stats"
ADVERTS_PATH = "/api/adverts_by_contact_type"
FILTERED_PACKETS_PATH = "/api/filtered_packets"
PAYLOAD_TYPE_GRP_TXT = 5
PACKETS_LIMIT_MAX = 1000

USER_AGENT = f"meshkit/{__version__}"
_CHUNK = 64 * 1024
_STATS_PATH = STATS_PATH
_ALLOWED_PATH_RE = re.compile(r"/api(/[a-z0-9_]+)+")
_FORBIDDEN_PREFIX = "/api/auth"
_LOOPBACK_HOSTS = {"127.0.0.1": ("127.0.0.1",), "::1": ("::1",),
                   "localhost": ("127.0.0.1", "::1")}
_PORT_RE = re.compile(r"[0-9]{1,5}")
_PARAM_KEY_RE = re.compile(r"[a-z_]{1,32}")
_PARAM_VALUE_MAX = 64
_URL_MAX = 200
_now = time.monotonic  # module-level so tests can drive the deadline


class OpenHopError(Exception):
    """A short, token-free message, safe to log and show ("HTTP 500", "timed out")."""


class OpenHopAuthError(OpenHopError):
    """openHop answered 401 or 403: the token was rejected (the service sets "rejected")."""


# --- R5: openhop_url -----------------------------------------------------------------


def check_openhop_url(url: Any) -> str | None:
    """The normalized ``http://host:port`` for an acceptable openhop_url, else None.

    Acceptable: scheme ``http``; host exactly 127.0.0.1, ::1 (as ``[::1]``) or localhost
    (any case); an explicit port 1-65535; path empty or "/"; no query, fragment or userinfo
    (not even an empty ``?``, ``#`` or ``@``); no whitespace, control or non-ASCII chars.
    """
    if type(url) is not str or not url or len(url) > _URL_MAX:
        return None
    if not url.isascii() or not url.isprintable() or any(c in url for c in " \\?#@"):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme != "http" or not url[:7].lower() == "http://":
        return None
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        return None
    netloc = parts.netloc
    host, sep, port_s = netloc.rpartition(":")
    if not sep or not _PORT_RE.fullmatch(port_s):
        return None
    port = int(port_s)
    if not 1 <= port <= 65535:
        return None
    host = host.lower()
    if host == "[::1]":
        return f"http://[::1]:{port}"
    if host in ("127.0.0.1", "localhost"):
        return f"http://{host}:{port}"
    return None


# --- one deadline for the whole request ----------------------------------------------


class _Guard:
    """The total deadline of one request (as opencatalog/net.py's).

    Every socket the request opens is attached here. A watchdog armed before the opener
    runs shuts them down at the deadline, so a peer that trickles bytes while connecting,
    in the headers or in the body cannot hold the call past it. Each socket operation is
    also capped at the remaining budget.
    """

    def __init__(self, deadline: float):
        self.deadline = deadline
        self.fired = False
        self._lock = threading.Lock()
        self._socks: list[socket.socket] = []
        self._timer: Optional[threading.Timer] = None

    def remaining(self) -> float:
        budget = self.deadline - _now()
        if budget <= 0:
            raise TimeoutError("deadline exceeded")
        return budget

    def start(self) -> None:
        self._timer = threading.Timer(max(self.deadline - _now(), 0.0), self._fire)
        self._timer.daemon = True
        self._timer.start()

    def stop(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer.join()
            self._timer = None
        with self._lock:
            self._socks.clear()

    def attach(self, sock: socket.socket) -> None:
        """Track ``sock``; shut it down at once if the deadline has already passed."""
        with self._lock:
            if not self.fired:
                if not any(s is sock for s in self._socks):
                    self._socks.append(sock)
                return
        _interrupt(sock)
        raise TimeoutError("deadline exceeded")

    def cap_timeouts(self) -> None:
        """Set every attached socket's timeout to the remaining budget."""
        budget = self.remaining()
        with self._lock:
            socks = list(self._socks)
        for sock in socks:
            if sock.fileno() >= 0:
                sock.settimeout(budget)

    def _fire(self) -> None:
        with self._lock:
            self.fired = True
            socks = list(self._socks)
        for sock in socks:
            _interrupt(sock)


def _interrupt(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass  # closed or not connected yet


# --- the default opener: plain HTTP to loopback only ----------------------------------


def _loopback_connect(address, timeout=None, source_address=None, *, guard: _Guard):
    """socket.create_connection, but only to loopback addresses and with no resolver:
    ``localhost`` is tried as 127.0.0.1 then ::1. ``timeout`` is ignored (the remaining
    budget is used instead)."""
    host, port = address
    candidates = _LOOPBACK_HOSTS.get(host.lower() if isinstance(host, str) else "")
    if not candidates:
        raise OSError("not a loopback host")
    error: Optional[OSError] = None
    for addr in candidates:
        if not ipaddress.ip_address(addr).is_loopback:  # invariant, belt and braces
            raise OSError("not a loopback address")
        family = socket.AF_INET6 if ":" in addr else socket.AF_INET
        sock = None
        try:
            sock = socket.socket(family, socket.SOCK_STREAM)
            guard.attach(sock)
            sock.settimeout(guard.remaining())
            sock.connect((addr, port))
            return sock
        except OSError as exc:
            error = exc
            if sock is not None:
                sock.close()
    raise error if error is not None else OSError("no addresses")


class _LoopbackHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args, guard: _Guard, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = functools.partial(_loopback_connect, guard=guard)


@contextlib.contextmanager
def _open_loopback(request: urllib.request.Request, timeout: float) -> Iterator[Any]:
    """GET ``request`` with http.client directly: no urllib handlers, so no proxy from
    the environment, no redirect handling and no other schemes. The connection is closed
    on the way out."""
    guard = getattr(request, "_meshkit_guard", None)
    if guard is None:
        guard = _Guard(_now() + timeout)  # unreachable from OpenHopClient; keeps it safe
    parts = urlsplit(request.full_url)
    if parts.scheme != "http" or parts.port is None:
        raise OSError("not a loopback URL")
    conn = _LoopbackHTTPConnection(parts.hostname, parts.port, timeout=timeout, guard=guard)
    try:
        conn.request("GET", request.selector, headers=dict(request.header_items()))
        yield conn.getresponse()
    finally:
        conn.close()


# --- the client ----------------------------------------------------------------------


class _Secret:
    """Holds the token. Its repr and str are redacted, so it cannot leak through a repr of
    the client, ``vars()``, or a traceback that shows locals."""

    __slots__ = ("_value",)

    def __init__(self, value: str):
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "<redacted>"

    __str__ = __repr__

    def __reduce__(self):
        raise TypeError("not picklable")


def _check_allowed_paths(paths: Any) -> frozenset[str]:
    """The allowlist as a frozenset of exact ``str`` paths, or OpenHopError.

    Each path is ``/api/<segment>[/<segment>...]`` with lowercase segments, and none is
    under /api/auth (token management is never the service's business, even read-only).
    """
    if isinstance(paths, (str, bytes)) or not isinstance(paths, Iterable):
        raise OpenHopError("invalid allowed_paths")
    out = set()
    for path in paths:
        if (type(path) is not str or not _ALLOWED_PATH_RE.fullmatch(path)
                or path == _FORBIDDEN_PREFIX or path.startswith(_FORBIDDEN_PREFIX + "/")):
            raise OpenHopError("invalid allowed_paths")
        out.add(path)
    if not out:
        raise OpenHopError("invalid allowed_paths")
    return frozenset(out)


class OpenHopClient:
    """Blocking: call it from a thread. One request at a time per call; no shared state
    between calls, so concurrent calls from several threads are safe.

    ``allowed_paths`` is the plugin's own GET allowlist (R3). The convenience methods use
    STATS_PATH, ADVERTS_PATH and FILTERED_PACKETS_PATH; each must be in it to be used.
    """

    def __init__(self, base_url: str, token: str, *, allowed_paths: Iterable[str],
                 opener: Optional[Opener] = None):
        normalized = check_openhop_url(base_url)
        if normalized is None:
            raise OpenHopError("invalid openhop_url")
        if not validate_token(token):
            raise OpenHopError("invalid token")
        self.allowed_paths = _check_allowed_paths(allowed_paths)
        self.base_url = normalized
        self._token = _Secret(token)
        self._opener = opener or _open_loopback

    def __repr__(self) -> str:
        return f"OpenHopClient({self.base_url!r})"

    __str__ = __repr__

    def __reduce__(self):
        raise TypeError("not picklable")

    # ---------------------------------------------------------------- public API

    def get(self, path: str, **params: Any) -> Any:
        """GET ``path`` (one of ``allowed_paths``) and return the decoded payload: the
        ``data`` of openHop's ``{"success": true, "data": ...}`` envelope, or for
        /api/stats (which has no envelope in openHop 1.1.5) the object itself.

        Raises OpenHopAuthError on 401/403 and OpenHopError on anything else that fails.
        """
        if type(path) is not str or path not in self.allowed_paths:
            raise OpenHopError("path not allowed")  # R3: a programming error
        url = self.base_url + path
        query = _encode_params(params)
        if query:
            url += "?" + query
        result = self._fetch(url)
        if not isinstance(result, OpenHopError):
            result = _unwrap(path, result)  # rebinds: the body is no longer a local here
        if isinstance(result, OpenHopError):
            # Raised here, outside any except block: no context, and no frame below this
            # one (where the headers and the raw body were) is in its traceback.
            raise result
        return result

    def adverts(self, contact_type: str, hours: int) -> list[dict]:
        """Nodes of ``contact_type`` heard in the last ``hours``: openHop's rows, as dicts
        (any non-dict row is dropped)."""
        if type(contact_type) is not str or contact_type not in CONTACT_TYPES:
            raise OpenHopError("unknown contact type")
        if type(hours) is not int or hours < 1:
            raise OpenHopError("hours must be a positive integer")
        data = self.get(ADVERTS_PATH, contact_type=contact_type, hours=hours)
        if not isinstance(data, list):
            raise OpenHopError("unexpected response")
        return [row for row in data if isinstance(row, dict)]

    def stats(self) -> dict:
        """openHop's /api/stats (``version``, ``uptime_seconds`` and more)."""
        data = self.get(_STATS_PATH)
        if not isinstance(data, dict):
            raise OpenHopError("unexpected response")
        return data

    def group_text_packets(self, since_ts: float, limit: int,
                           end_ts: Optional[float] = None) -> list[dict]:
        """GRP_TXT packets openHop logged with ``since_ts <= timestamp <= end_ts``: GET
        /api/filtered_packets?type=5&start_timestamp=..[&end_timestamp=..]&limit=..

        ``limit`` is clamped to 1-1000. openHop answers ``ORDER BY timestamp DESC LIMIT n``,
        so a full page holds the NEWEST rows of the range, not the oldest: use
        iter_group_text() to read a range completely. Each row is openHop's packets row
        (``timestamp``, ``payload`` as hex, ``packet_hash``, ``rssi``, ``snr`` ...); any
        non-dict row is dropped. ``type=5`` is always sent.
        """
        since_ts = _timestamp(since_ts, "since_ts")
        if type(limit) is not int:
            raise OpenHopError("limit must be an integer")
        params: dict[str, Any] = {"type": PAYLOAD_TYPE_GRP_TXT, "start_timestamp": since_ts}
        if end_ts is not None:
            params["end_timestamp"] = _timestamp(end_ts, "end_ts")
        params["limit"] = min(max(limit, 1), PACKETS_LIMIT_MAX)
        data = self.get(FILTERED_PACKETS_PATH, **params)
        if not isinstance(data, list):
            raise OpenHopError("unexpected response")
        return [row for row in data if isinstance(row, dict)]

    # ---------------------------------------------------------------- transport

    def _fetch(self, url: str) -> Any:
        """The decoded JSON body, or an OpenHopError to raise (returned, not raised, so the
        caller's traceback never includes this frame or the request headers)."""
        request = urllib.request.Request(url, method="GET", headers={
            "X-API-Key": self._token.reveal(),
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        })
        guard = _Guard(_now() + HTTP_TIMEOUT_S)
        request._meshkit_guard = guard
        guard.start()  # armed before the opener: connect, headers and body all count
        error: Optional[OpenHopError] = None
        body = b""
        try:
            with self._opener(request, timeout=HTTP_TIMEOUT_S) as response:
                guard.remaining()
                error = _status_error(response)
                if error is None:
                    body = _read_bounded(response, guard)
        except Exception as exc:
            error = OpenHopError("timed out") if guard.fired else _error_for(exc)
        finally:
            guard.stop()
            del request
        if error is not None:
            return error
        try:
            return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return OpenHopError("invalid JSON")


def _timestamp(value: Any, name: str) -> float | int:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise OpenHopError(f"{name} must be a non-negative number")
    return value


def _encode_params(params: dict[str, Any]) -> str:
    """Query parameters: lowercase names, values int (not bool), finite float (as its
    repr, which round-trips exactly) or short printable str."""
    pairs = []
    for key, value in params.items():
        if not _PARAM_KEY_RE.fullmatch(key):
            raise OpenHopError("bad query parameter")
        if type(value) is int:
            value = str(value)
        elif type(value) is float and math.isfinite(value):
            value = repr(value)
        elif (type(value) is not str or len(value) > _PARAM_VALUE_MAX
              or not value.isprintable()):
            raise OpenHopError("bad query parameter")
        pairs.append((key, value))
    return urlencode(pairs, quote_via=quote)


def _status_error(response: Any) -> Optional[OpenHopError]:
    status = getattr(response, "status", None)
    if status is None:
        status = getattr(response, "code", None)
    if status == 200:
        return None
    return _http_error(status)


def _http_error(status: Any) -> OpenHopError:
    if type(status) is not int:
        return OpenHopError("bad response")
    if status in (401, 403):
        return OpenHopAuthError(f"HTTP {status}")
    if 300 <= status < 400:
        return OpenHopError(f"HTTP {status} (redirect refused)")
    return OpenHopError(f"HTTP {status}")


def _read_bounded(response: Any, guard: _Guard) -> bytes:
    """The body, at most HTTP_MAX_BYTES, read before the deadline. ``read1`` returns after
    one socket read (``read(n)`` could wait for n bytes from a trickling peer)."""
    length = getattr(response, "length", None)
    if type(length) is int and length > HTTP_MAX_BYTES:
        raise _TooLarge()
    read = getattr(response, "read1", None) or response.read
    body = bytearray()
    while True:
        guard.cap_timeouts()
        chunk = read(min(_CHUNK, HTTP_MAX_BYTES - len(body) + 1))
        guard.remaining()
        if not chunk:
            if getattr(response, "length", None):
                raise http.client.IncompleteRead(b"")
            return bytes(body)
        body.extend(chunk)
        if len(body) > HTTP_MAX_BYTES:
            raise _TooLarge()


class _TooLarge(Exception):
    pass


def _error_for(exc: BaseException) -> OpenHopError:
    """A fixed phrase for ``exc``; never its text (R4)."""
    if isinstance(exc, OpenHopError):
        return type(exc)(str(exc))  # a fresh one: no traceback into the request's frames
    if isinstance(exc, _TooLarge):
        return OpenHopError(f"response larger than {HTTP_MAX_BYTES} bytes")
    if isinstance(exc, urllib.error.HTTPError):  # from an injected urllib-style opener
        code = exc.code
        exc.close()
        return _http_error(code)
    if isinstance(exc, TimeoutError):  # socket.timeout is TimeoutError; before OSError
        return OpenHopError("timed out")
    if isinstance(exc, urllib.error.URLError):
        if isinstance(exc.reason, TimeoutError):
            return OpenHopError("timed out")
        return OpenHopError("connection failed")
    if isinstance(exc, http.client.HTTPException):
        return OpenHopError("bad response")
    if isinstance(exc, OSError):
        return OpenHopError("connection failed")
    return OpenHopError(f"request failed ({type(exc).__name__})")


def _unwrap(path: str, payload: Any) -> Any:
    """The payload's data, or an OpenHopError (returned, not raised: see get())."""
    if not isinstance(payload, dict):
        return OpenHopError("unexpected response")
    if "success" in payload:
        if payload["success"] is True and "data" in payload:
            return payload["data"]
        if payload["success"] is False:
            # openHop's own "error" text is not passed on: it can echo request details.
            return OpenHopError("openHop reported an error")
        return OpenHopError("unexpected response")
    if path == _STATS_PATH:
        if "error" in payload:
            return OpenHopError("openHop reported an error")
        return payload
    return OpenHopError("unexpected response")


# --- reading a time range completely ---------------------------------------------------

_sleep = time.sleep  # module-level so tests can skip the pauses


def iter_group_text(client: OpenHopClient, since_ts: float, *, limit: int = PACKETS_LIMIT_MAX,
                    pause_s: float = 0.0,
                    max_pages: Optional[int] = None) -> Iterator[list[dict]]:
    """Every GRP_TXT row openHop holds with ``timestamp >= since_ts``, in pages, oldest
    first overall and oldest first within each page.

    openHop sorts ``timestamp DESC LIMIT n``, so a plain "since cursor" poll returns only
    the newest ``limit`` rows and a cursor moved past them silently skips the older ones.
    This pages BACKWARDS instead: the first request has no ``end_timestamp`` (everything
    up to now), each next one sets ``end_timestamp`` to the oldest timestamp of the page
    before, until a page comes back with fewer than ``limit`` rows. Because the bound is
    inclusive (``<=``) the boundary rows come back again; rows are deduplicated across
    pages by ``packet_hash`` (by ``id`` when a row has none). Every row's ``timestamp``
    must be a number, else OpenHopError("unexpected response").

    All pages are fetched before the first is yielded (the oldest page is the last one
    fetched), so a failure part-way raises before anything is yielded and nothing is
    half-processed. ``max_pages`` bounds that: when the range needs more pages,
    OpenHopError("too many pages") is raised, again before anything is yielded; narrow the
    range (or raise the bound) rather than advance a cursor past rows never read.
    ``pause_s`` is slept between requests (a backfill uses 1 s).

    Cursor contract for callers: after processing everything yielded, set the next
    ``since_ts`` to (newest timestamp seen - 1.0) and drop rows whose ``packet_hash`` was
    already processed. The 1 s overlap re-reads rows logged out of order around the
    cursor; the dedupe makes that harmless. Limitation: if more than ``limit`` rows share
    one identical timestamp, only ``limit`` of them can be read (openHop has no tiebreak
    to page on); with float time.time() timestamps that does not happen in practice.
    """
    since_ts = _timestamp(since_ts, "since_ts")
    if type(limit) is not int:
        raise OpenHopError("limit must be an integer")
    limit = min(max(limit, 1), PACKETS_LIMIT_MAX)
    if type(pause_s) not in (int, float) or not math.isfinite(pause_s) or pause_s < 0:
        raise OpenHopError("pause_s must be a non-negative number")
    if max_pages is not None and (type(max_pages) is not int or max_pages < 1):
        raise OpenHopError("max_pages must be a positive integer")

    pages: list[list[dict]] = []
    seen: set = set()
    end_ts: Optional[float] = None
    fetched = 0
    while True:
        if max_pages is not None and fetched >= max_pages:
            raise OpenHopError("too many pages")
        if fetched and pause_s:
            _sleep(pause_s)
        rows = client.group_text_packets(since_ts, limit, end_ts=end_ts)
        fetched += 1
        fresh = []
        oldest: Optional[float] = None
        for row in rows:
            ts = row.get("timestamp")
            if type(ts) not in (int, float) or not math.isfinite(ts):
                raise OpenHopError("unexpected response")
            oldest = ts if oldest is None else min(oldest, ts)
            key = _row_key(row)
            if key is not None:
                if key in seen:
                    continue
                seen.add(key)
            fresh.append(row)
        if fresh:
            fresh.sort(key=lambda r: r["timestamp"])
            pages.append(fresh)
        if len(rows) < limit or oldest is None:
            break
        if end_ts is not None and oldest >= end_ts:
            # A full page all at one timestamp: step just below it or this never ends.
            end_ts = math.nextafter(float(oldest), -math.inf)
        else:
            end_ts = oldest
        if end_ts < since_ts:
            break
    for page in reversed(pages):
        yield page


def _row_key(row: dict) -> Optional[tuple]:
    packet_hash = row.get("packet_hash")
    if type(packet_hash) is str and packet_hash:
        return ("h", packet_hash)
    row_id = row.get("id")
    if type(row_id) is int:
        return ("i", row_id)
    return None
