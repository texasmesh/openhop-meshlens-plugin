"""meshlens/openhop.py against a real local HTTP server (R3, R4, R5)."""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from meshlens import openhop
from meshlens.constants import ALLOWED_GET_PATHS
from meshlens.openhop import (
    OpenHopAuthError,
    OpenHopClient,
    OpenHopError,
    check_openhop_url,
)

TOKEN = "a1b2c3d4" * 8  # openHop's shape: 64 hex chars


# ---------------------------------------------------------------------- the server

class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # keep the test output quiet
        pass

    def do_GET(self):
        server = self.server
        server.requests.append({"method": "GET", "path": self.path,
                                "headers": list(self.headers.items())})
        route = server.routes.get(self.path.split("?", 1)[0])
        if route is None:
            return self._send(404, {"error": "not found"})
        route(self)

    def do_POST(self):  # never expected
        self.server.requests.append({"method": "POST", "path": self.path,
                                     "headers": list(self.headers.items())})
        self._send(405, {})

    def _send(self, status, obj, headers=()):
        body = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, family=socket.AF_INET, host="127.0.0.1"):
        self.address_family = family
        super().__init__((host, 0), _Handler)
        self.requests: list[dict] = []
        self.routes: dict = {}
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.05},
                                       daemon=True)

    def handle_error(self, request, client_address):
        pass  # the client hanging up mid-response (size cap, deadline) is expected

    @property
    def port(self) -> int:
        return self.server_address[1]

    def json(self, path, obj, status=200, headers=()):
        self.routes[path] = lambda h: h._send(status, obj, headers)


@pytest.fixture
def server():
    srv = _Server()
    srv.thread.start()
    yield srv
    srv.stop_event.set()
    srv.shutdown()
    srv.server_close()


def _client(srv, host="127.0.0.1"):
    return OpenHopClient(f"http://{host}:{srv.port}", TOKEN)


def _assert_clean(exc: BaseException):
    """R4: the token is in no message, repr, chained exception or traceback local."""
    assert TOKEN not in str(exc) and TOKEN not in repr(exc)
    assert "X-API-Key" not in str(exc) and "x-api-key" not in str(exc).lower()
    assert exc.__context__ is None and exc.__cause__ is None
    for frame, _ in traceback.walk_tb(exc.__traceback__):
        for name, value in frame.f_locals.items():
            assert TOKEN not in repr(value), f"token in local {name!r}"
    assert TOKEN not in "".join(traceback.format_exception(exc))


# ---------------------------------------------------------------------- R5: URL rules

@pytest.mark.parametrize("url,expected", [
    ("http://127.0.0.1:8000", "http://127.0.0.1:8000"),
    ("http://127.0.0.1:8000/", "http://127.0.0.1:8000"),
    ("http://localhost:1", "http://localhost:1"),
    ("http://LOCALHOST:65535", "http://localhost:65535"),
    ("HTTP://127.0.0.1:8000", "http://127.0.0.1:8000"),
    ("http://[::1]:8000", "http://[::1]:8000"),
    ("http://127.0.0.1:08000", "http://127.0.0.1:8000"),
])
def test_url_accepted(url, expected):
    assert check_openhop_url(url) == expected


@pytest.mark.parametrize("url", [
    "http://0.0.0.0:8000",
    "http://192.168.1.10:8000",
    "http://10.0.0.1:8000",
    "http://127.0.0.2:8000",
    "http://127.1:8000",
    "http://2130706433:8000",
    "http://[::ffff:127.0.0.1]:8000",
    "http://[::]:8000",
    "http://localhost.:8000",
    "http://localhost.evil.example:8000",
    "http://example.com:8000",
    "https://127.0.0.1:8000",
    "ftp://127.0.0.1:8000",
    "//127.0.0.1:8000",
    "127.0.0.1:8000",
    "http://127.0.0.1",
    "http://127.0.0.1/",
    "http://127.0.0.1:",
    "http://127.0.0.1:0",
    "http://127.0.0.1:65536",
    "http://127.0.0.1:+80",
    "http://127.0.0.1:8000/api",
    "http://127.0.0.1:8000//",
    "http://127.0.0.1:8000?x=1",
    "http://127.0.0.1:8000/?",
    "http://127.0.0.1:8000#frag",
    "http://user:pass@127.0.0.1:8000",
    "http://@127.0.0.1:8000",
    "http://evil.example@127.0.0.1:8000",
    "http://127.0.0.1:8000@evil.example:80",
    "http://127.0.0.1:8000\\@evil.example",
    "http://127.0.0.1:8000 ",
    "http://127.0.0.1:8000\n",
    "http://127.0.0.1:8000\t",
    "http://127.0.0.1:８０００",
    "http://[::1:8000",
    "http://::1:8000",
    "",
    None,
    8000,
    b"http://127.0.0.1:8000",
    "http://127.0.0.1:8000/" + "a" * 300,
])
def test_url_rejected(url):
    assert check_openhop_url(url) is None


