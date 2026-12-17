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
ALLOWED_GET_PATHS = ("/api/adverts_by_contact_type",      # R3, plus L9
                     "/api/adverts_count_by_contact_type", "/api/stats",
                     "/api/filtered_packets", "/api/packet_by_hash", "/api/neighbor_scopes")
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

# ---- Channels and Regions (DESIGN.md Revisions 3-4) ----
PAYLOAD_ADVERT, PAYLOAD_GRP_TXT = 4, 5
ROUTE_TRANSPORT_FLOOD = 0
# Channels whose key is fixed and well known rather than derived from a hashtag name.
# MeshCore's default "Public" channel (hash byte 0x11) can never be found by trying names.
FIXED_KEY_CHANNELS = {"Public": bytes.fromhex("8b3387e9c5cdea6ac9e5edbaa115cd72")}
BUILTIN_CHANNELS = ("Public", "#test", "#bot", "#emergency", "#weather", "#wardriving",
                    "#general", "#local")
CHANNEL_NAME_RE = re.compile(r"^#[A-Za-z0-9_-]{1,31}$")       # N1 (was L2's lowercase)
REGION_NAME_RE = re.compile(r"^#?[a-z0-9_-]{1,30}$")          # L6
PACKET_HASH_RE = re.compile(r"^[0-9a-f]{16}$")                 # L7
CANDIDATES_MAX, CANDIDATES_NEW_PER_POLL, OPERATOR_NAMES_MAX = 1000, 50, 100   # L3
CONFIRMATIONS_NEEDED = 2                                       # L5
RETEST_MIN_S, RETEST_PAGES_MAX, RETEST_PAGE = 3600.0, 20, 1000 # L4
RETEST_WINDOW_DAYS, RETEST_PAUSE_S = 31, 1.0
SCOPES_PER_NEIGHBOUR_MAX, REGION_CANDIDATES_MAX = 16, 64       # L6
SAMPLES_PER_POLL = 20                                          # L7
MASK_LEN = 16                                                  # L2
CHANNEL_LIST_MAX, CHANNEL_DAYS_RUNTIME = 256, 30
SEEN_KEEP_DAYS = 31

# ---- Channels and Regions: service internals (not in the page contract) ----
PACKETS_LIMIT_MAX = 1000                  # L9: filtered_packets limit
PACKET_TYPES_ALLOWED = (PAYLOAD_ADVERT, PAYLOAD_GRP_TXT)   # L9: the only `type` values sent
POLL_BACKFILL_S = 86400.0                 # the first poll (or one after a long gap) reads 24 h
POLL_PAGES_MAX = 20                       # pages of 1000 per type per poll
POLL_FALLBACK_S = 600.0                   # when 24 h is more than POLL_PAGES_MAX pages
PAYLOAD_HEX_MAX = 2 * 255                 # a MeshCore payload is < 256 bytes
RAW_PACKET_HEX_MAX = 2 * 512
NEIGHBOURS_MAX = 2000                     # neighbour_scopes rows read per poll
CURSOR_HASHES_MAX = 2000                  # packet hashes kept for the 1 s cursor overlap
REGION_DAYS_KEEP, SCOPED_DAYS_KEEP, CHANNEL_DAYS_KEEP = 400, 400, 400

# ---- More channel names (DESIGN.md Revision 5, N1-N6) ----
CHANNEL_TABLE_FILE = "channel_table.json"   # meshlens/data/, from scripts/make_channel_table.py
CHANNEL_TABLE_VERSION = 1
SAMPLES_PER_HASH, SAMPLES_KEEP_S = 8, 7 * 86400.0             # N5: in process memory only
SEARCH_VERSION = 1           # N4: a change restarts the short-name search from scratch
SEARCH_ALPHABET_4 = "abcdefghijklmnopqrstuvwxyz0123456789"    # #[a-z0-9]{1,4}
SEARCH_ALPHABET_5 = SEARCH_ALPHABET_4 + "-_"                  # #[a-z0-9-_]{5}
SEARCH_SLICE_S = 0.2         # N4: one slice of work at most this long ...
SEARCH_DUTY = 0.25           # ... then a sleep so the search uses <= 25 % of one core
SEARCH_IDLE_S = 30.0         # nothing to search for (no unnamed hash with samples): wait
SEARCH_SAVE_S = 60.0         # the cursor is saved at most this often (SD card writes)

# ---- Finding names with no outside help (DESIGN.md Revision 6, N7-N11) ----
SAMPLES_BACKFILL_S = SAMPLES_KEEP_S       # N7: at start-up, the last 7 days fill the samples ...
BACKFILL_PAGE, BACKFILL_PAGES_MAX = 1000, 20   # ... paged backwards like the retest (L4)
BACKFILL_PAUSE_S = 1.0
SEARCH_ALPHABET_6 = SEARCH_ALPHABET_4     # N9: #[a-z0-9]{6} after the 5-character names
RESWEEP_S = 3600.0           # N8: list, region, dictionary and compound names meet new samples
                             # at most this often (new names meet the samples at once)
WORDS_FILE = "words.txt.gz"  # N10: meshlens/data/, from scripts/make_channel_table.py
WORDS_VERSION = 1
TOKENS_FILE = "tokens.txt"   # N11: meshlens/data/, curated place tokens and mesh pieces
COMPOUND_JOINERS = ("", "-", "_")
