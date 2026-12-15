import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from meshlens.constants import PLUGIN_ID

from openhop_fake import FakeOpenHop


@pytest.fixture
def openhop(tmp_path):
    """A fake plugin manager with this plugin registered; ``openhop.data`` is its data dir."""
    with FakeOpenHop(tmp_path / "state") as fake:
        fake.data = fake.add_plugin(PLUGIN_ID)
        yield fake


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # keep the test output quiet
        pass

    def do_GET(self):
        server = self.server
        parts = urlsplit(self.path)
        server.requests.append({"path": parts.path, "query": parse_qs(parts.query),
                                "headers": {k.lower(): v for k, v in self.headers.items()}})
        hang = server.hang.get(parts.path)
        if hang:
            server.release.wait(hang)  # a hanging openHop; release frees it
        if server.status != 200:
            return self._send(server.status, {"error": "Unauthorized"})
        if parts.path == "/api/stats":  # openHop 1.1.5: no envelope
            return self._send(200, {"version": "1.1.5", "uptime_seconds": 42})
        if parts.path == "/api/adverts_by_contact_type":
            ctype = parse_qs(parts.query).get("contact_type", [""])[0]
            rows = server.adverts.get(ctype, [])
            return self._send(200, {"success": True, "data": rows, "count": len(rows)})
        self._send(404, {"success": False, "error": "not found"})

    def _send(self, status, obj):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class FakeOpenHopHTTP(ThreadingHTTPServer):
    """openHop's HTTP API on 127.0.0.1, as far as Mesh Lens uses it. Test hooks: ``adverts``
    (contact type -> rows), ``status`` (answer every request with it, e.g. 401), ``hang``
    (path -> seconds to stall, until ``release`` is set), ``requests`` (path, query, and
    headers by lowercase name)."""

    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.requests: list[dict] = []
        self.adverts: dict[str, list[dict]] = {}
        self.status = 200
        self.hang: dict[str, float] = {}
        self.release = threading.Event()
        self.thread = threading.Thread(target=self.serve_forever,
                                       kwargs={"poll_interval": 0.05}, daemon=True)

    def handle_error(self, request, client_address):
        pass  # a client that gave up mid-response is expected

    @property
    def url(self) -> str:
        return "http://127.0.0.1:%d" % self.server_address[1]

    def paths(self) -> list[str]:
        return [r["path"] for r in self.requests]


@pytest.fixture
def openhop_http():
    """A fake openHop HTTP API; ``openhop_http.url`` goes in config.json's openhop_url."""
    server = FakeOpenHopHTTP()
    server.thread.start()
    try:
        yield server
    finally:
        server.release.set()
        server.shutdown()
        server.server_close()