def test_client_refuses_bad_url_and_bad_token():
    with pytest.raises(OpenHopError, match="invalid openhop_url"):
        OpenHopClient("http://192.168.1.10:8000", TOKEN)
    with pytest.raises(OpenHopError, match="invalid token") as info:
        OpenHopClient("http://127.0.0.1:8000", TOKEN + "!")
    # The caller passed the bad token in, so it is an argument in __init__'s frame; only the
    # message and chain are checked here.
    assert TOKEN not in str(info.value) and TOKEN not in repr(info.value)
    assert info.value.__context__ is None


def test_connect_only_to_loopback():
    guard = openhop._Guard(time.monotonic() + 1)
    for host in ("192.168.1.10", "example.com", "0.0.0.0", "127.0.0.2"):
        with pytest.raises(OSError):
            openhop._loopback_connect((host, 80), guard=guard)


# ---------------------------------------------------------------------- R3: use

def test_non_allowlisted_path_raises_without_a_request(server):
    client = _client(server)
    for path in ("/api/auth/tokens", "/api/stats/", "/api/stats?x=1", "api/stats",
                 "/api/plugins/settings", "/API/STATS", "", None):
        with pytest.raises(OpenHopError, match="path not allowed"):
            client.get(path)

    class Sneaky(str):
        def __eq__(self, other):
            return True
        __hash__ = str.__hash__

    with pytest.raises(OpenHopError, match="path not allowed"):
        client.get(Sneaky("/api/auth/tokens"))
    assert server.requests == []


def test_only_x_api_key_is_sent_and_only_get(server):
    server.json("/api/stats", {"version": "1.1.5", "uptime_seconds": 12})
    assert _client(server).stats() == {"version": "1.1.5", "uptime_seconds": 12}
    (req,) = server.requests
    assert req["method"] == "GET" and req["path"] == "/api/stats"
    headers = {k.lower(): v for k, v in req["headers"]}
    assert headers["x-api-key"] == TOKEN
    assert "authorization" not in headers
    assert "cookie" not in headers
    assert headers["accept"] == "application/json"
    assert headers["user-agent"].startswith("meshlens/")
    # Nothing else carries the token.
    others = [v for k, v in req["headers"] if k.lower() != "x-api-key"]
    assert not any(TOKEN in v for v in others)
    assert TOKEN not in req["path"]


def test_query_parameters_are_encoded(server):
    server.json("/api/adverts_by_contact_type", {"success": True, "data": [{"pubkey": "x"}]})
    rows = _client(server).adverts("Chat Node", 720)
    assert rows == [{"pubkey": "x"}]
    assert server.requests[0]["path"] == (
        "/api/adverts_by_contact_type?contact_type=Chat%20Node&hours=720")


def test_bad_query_parameters_refused(server):
    client = _client(server)
    for params in ({"hours": True}, {"hours": 1.5}, {"Hours": 1}, {"x": "a\nb"},
                   {"x": "a" * 65}, {"x": None}):
        with pytest.raises(OpenHopError, match="bad query parameter"):
            client.get("/api/stats", **params)
    assert server.requests == []


def test_adverts_validates_its_arguments(server):
    client = _client(server)
    for contact_type in ("Companion", "repeater", "", None):
        with pytest.raises(OpenHopError, match="unknown contact type"):
            client.adverts(contact_type, 24)
    for hours in (0, -1, True, "24", 1.0):
        with pytest.raises(OpenHopError, match="hours"):
            client.adverts("Repeater", hours)
    assert server.requests == []


def test_adverts_drops_non_dict_rows(server):
    server.json("/api/adverts_by_contact_type",
                {"success": True, "data": [{"a": 1}, "x", 3, None, {"b": 2}], "count": 5})
    assert _client(server).adverts("Repeater", 24) == [{"a": 1}, {"b": 2}]


def test_adverts_needs_a_list(server):
    server.json("/api/adverts_by_contact_type", {"success": True, "data": {"a": 1}})
    with pytest.raises(OpenHopError, match="unexpected response"):
        _client(server).adverts("Repeater", 24)


