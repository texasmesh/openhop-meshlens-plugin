# Mesh Lens: design (draft for threat model)

Mesh Lens is a receive-only openHop Repeater plugin that shows what the repeater's
radio has heard about the mesh. It never transmits and runs no companion. It reads
openHop's own stored data through openHop's HTTP API with an API token.

Repo: `texasmesh/openhop-meshlens-plugin` (made from `openhop-plugin-starter`), plugin id
`meshlens`. 1.0 has four features; Channel Discovery, Region Inspector, Packet Inspector
and Etiquette Coach come in 1.1 and later.

## 1.0 features

| Feature | What the operator sees | Source |
|---|---|---|
| **New Node Log** | Nodes first heard today / this week / since install, newest first, with type, name, position, first and last seen | openHop adverts (`first_seen`) + our own first-seen record (openHop prunes adverts after 31 days, which would reset `first_seen`) |
| **Mesh Census** | Counts of repeaters, companions, room servers and sensors heard in the last 24 h, with daily history charts | openHop adverts by contact type; our own daily snapshots (openHop keeps no history) |
| **Hop-Hash Collisions** | Repeaters whose public-key prefix collides at 1, 2 or 3 bytes (the path-hash sizes), so routes through them are ambiguous, with "active in the last 7 days" marked | openHop adverts (repeater pubkeys) |
| **GPS Map** | Nodes with positions on a map, with movement trails for nodes whose position changes | openHop adverts (latest position) + our own position history |

## openHop data used (openHop 1.1.5)

- `GET /api/adverts_by_contact_type?contact_type=<t>&hours=<h>&limit=&offset=`: rows of
  `{pubkey, node_name, is_repeater, contact_type, latitude, longitude, first_seen, last_seen,
  rssi, snr, advert_count, route_type, zero_hop}`. One row per node; pruned after
  `sqlite_cleanup_days` (default 31).
- `GET /api/adverts_count_by_contact_type?contact_type=&hours=`.
- `GET /api/stats` for `uptime_seconds` and `version` (shown in a status line).
- No packets or WebSocket in 1.0.

## Architecture

```
plugin page (browser, admin session) ──Connect: POST /api/auth/tokens──▶ openHop
        │  saves token into plugin config (POST /api/plugins/settings)
        ▼
config.json ──poll 2 s──▶ meshlens service ──Bearer token, HTTP to 127.0.0.1──▶ openHop /api/*
                               │  every 5 min: adverts per contact type
                               ▼
                      meshlens.db (SQLite in the plugin data dir):
                        nodes_seen (pubkey, first_seen_ours), census (day, type, count),
                        positions (pubkey, ts, lat, lon when changed)
                               │
                      runtime.json ◀── summaries for the page (no token, ever)
```

- **Service**: the starter's service, extended with an openHop client (`meshlens/openhop.py`:
  REST with `Authorization: Bearer <token>`, base URL `openhop_url`, default
  `http://127.0.0.1:8000`, timeouts, size caps), a poller (every `poll_minutes`, default 5,
  range 1-60), the store, and analytics (collisions computed on each poll).
- **Page**: tabs New nodes, Census, Collisions, Map, Settings. Tables come from
  runtime.json summaries; larger lists via `_cmd` queries (paged), as in OpenBot.
- **Retention** of our own data: census 400 days, positions 90 days, nodes_seen forever
  (tiny), configurable later.

## Token lifecycle (the thing to threat-model)

1. **Connect** (page, admin signed in): `POST /api/auth/tokens {"name": "Mesh Lens plugin"}`
   returns `{token_id, token}`. The page writes `openhop_api: {token, token_id}` into Mesh
   Lens's config via `POST /api/plugins/settings`, then never shows the token again.
2. **Use**: the service reads the token from config.json and calls only the GET endpoints
   above on `openhop_url`.
3. **Disconnect** (page): `DELETE /api/auth/tokens/<token_id>`, then the token is cleared from config.
4. **Uninstall without Disconnect**: the token stays valid in openHop (and in the deleted
   or kept data dir). Open question.
5. **Rotate**: not in 1.0. Open question.

