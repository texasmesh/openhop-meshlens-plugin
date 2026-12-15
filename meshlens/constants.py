"""Names and limits. See docs/CONTRACT.md."""

import re

PLUGIN_ID = "meshlens"          # must equal openhop-plugin.json "id"
DISPLAY_NAME = "Mesh Lens"

DEFAULT_GREETING = "Hello from Mesh Lens"
GREETING_MAX = 80
STATUS_EVERY_S_DEFAULT, STATUS_EVERY_S_RANGE = 30, (10, 3600)

CONFIG_POLL_S = 2.0
RUNTIME_HEARTBEAT_S = 5.0
CMD_MAX_AGE_S, CMD_MAX_FUTURE_S = 600.0, 120.0
MAILBOX_RESULTS_KEPT, MAILBOX_PROCESSED_KEPT = 50, 200
CMD_ID_RE = re.compile(r"^c-([0-9]{13})-[a-z0-9]{1,16}$")


# ---- Mesh Lens (docs/DESIGN.md, Revision 1) ----
DEFAULT_OPENHOP_URL = "http://127.0.0.1:8000"
POLL_MINUTES_DEFAULT, POLL_MINUTES_RANGE = 5, (1, 60)
REFRESH_MIN_S = 30.0
CONTACT_TYPES = ("Repeater", "Chat Node", "Room Server", "Sensor")
TRAIL_TYPES_DEFAULT = ("Repeater", "Room Server")       # R9
COMPANION_TRAIL_DAYS = 7
TOKEN_FILE = "openhop_token"                              # R2, mode 0600
TOKEN_NAME_PREFIX = "Mesh Lens plugin (meshlens)"         # R11
ALLOWED_GET_PATHS = ("/api/adverts_by_contact_type",      # R3
                     "/api/adverts_count_by_contact_type", "/api/stats")
HTTP_TIMEOUT_S, HTTP_MAX_BYTES = 10.0, 8 * 1024 * 1024    # R5
POLL_HOURS = 720                                          # adverts heard in the last 30 days
NAME_MAX = 32                                             # R7
NODES_SEEN_MAX, POSITIONS_PER_NODE_MAX = 50_000, 500      # R10
POSITIONS_KEEP_DAYS, CENSUS_KEEP_DAYS = 90, 400
POSITION_MIN_MOVE_M = 50.0
COLLISION_WINDOW_DAYS, COLLISION_ACTIVE_DAYS, COLLISION_GROUPS_MAX = 30, 7, 200
MAP_WINDOW_DAYS, MAP_NODES_MAX = 30, 2000
CENSUS_RUNTIME_DAYS = 90
PAGE_LIMIT_MAX = 200
RESULT_MAX_BYTES = 256 * 1024
PUBKEY_RE = re.compile(r"^[0-9a-f]{64}$")
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{20,200}")           # R2a; use fullmatch, never match
TOKEN_LIKE_MIN = 32                                       # token_like_in: shorter is not flagged
TOKEN_FILE_MAX_BYTES = 4096
STORE_FILE = "meshlens.db"
MANAGER_CHECK_S = 30.0
UNREACHABLE_BACKOFF_S = 60.0                              # doubles, capped at the poll interval

# runtime.json is rewritten every heartbeat (SD cards on a Pi): keep mailbox results small
# and short-lived. The page reads a result within seconds of it appearing.
MAILBOX_RESULTS_MAX_BYTES = 512 * 1024
MAILBOX_RESULT_TTL_S = 300.0