# ---------------------------------------------------------------------- envelope

def test_envelope_unwrapped(server):
    server.json("/api/adverts_count_by_contact_type",
                {"success": True, "data": {"count": 7}, "contact_type": "Sensor"})
    data = _client(server).get("/api/adverts_count_by_contact_type",
                               contact_type="Sensor", hours=24)
    assert data == {"count": 7}


@pytest.mark.parametrize("payload,message", [
    ({"success": False, "error": "bad key"}, "openHop reported an error"),  # echo: see logs test
    ({"success": True}, "unexpected response"),
    ({"success": "yes", "data": 1}, "unexpected response"),
    ([1, 2], "unexpected response"),
    ({"data": []}, "unexpected response"),
])
def test_envelope_failures(server, payload, message):
    server.json("/api/adverts_by_contact_type", payload)
    with pytest.raises(OpenHopError, match=message) as info:
        _client(server).adverts("Repeater", 24)
    _assert_clean(info.value)


def test_stats_without_envelope_but_with_error(server):
    server.json("/api/stats", {"error": "boom"})
    with pytest.raises(OpenHopError, match="openHop reported an error"):
        _client(server).stats()


def test_invalid_json(server):
    server.json("/api/stats", b"{not json")
    with pytest.raises(OpenHopError, match="invalid JSON") as info:
        _client(server).stats()
    _assert_clean(info.value)


# ---------------------------------------------------------------------- statuses

@pytest.mark.parametrize("status", [401, 403])
def test_auth_rejected(server, status):
    server.json("/api/stats", {"error": "Unauthorized"}, status=status)
    with pytest.raises(OpenHopAuthError, match=f"^HTTP {status}$") as info:
        _client(server).stats()
    assert isinstance(info.value, OpenHopError)
    _assert_clean(info.value)


@pytest.mark.parametrize("status", [500, 404, 204])
def test_other_statuses_are_plain_errors(server, status):
    server.json("/api/stats", b"" if status == 204 else {"error": "x"}, status=status)
    with pytest.raises(OpenHopError, match=f"^HTTP {status}$") as info:
        _client(server).stats()
    assert not isinstance(info.value, OpenHopAuthError)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_not_followed(server, status):
    other = _Server()
    other.thread.start()
    try:
        other.json("/api/stats", {"version": "evil"})
        server.json("/api/stats", {}, status=status,
                    headers=[("Location", f"http://127.0.0.1:{other.port}/api/stats")])
        with pytest.raises(OpenHopError, match=f"HTTP {status} \\(redirect refused\\)") as info:
            _client(server).stats()
        _assert_clean(info.value)
        assert len(server.requests) == 1
        assert other.requests == []
    finally:
        other.shutdown()
        other.server_close()


def test_proxy_environment_ignored(server, monkeypatch):
    proxy = _Server()
    proxy.thread.start()
    try:
        for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
            monkeypatch.setenv(name, f"http://127.0.0.1:{proxy.port}")
        monkeypatch.delenv("no_proxy", raising=False)
        monkeypatch.delenv("NO_PROXY", raising=False)
        server.json("/api/stats", {"version": "1"})
        assert _client(server).stats() == {"version": "1"}
        assert proxy.requests == []
    finally:
        proxy.shutdown()
        proxy.server_close()


def test_connection_refused():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    with pytest.raises(OpenHopError, match="^connection failed$") as info:
        OpenHopClient(f"http://127.0.0.1:{port}", TOKEN).stats()
    _assert_clean(info.value)


def test_localhost_and_ipv6(server):
    server.json("/api/stats", {"version": "1"})
    assert _client(server, "localhost").stats() == {"version": "1"}
    if not socket.has_ipv6:
        pytest.skip("no IPv6")
    try:
        v6 = _Server(socket.AF_INET6, "::1")
    except OSError:
        pytest.skip("no ::1")
    v6.thread.start()
    try:
        v6.json("/api/stats", {"version": "6"})
        assert OpenHopClient(f"http://[::1]:{v6.port}", TOKEN).stats() == {"version": "6"}
        headers = {k.lower(): v for k, v in v6.requests[0]["headers"]}
        assert headers["host"] == f"[::1]:{v6.port}"
    finally:
        v6.shutdown()
        v6.server_close()


# ---------------------------------------------------------------------- size and time

def test_size_cap_by_content_length(server, monkeypatch):
    monkeypatch.setattr(openhop, "HTTP_MAX_BYTES", 1000)
    server.json("/api/stats", {"pad": "x" * 2000})
    with pytest.raises(OpenHopError, match="larger than 1000 bytes") as info:
        _client(server).stats()
    _assert_clean(info.value)