Facts that shape the risk: openHop API tokens are administrator-equivalent (openHop
docs/plugins.md). Plugins aren't sandboxed, run as the same OS user and can read each
other's data dirs and openHop's unauthenticated plugin-manager socket. The plugin page is
same-origin with openHop's admin UI, so XSS on it = admin takeover. Node names come from
the mesh (attacker-controlled). `GET /api/plugins/settings?id=meshlens` returns the config,
token included, to any signed-in admin.

## Open questions for the threat model

1. Where and how should the token be stored (config.json vs a separate 0600 file the page
   can't read back), and does it matter given same-user plugins?
2. Can we narrow the token's power at all, or only detect misuse? (openHop has no scopes.)
3. Uninstall without Disconnect: is a dangling admin token acceptable, and what can we do
   (a startup self-check, a prominent warning, revoke-on-disable)?
4. GPS Map tiles: OpenStreetMap tiles (CSP `img-src` allows the tile host; leaks the admin's
   IP and viewed area to OSM) vs no tiles (coordinates on a plain grid, plus links out).
5. Anything else about mesh-sourced strings, the openhop_url setting (SSRF with an admin
   token attached), or the `_cmd` query surface.

---

## Revision 1: decisions after the threat model (these override the draft above)

**Data source (owner's decision):** keep the openHop API token. (The threat model's
alternative, reading openHop's SQLite read-only with no token, was tested and rejected
in favour of openHop's documented API.)

### openHop facts (checked against openHop 1.1.5 source)

- API tokens authenticate **only** via the `X-API-Key` header. `Authorization: Bearer`
  is checked as a JWT only. (openHop's docs/plugins.md is wrong about this.)
- `POST /api/auth/tokens {"name"}` → `{"success": true, "token", "token_id", "name"}`.
  `GET /api/auth/tokens` → `{"success": true, "tokens": [{"id", "name", "created_at", "last_used"}]}`.
  `DELETE /api/auth/tokens/<id>` → `{"success": true}`. Any token can create more tokens.
  Tokens never expire and have no scope.
- Data endpoints answer `{"success": true, "data": ..., ...}` or `{"success": false, "error"}`.
  `GET /api/adverts_by_contact_type?contact_type=<t>&hours=<h>` with `contact_type` one of
  `Repeater`, `Chat Node`, `Room Server`, `Sensor` (the values on a live repeater).

### Security requirements

- **R2 Token at rest:** the token lives only in `<data>/openhop_token` (JSON
  `{"token", "token_id", "created_at"}`), mode 0600, written atomically, opened with
  `O_NOFOLLOW`. Never in config.json, runtime.json, logs or `_cmd` results.
- **R2a Hand-over:** the page delivers it once via `_cmd connect {token, token_id}`,
  and re-saves config **without** `_cmd` as soon as the result arrives. The service
  reports `token_in_config: true` if a token-like value is found anywhere in config.json.
- **R3 Use:** sent only as `X-API-Key`, only on GET, only to these paths:
  `/api/adverts_by_contact_type`, `/api/adverts_count_by_contact_type`, `/api/stats`.
  Any other path is a programming error (raise; covered by a test).
- **R4 No leaks:** logs and errors never contain the token or request headers; errors
  are short strings like "HTTP 401" or "connection failed".
- **R5 openhop_url:** `http://` with host `127.0.0.1`, `::1` or `localhost` and a port, with no
  path, query, fragment or userinfo; anything else is rejected with a problem, and the
  default `http://127.0.0.1:8000` is used. No redirects (3xx = error), a 10 s timeout and an
  8 MiB response cap.
- **R6 Rendering:** every mesh-sourced value reaches the DOM only via `h()`/textContent,
  with no `innerHTML`, `insertAdjacentHTML`, or `style`/`href` built from mesh data. The CSP stays.
- **R7 Sanitising (service):** names are capped at 32 chars, with C0/C1 controls and bidi
  overrides (U+202A-202E, U+2066-2069) stripped. pubkey must match `^[0-9a-f]{64}$` (lowercase it
  first; otherwise drop the row). lat/lon must be finite and in range; (0,0) and out-of-range
  mean "no position".
- **R8 Map:** no tiles by default: an SVG equirectangular projection of the visible nodes,
  plus "Open in OpenStreetMap" links (`rel="noopener noreferrer"`). The opt-in setting
  `map_tiles: true` loads `https://tile.openstreetmap.org/{z}/{x}/{y}.png` (the CSP `img-src`
  adds exactly that host, `referrerpolicy="origin"`: OpenStreetMap's tile policy blocks referrer-less browser requests with an "Access blocked" tile, so the page's origin, never its path, is sent). No map library; tiles are plain
  `<img>` elements positioned by our own code.
- **R9 Trails:** position history is kept by default only for `Repeater` and `Room Server`.
  Companion (`Chat Node`) and `Sensor` trails need `companion_trails: true`, and are then
  kept ≤ 7 days.
- **R10 Caps:** `nodes_seen` ≤ 50 000 rows (oldest last_seen evicted), ≤ 500 positions per
  node, positions ≤ 90 days (repeaters and rooms), census ≤ 400 days. The page labels all
  data "as advertised, unverified".
- **R11 Token hygiene:** token name `Mesh Lens plugin (meshlens) <YYYY-MM-DD>`. The
  page shows a persistent "Disconnect before uninstalling" note. On each load the page lists
  tokens named `Mesh Lens plugin (meshlens)*` other than the current `token_id` and offers
  to revoke them. **Reconnect** = create new → connect → revoke old. A 401 from openHop
  sets `connection.state = "rejected"`, and the page offers Reconnect. The page shows the
  current token's `last_used`.
- **R12 `_cmd`:** a strict per-action arg allowlist, clamped ints (page size ≤ 200), sort
  and filter only from fixed maps, all SQL parameterised, each result ≤ 256 KiB, command
  ids per the starter contract (age window, durable processed ids).

### Contracts

**config.json**
```json
{"schema_version": 1, "openhop_url": "http://127.0.0.1:8000", "poll_minutes": 5,
 "map_tiles": false, "companion_trails": false}
```
`poll_minutes` 1-60. Unknown keys are ignored. (The starter's `greeting`/`status_every_s` are removed.)

**`_cmd` actions** (the starter's `ping` stays)

| action | args | result |
|---|---|---|
| `connect` | `token` (str, 20-200 chars, `[A-Za-z0-9_-]`), `token_id` (int > 0) | `{"connected": true, "token_id"}`, after a test GET of `/api/stats` succeeds; otherwise an error and nothing stored |
| `disconnect` | none | `{"disconnected": true}` (deletes the token file; the page revokes in openHop first) |
| `refresh` | none | `{"polled": true}`, polls now (at most once per 30 s) |
| `nodes` | `view` ∈ {`new_today`,`new_week`,`new_since_install`,`all`}, `type` ∈ {`all`,`Repeater`,`Chat Node`,`Room Server`,`Sensor`}, `offset` ≥ 0, `limit` 1-200, optional `sort` ∈ {`name`,`type`,`first_heard`,`last_heard`,`adverts`} and `dir` ∈ {`asc`,`desc`} (Revision 7) | `{"nodes": [node], "total", "offset", "limit"}` |
| `trail` | `pubkey` (64 hex) | `{"pubkey", "points": [{"ts","lat","lon"}]}` (empty if trails aren't kept for its type) |

`node` = `{"pubkey", "name", "type", "lat", "lon", "first_seen", "first_seen_ours",
"last_seen", "advert_count"}`.

**runtime.json**
```json
{
  "version": "…", "updated_at": 0.0, "problems": [],
  "manager": {"reachable": true, "error": null, "state": "running", "checked_at": 0.0},
  "connection": {"state": "disconnected|connected|rejected|unreachable", "token_id": null,
                 "error": null, "last_poll": null, "next_poll": null, "token_in_config": false},
  "summary": {"nodes_total": 0, "with_position": 0,
              "by_type": {"Repeater": 0, "Chat Node": 0, "Room Server": 0, "Sensor": 0},
              "new_today": 0, "new_week": 0},
  "census": {"days": [{"day": "YYYY-MM-DD", "Repeater": 0, "Chat Node": 0, "Room Server": 0, "Sensor": 0}]},
  "collisions": {"1": [{"prefix": "a3", "nodes": [{"pubkey","name","last_seen","active"}]}],
                 "2": [], "3": []},
  "map": {"nodes": [{"pubkey","name","type","lat","lon","last_seen","first_seen","advert_count","has_trail"}]},
  "settings": {"map_tiles": false, "companion_trails": false},
  "mailbox": {"processed": [], "results": {}}
}
```
- census: the last 90 days are in runtime; older days only via a future `_cmd`.
- collisions: only repeaters heard in the last 30 days are considered; `active` = heard in the last 7
  days; a group needs ≥ 2 nodes; at most 200 groups per size.
- map: nodes with a valid position heard in the last 30 days, at most 2000.

**Store** (`<data>/meshlens.db`, SQLite WAL, `secure_delete` on):
`nodes_seen(pubkey PK, first_seen_ours, last_seen, type, name, lat, lon, first_seen_openhop,
advert_count)`, `positions(pubkey, ts, lat, lon)` (a row only when the position changed by > 50 m),
`census(day, type, count)` (one snapshot per day: nodes of that type heard in the trailing 24 h,
taken on the first poll after 00:00 local).

**Polling:** every `poll_minutes`, for each of the 4 contact types,
`GET /api/adverts_by_contact_type?contact_type=<t>&hours=720` (30 days). Upsert into the store,
recompute summary, collisions and map, write runtime. A poll never blocks the heartbeat.

---

## Revision 2 (draft for threat-model delta): Channels and Regions

Owner request: Mesh Lens also shows **decrypted channel names** and **regions that have been
seen**, both neighbour-declared and on real traffic. These features come forward from 1.1 into
1.0. Two new tabs: **Channels**, **Regions**.

### Channels (discovery)

- Source: `GET /api/filtered_packets?type=5` (group text) via meshkit `iter_group_text`,
  polled with the adverts.
- Per channel hash byte: counts per day, first and last heard. That holds for every hash
  heard, named or not.
- Names come from testing candidates with meshkit `channels.decrypt_group_text` (MeshCore
  hashtag key = `sha256("#name")[:16]`). Candidates:
  - a built-in list (`#test #bot #emergency #weather #wardriving #general #local`, as OpenBot);
  - names the operator adds on the page;
  - `#tags` found inside text decrypted under an already-confirmed name.
  A name is **confirmed** once its key decrypts ≥ 2 distinct packets (MAC + valid UTF-8 +
  `name: text` shape). Unconfirmed hashes show as `?a3`.
- New candidates are tested against openHop's retained packets (≤ 31 days), so Mesh Lens keeps
  **no ciphertext samples** of its own.
- **Message text is never stored, logged or shown**: decrypted text is used only for the
  validity check and `#tag` extraction, then dropped. Stored per confirmed channel: name,
  hash byte, confirmed_at, counts. No senders are kept.
- Private channels can't be named (their keys aren't derivable) and stay as hash-only counts.

### Regions

1. **Neighbour-declared**: `GET /api/neighbor_scopes` (one row per queried neighbour:
   `scopes` comma-separated, `responded_at`, `status`) plus `served` (this node's own scopes).
   Shown as region → which neighbours serve it, and whether this node serves it too.
2. **Seen on traffic**: openHop doesn't return packet headers in lists, so Mesh Lens samples
   them. Per poll, for up to N = 20 group-text and advert packets not yet sampled, it calls
   `GET /api/packet_by_hash?packet_hash=<16 hex>` and parses the header (meshkit, ported from
   OpenBot `frames.decode_frame_header`) for transport codes. Each code is tested against
   candidate region keys (`sha256(canonical "#name")[:16]`, HMAC over `type | payload`,
   first 2 bytes). Candidates are the neighbour-declared names, the served names and
   operator-added names. A region is **verified** only by OpenBot's rule (≥ 3 distinct
   packets, plus a Poisson test against chance matches over all scoped packets sampled).
   The page shows the share of sampled traffic with no region.

### New openHop endpoints (allowlist additions, GET only)

`/api/filtered_packets` (`type=5` and `type=4`, limit ≤ 1000), `/api/packet_by_hash` (one
16-hex packet_hash), `/api/neighbor_scopes`.

### meshkit 0.2

It adds `frames` (header decode incl. transport codes, `region_key`, `transport_code`) ported
from OpenBot `frames.py`, with shared test vectors and the parity check extended. It is vendored
into Mesh Lens (as in Mesh Bridge and Channel Archive).

### Open questions for the threat-model delta

1. Decryption inside Mesh Lens (an observatory the operator may not think of as reading
   chat): is "text never stored" enough, or should channel discovery be an opt-in setting?
2. `#tag` harvesting from decrypted text: abuse (a flood of fake tags making us test many keys;
   tags revealing obscure "private-ish" hashtag names on the page)?
3. `packet_by_hash` sampling: rate, size, and whether `raw_packet`/`payload` returned for any
   packet type (incl. DMs) changes the token's exposure profile, given we only parse headers.
4. Showing region and channel names (mesh-sourced strings in neighbour scopes) on the page:
   any new XSS or spoofing angles beyond R6/R7?
5. Anything about confirming names against openHop's 31 days of retained packets.

---

## Revision 3: threat-model delta accepted (L1-L11); these override Revision 2

Correction: openHop's `filtered_packets` already returns `route` and `payload` for every row.
Only the transport codes are missing (the `transport_codes` column is never written), so header
sampling is needed only for transport-flood rows (`route = 0`).

- **L1** All decryption goes through meshkit `probe_group_text(secret, payload, *, harvest_tags)
  -> (ok, tags)`: it never returns plaintext or sender, swallows exceptions and logs nothing. A
  canary test checks that a known plaintext never appears in the DB, runtime.json, logs or `_cmd` results.
- **L2** `#tag` harvesting is a setting `channel_tags` (default **false**). Tags fullmatch
  `#[a-z0-9_-]{1,31}` after lowercasing. A confirmed harvested name longer than 16 chars, or that
  looks random, is shown masked (`#sm…`) until the operator reveals it. Any channel can be hidden.
- **L3** Candidates ≤ 1000 (harvested ones evicted first, oldest first); ≤ 50 new per poll;
  operator-added ≤ 100.
- **L4** Retesting runs as one batched backward scan at most hourly, `start_timestamp` ≥ now − 31 days
  (whatever openHop's retention), ≤ 20 pages of 1000, one request in flight, pages 1 s apart. It
  decrypts only rows whose first byte matches a pending candidate's hash byte; payloads stay in
  memory for that pass only.
- **L5** Confirmation needs ≥ 2 distinct packet_hash values passing the probe; relay copies count once.
- **L6** Region names (from neighbours, served and the operator) are comma-split, lowercased and must fullmatch
  `^#?[a-z0-9_-]{1,30}$`, else dropped. Key building is wrapped per name. ≤ 16 scopes per neighbour,
  ≤ 64 region candidates, neighbour pubkey 64 hex. A packet matching two candidates counts for neither.
- **L7** `packet_by_hash` takes only a `^[0-9a-f]{16}$` hash from this poll's own type 4/5 list.
  It's called only for `route = 0` rows, ≤ 20 per poll, one at a time. The response is discarded
  unless its `type` and `route` match. Only the transport code is kept; `raw_packet` is never stored or logged.
- **L8** The "no region" share comes from the list's `route` column across all rows, not samples.
- **L9** Allowlist additions:
  - GET `/api/filtered_packets` with `type` ∈ {4, 5} forced, `limit` ≤ 1000, float timestamps, optional `route`;
  - GET `/api/packet_by_hash` (per L7);
  - GET `/api/neighbor_scopes` with no params.
  Tests cover all three.
- **L10** Labels: "declared by neighbour, unverified" and "seen on traffic (anyone can use a
  public name)". Never "verified". Packets this node transmitted itself are excluded from region
  stats (identify the field in openHop's packet rows). R6 and R7 apply to all names.
- **L11** `_cmd` actions `add_name`, `remove_name`, `hide`, `reveal` (channel names) and
  `add_region`, `remove_region` follow R12, with names validated by the L2 and L6 patterns; no free text.

Discovery with built-in and operator names stays on by default (counts only); tag harvesting is opt-in.

---

## Revision 4: Channels and Regions, contracts (implements Revision 3, L1-L11)

meshkit 0.2.0 is vendored at `meshlens/_vendor/meshkit` (`channels.probe_group_text`,
`channels.hashtag_secret`, `channels.channel_hash_byte`, `frames.decode_header`, `frames.region_key`,
`frames.transport_code`, `frames.region_matches`, `openhop.iter_group_text`). Packet types: 4 = advert,
5 = group text. Route 0 = transport flood.

**config.json** adds `"channel_tags": false` (bool; L2).

**Store** (meshlens.db) adds:
- `channel_hashes(hash INTEGER PK, first_heard, last_heard, packets)`: every group-text hash byte heard.
- `channel_days(hash, day, packets, PK(hash, day))`: daily counts, 400 days.
- `channel_names(name PK, hash, source builtin|operator|tag, state candidate|confirmed, confirmations,
   confirmed_at, added_at, hidden bool, revealed bool)`: ≤ 1000 rows (L3). `confirmations` counts distinct
   packet_hashes, and a name is confirmed at 2 (L5).
- `channel_seen(name, packet_hash, PK(name, packet_hash))`: confirmation dedupe, pruned 31 days.
- `regions(name PK, source neighbour|served|operator, added_at)`: ≤ 64 candidates (L6).
- `region_days(name, day, packets, PK(name, day))`: traffic matches per day.
- `region_seen(packet_hash PK, name, at)`: dedupe for sampled packets, 31 days.
- `scoped_days(day PK, scoped, unscoped)`: route-based counts for the no-region share (L8).

**Polling** (every poll, when connected; one request in flight):
1. `iter_group_text(since)` for type 5 (and a separate `filtered_packets` pass for type 4, for regions).
   Each row updates `channel_hashes`/`channel_days`, and `scoped_days` from `route` (L8). Rows with
   `transmitted` true and no `rssi` are skipped for region stats (L10).
2. For each row whose first payload byte matches a candidate or confirmed name's hash byte,
   `probe_group_text(secret, payload, harvest_tags=config.channel_tags)`. A pass → `channel_seen`
   plus a confirmation. Tags → new `channel_names(source=tag)`, ≤ 50 per poll (L3).
3. Regions: `GET /api/neighbor_scopes` every poll. Upsert the candidates (L6 validation, ≤ 16 per
   neighbour). For up to 20 rows with `route == 0` not yet in `region_seen`, `GET
   /api/packet_by_hash?packet_hash=<hash>` (L7). Discard it unless type and route match. Decode the header
   (`frames.decode_header` on `bytes.fromhex(raw_packet)`) → transport_codes → `region_matches`. Exactly
   one match → `region_days` plus `region_seen`; zero or two or more → `region_seen` with name NULL.
4. Retest (L4): when new names are pending, at most once an hour, a backward scan of ≤ 20 pages of 1000
   type-5 rows, from `now − 31 days`, 1 s apart, probing only rows with a pending name's hash byte.

**`_cmd` actions** (R12 strictness; names validated by L2/L6 patterns; no free text):

| action | args | result |
|---|---|---|
| `add_name` / `remove_name` | `name` (`#[a-z0-9_-]{1,31}`) | `{"name", "state"}` / `{"removed": bool}` (≤ 100 operator names) |
| `hide` / `reveal` | `name` | `{"name", "hidden" \| "revealed": bool}` |
| `add_region` / `remove_region` | `name` (`#?[a-z0-9_-]{1,30}`) | `{"name"}` / `{"removed": bool}` |

**runtime.json** adds:
```json
"channels": {
  "tags_enabled": false, "retest": {"state": "idle|pending|running", "next_at": null},
  "list": [{"hash": "a3", "name": "#bot" | null, "masked": false, "hidden": false,
            "source": "builtin|operator|tag|null", "state": "confirmed|candidate|unnamed",
            "packets_24h": 0, "packets_7d": 0, "first_heard": 0, "last_heard": 0,
            "days": [{"day": "YYYY-MM-DD", "packets": 0}]}],
  "candidates": {"operator": ["#x"], "pending": 0, "total": 0}
},
"regions": {
  "served": ["#tx-dfw"],
  "declared": [{"name": "#tx-dfw", "neighbours": [{"pubkey", "name", "responded_at"}], "served_here": true}],
  "traffic": [{"name": "#tx-dfw", "packets_24h": 0, "packets_7d": 0, "last_seen": 0,
               "days": [{"day", "packets"}]}],
  "scope_share": {"scoped_7d": 0, "unscoped_7d": 0},
  "sampled": {"last_poll": 0, "total_7d": 0, "unmatched_7d": 0},
  "operator": ["#x"]
}
```
- `list`: at most 256 hashes, the last 30 days of `days`. `name` is the masked form (`#sm…`) when
  masked (L2: harvested, and > 16 chars or random-looking, and not revealed). A hidden channel is
  listed with `name: null, hidden: true`.
- No message text, sender or payload ever appears anywhere (L1). A canary test enforces this.

---

## Revision 5: more channel names (approved by the owner 2026-12-15)

Why: 1.0 tries only 7 built-in names plus operator names, and harvesting tags is off by default, so on the
owner's mesh 5 of 125 heard hashes had a name. A hashtag key is `sha256("#name")[:16]`, so the only problem is
supplying candidate names. CoreScope uses a "rainbow table" (`channel-rainbow.json`, 320 names with their keys).
It is GPL-3.0, so **don't copy it or its names list**; build our own.

**N1 Case.** The key depends on case (`#LongFast` ≠ `#longfast`). Channel names everywhere become
`#[A-Za-z0-9_-]{1,31}` (CHANNEL_NAME_RE). Operator-added and chat-found names are tried as given *and*
lowercased (two candidates when they differ). Regions stay lowercase (L6 unchanged).

**N2 Bundled table** (`meshlens/data/channel_table.json`, in the wheel). It is generated by
`scripts/make_channel_table.py` from `meshlens/data/channel_names.txt` (our own curated list, one name per
line, comments with `#!`). Format: `{"version": 1, "count": N, "by_hash": {"a3": ["#name", ...]}}`, with the
precomputed hash byte, so the runtime only tests names whose byte was heard. CI checks it's up to date, like
about.json.
- The list: mesh/radio/community terms, emergency/ham terms, US states (names and postal codes), the largest US
  cities (US Census, public domain) and common words. Include popular MeshCore names in common casings
  (`#Public`-style: lowercase, Capitalised, CamelCase where natural). Aim for 3-10k names. Record provenance in
  docs/ATTRIBUTION.md and about.toml.
- Source label: `list` ("Name list").

**N3 Region-derived names.** For every region known (served, neighbour-declared, operator), try the region,
each `-`-separated part (`#us-tx-austin` → `#us`, `#tx`, `#austin`), and adjacent joins (`#tx-austin`,
`#txaustin`). Source label: `region` ("From a region name").

**N4 Short-name search.** Try every name `#[a-z0-9]{1,4}` (≈1.7 M), then `#[a-z0-9-_]{5}` lowercase (≈60 M, low
priority).
- It runs in a worker thread in slices of ≤ 200 ms, sleeps between slices (≤ 25 % of one core), and is
  resumable: the progress cursor is stored in `poll_state`.
- It restarts from scratch only if the code's search version changes. It runs once, not again after it
  finishes.
- It tests only names whose hash byte is a heard, still-unnamed hash. Source label: `search` ("Short-name
  search").

**N5 Samples, in memory only (amends L1/L4).** Keep up to 8 recent GRP_TXT payloads per hash byte, ≤ 7 days old,
**in process memory only**: never in the DB, runtime, logs or mailbox. The existing L1 canary must still pass.
- Candidates from N2/N3/N4 are tested against these samples. After a restart the buffer refills from the
  normal 24 h first poll.
- N2/N3 candidates are also eligible for the L4 history retest. N4 candidates are not (too many).
- Confirmation still needs 2 distinct packets (probe_group_text also requires valid UTF-8 and the
  `sender: text` shape, so a false match from 60 M guesses across 2 packets is negligible).
- Unconfirmed N2/N4 candidates are **never stored** (L3 caps stay meaningful). Only a confirmed name, or one
  with ≥ 1 passing packet, gets a `channel_names` row.

**N6 Masking.** L2 applies to `search` names exactly as to `tag` names (random-looking ⇒ masked until
revealed); `list` and `region` names are never masked.

**runtime.json additions.**
- `channels.list[].source` may also be `list|region|search`.
- `channels.search = {"state": "idle|running|done", "done": int, "total": int, "length": 4|5, "found": int}`.
- `channels.table = {"names": int}`.

---

## Revision 6: find more names with no outside help (owner, 2026-12-15)

The owner ruled out CoreScope or any other outside source: Mesh Lens must find names by itself. Evaluation on the
owner's mesh found these gaps:
- `#yo` (2 chars) and `#public` (in the list) went unfound because their hashes had no packet in the 24 h sample
  window, and the search runs once.
- Names like `#sabot`, `#meshwx`, `#satxmesh` and `#meshride` are 5-8 char compounds outside both the list and
  the search.

**N7 Samples over 7 days.** The in-memory sample buffer (N5, still memory-only) is filled from the last **7 days**
of group-text packets at start-up (paged backwards like the retest: ≤ 20 pages, 1 s apart), then kept topped up by
polls.

**N8 Re-search.** When a hash byte gets its first samples after the search has passed it (or after the search
has finished), that byte is queued for a targeted re-run of all completed search lengths, restricted to that byte.
List, region and compound names are re-tried against new samples at most hourly. All of it is budgeted like N4.

**N9 6-character search.** After 5 characters, search `#[a-z0-9]{6}` (36^6 ≈ 2.18 G, letters and digits only),
with the same throttle and resumable cursor. `channels.search.length` may be 6.

**N10 Dictionary.** Bundle a gzip-compressed word list (`meshlens/data/words.txt.gz`), built by
`scripts/make_channel_table.py` from Webster's Second International (1934, public domain; macOS
`/usr/share/dict/web2` and `propernames`):
- lowercase `[a-z]{2,20}`, plus each proper name as given *and* lowercased;
- de-duplicated against the curated list;
- precomputed by hash byte like N2, stored compactly (e.g. one gzip'd JSON of `{byte: [names]}`).
Source label: `dictionary` ("Dictionary").

**N11 Compounds.** Generate at runtime, never stored unless confirmed:
- every ordered pair from (A) place tokens and (B) mesh pieces, joined with `""`, `-` and `_`;
- (A) is the parts of every known region, their initial-letter abbreviations, US state codes, plus a curated
  token list in `meshlens/data/tokens.txt` (`sa`, `satx`, `atx`, `dfw`, `aus`, `hou`, `okc`, …);
- (B) is curated pieces in the same file (`mesh`, `bot`, `wx`, `net`, `arc`, `test`, `chat`, `ride`, `ham`,
  `news`, `alert(s)`, `ops`, `emcomm`, `sar`, …);
- also every list word plus every piece, and doubled patterns `XvsX`/`XvX`.
Source label: `compound` ("Combined words").

**Never** use CoreScope or any third-party channel list as an input to any list. The evaluation set the CTO
holds is for measuring only.

## Revision 7: sortable New nodes table (owner, 2026-12-15)

The `nodes` command takes two optional arguments, `sort` (`name`, `type`, `first_heard`, `last_heard` or `adverts`) and `dir` (`asc` or `desc`), so the page can sort the whole list rather than one 50-row page. Each name maps to a fixed SQL expression (never built from the argument); anything else is rejected like any bad argument. Empty names and missing values come last in both directions, `pubkey` breaks ties so paging is stable, and without `sort` the order is unchanged.