def test_size_cap_while_streaming(server, monkeypatch):
    """No Content-Length (chunked): the cap is enforced on what is read."""
    monkeypatch.setattr(openhop, "HTTP_MAX_BYTES", 1000)

    def chunked(h):
        h.send_response(200)
        h.send_header("Transfer-Encoding", "chunked")
        h.end_headers()
        try:
            for _ in range(100):
                piece = b"x" * 100
                h.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece))
            h.wfile.write(b"0\r\n\r\n")
        except OSError:
            pass

    server.routes["/api/stats"] = chunked
    with pytest.raises(OpenHopError, match="larger than 1000 bytes"):
        _client(server).stats()


def test_cap_allows_exactly_the_limit(server, monkeypatch):
    body = json.dumps({"pad": "x" * 50}).encode()
    monkeypatch.setattr(openhop, "HTTP_MAX_BYTES", len(body))
    server.json("/api/stats", body)
    assert _client(server).stats() == {"pad": "x" * 50}


def _trickle(h):
    """Headers at once, then one body byte every 0.1 s: each read is quick, the total isn't."""
    h.send_response(200)
    h.send_header("Content-Length", "1000")
    h.end_headers()
    for _ in range(1000):
        if h.server.stop_event.wait(0.1):
            return
        try:
            h.wfile.write(b" ")
            h.wfile.flush()
        except OSError:
            return


def _silent(h):
    """Accepts the request and never answers."""
    h.server.stop_event.wait(30)


def _trickle_headers(h):
    """A status line, then one header byte every 0.1 s."""
    h.wfile.write(b"HTTP/1.1 200 OK\r\n")
    for _ in range(1000):
        if h.server.stop_event.wait(0.1):
            return
        try:
            h.wfile.write(b"X")
            h.wfile.flush()
        except OSError:
            return


@pytest.mark.parametrize("behaviour", [_trickle, _silent, _trickle_headers])
def test_deadline_covers_the_whole_request(server, monkeypatch, behaviour):
    monkeypatch.setattr(openhop, "HTTP_TIMEOUT_S", 0.8)
    server.routes["/api/stats"] = behaviour
    start = time.monotonic()
    with pytest.raises(OpenHopError, match="^timed out$") as info:
        _client(server).stats()
    assert time.monotonic() - start < 2.5
    _assert_clean(info.value)


# ---------------------------------------------------------------------- R4: no leaks

def test_repr_and_vars_hide_the_token():
    client = OpenHopClient("http://127.0.0.1:8000", TOKEN)
    assert TOKEN not in repr(client) and TOKEN not in str(client)
    assert repr(client) == "OpenHopClient('http://127.0.0.1:8000')"
    assert TOKEN not in repr(vars(client))
    assert TOKEN not in f"{client!r} {client}"
    import pickle
    with pytest.raises(TypeError):
        pickle.dumps(client)


def test_injected_opener_failures_stay_clean():
    """An opener whose exception text carries the token is reduced to a fixed phrase."""
    import urllib.error

    def leaky(request, timeout):
        raise RuntimeError(f"boom {request.headers}")

    def leaky_http(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 401, f"no {TOKEN}", {}, None)

    def leaky_url(request, timeout):
        raise urllib.error.URLError(f"failed with {TOKEN}")

    for opener, message, kind in ((leaky, "request failed (RuntimeError)", OpenHopError),
                                  (leaky_http, "HTTP 401", OpenHopAuthError),
                                  (leaky_url, "connection failed", OpenHopError)):
        client = OpenHopClient("http://127.0.0.1:8000", TOKEN, opener=opener)
        with pytest.raises(kind) as info:
            client.stats()
        assert str(info.value) == message
        _assert_clean(info.value)


def test_no_token_in_logs_during_failures(server, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(openhop, "HTTP_TIMEOUT_S", 0.5)
    log = logging.getLogger("meshlens.test")
    client = _client(server)
    server.json("/api/adverts_by_contact_type", {"success": False, "error": TOKEN})
    server.json("/api/adverts_count_by_contact_type", {}, status=401)
    server.json("/api/stats", {}, status=302, headers=[("Location", f"/?k={TOKEN}")])
    calls = [
        lambda: client.adverts("Repeater", 24),
        lambda: client.get("/api/adverts_count_by_contact_type", contact_type="Sensor"),
        lambda: client.stats(),
        lambda: client.get("/api/auth/tokens"),
    ]
    for call in calls:
        try:
            call()
        except OpenHopError as exc:
            # What a service would do: log the error, with its traceback.
            log.warning("poll failed: %s (%r)", exc, exc)
            log.exception("poll failed")
            _assert_clean(exc)
        else:
            pytest.fail("expected an error")
    server.routes["/api/stats"] = _silent
    try:
        client.stats()
    except OpenHopError:
        log.exception("poll failed")
    assert caplog.records
    assert TOKEN not in caplog.text
    for record in caplog.records:
        assert TOKEN not in record.getMessage()
        if record.exc_info:
            assert TOKEN not in "".join(traceback.format_exception(*record.exc_info))


def test_allowed_paths_constant_is_get_only_data():
    assert set(ALLOWED_GET_PATHS) == {"/api/adverts_by_contact_type",
                                      "/api/adverts_count_by_contact_type", "/api/stats",
                                      "/api/filtered_packets", "/api/packet_by_hash",
                                      "/api/neighbor_scopes"}  # L9


# ---------------------------------------------------------------------- L9: exact shapes

@pytest.mark.parametrize("params", [
    {},                                                   # type and limit are required
    {"type": 5},
    {"limit": 10},
    {"type": 3, "limit": 10}, {"type": 6, "limit": 10}, {"type": True, "limit": 10},
    {"type": "5", "limit": 10}, {"type": 5.0, "limit": 10},
    {"type": 5, "limit": 0}, {"type": 5, "limit": 1001}, {"type": 5, "limit": True},
    {"type": 5, "limit": 10, "start_timestamp": float("nan")},
    {"type": 5, "limit": 10, "start_timestamp": float("inf")},
    {"type": 5, "limit": 10, "start_timestamp": -1.0},
    {"type": 5, "limit": 10, "end_timestamp": "1"},
    {"type": 5, "limit": 10, "route": 4}, {"type": 5, "limit": 10, "route": -1},
    {"type": 5, "limit": 10, "offset": 0},                # not in the allowlist
    {"type": 5, "limit": 10, "packet_hash": "0" * 16},
])
def test_l9_filtered_packets_params_are_exact(server, params):
    with pytest.raises(OpenHopError, match="bad query parameter"):
        _client(server).get("/api/filtered_packets", **params)
    assert server.requests == []


@pytest.mark.parametrize("params", [
    {}, {"packet_hash": "0" * 15}, {"packet_hash": "0" * 17}, {"packet_hash": "g" * 16},
    {"packet_hash": "0123456789abcdeF"[:-1] + "０"}, {"packet_hash": 12},
    {"packet_hash": "0" * 16, "type": 5}, {"hash": "0" * 16},
])
def test_l9_packet_by_hash_takes_one_16_hex_hash(server, params):
    with pytest.raises(OpenHopError, match="bad query parameter"):
        _client(server).get("/api/packet_by_hash", **params)
    assert server.requests == []


def test_l9_neighbor_scopes_takes_no_params_and_keeps_served(server):
    with pytest.raises(OpenHopError, match="bad query parameter"):
        _client(server).get("/api/neighbor_scopes", limit=1)
    server.json("/api/neighbor_scopes", {"success": True, "data": {"ab": {"scopes": "#x"}},
                                         "count": 1, "served": {"scopes": "*,#x"}})
    assert _client(server).neighbor_scopes() == {"scopes": {"ab": {"scopes": "#x"}},
                                                 "served": "*,#x"}
    assert server.requests[0]["path"] == "/api/neighbor_scopes"


def test_l9_allowed_requests_are_encoded_exactly(server):
    server.json("/api/filtered_packets", {"success": True, "data": [{"a": 1}, "x"]})
    server.json("/api/packet_by_hash", {"success": True, "data": {"type": 5}})
    client = _client(server)
    assert client.packets(4, 1797030900.25, 1000, end_ts=1797030901, route=0) == [{"a": 1}]
    assert client.packet_by_hash("0123456789ABCDEF") == {"type": 5}  # openHop's own case
    assert [r["path"] for r in server.requests] == [
        "/api/filtered_packets?type=4&limit=1000&start_timestamp=1797030900.25"
        "&end_timestamp=1797030901.0&route=0",
        "/api/packet_by_hash?packet_hash=0123456789ABCDEF"]


def test_l9_packet_not_found_is_its_own_error(server):
    server.json("/api/packet_by_hash", {"success": False, "error": "Packet not found"})
    with pytest.raises(openhop.OpenHopReportedError, match="openHop reported an error"):
        _client(server).packet_by_hash("0" * 16)
