# openhop-meshlens-plugin

<p align="center"><img src="docs/logo.png" alt="Mesh Lens logo" width="360"></p>

**Mesh Lens** is a plugin for the [openHop](https://openhop.dev) Repeater that shows what your repeater has heard about the mesh: which nodes are new, how many of each kind are around, which repeaters share a hop hash, where nodes are, which public channels are busy and which regions are in use. It is receive-only. It never transmits and runs no companion. It reads the adverts and packets openHop has already stored, through openHop's own HTTP API on the same machine.

It needs openHop Repeater 1.1.4 or newer, and it needs an openHop API token. Read [Connect](#connect) before you install it: that token is more powerful than Mesh Lens needs.

## Features

- **New Node Log:** nodes first heard today, this week or since you installed Mesh Lens, newest first, with type, name, position, and first and last seen.
- **Mesh Census:** how many repeaters, companions, room servers and sensors were heard in the last 24 hours, with a daily history chart.
- **Hop-Hash Collisions:** repeaters whose public keys start with the same 1, 2 or 3 bytes, with the ones heard in the last 7 days marked active.
- **Map:** nodes that advertise a position, with zoom, pan and a details card for the node you select, and movement trails for nodes whose position changes. It is drawn on a plain latitude/longitude grid; street-map tiles are optional and off by default.
- **Channels:** the public hashtag channels this repeater hears, busiest first, with packet counts for 24 hours, 7 days and a 30-day chart. Mesh Lens works out channel names itself (see [How channel names are found](#how-channel-names-are-found)). It counts packets; it never stores or shows what anyone said.
- **Regions:** the regions your repeater serves, the regions neighbours declare, and the regions seen on traffic, with daily counts and the share of packets that carry no region.

## Install

Either:

- Install **Mesh Lens** from the [openCatalog plugin](https://github.com/zfouts/openhop-opencatalog-plugin), which reads the [zfouts/opencatalog](https://github.com/zfouts/opencatalog) catalogue; or
- Download `openhop_meshlens_plugin-<version>-py3-none-any.whl` from the [Releases page](https://github.com/zfouts/openhop-meshlens-plugin/releases) and upload it with **Install** on the repeater's **Plugins** page.

Then enable **Mesh Lens**, open its page, go to **Settings** and choose **Connect to openHop**.

## Connect

Mesh Lens gets its data from openHop's API, and that needs an API token. Connecting makes one for you: the page asks openHop to create a token named `Mesh Lens plugin (meshlens) <date>` and hands it to the Mesh Lens service. You must be signed in to openHop as an administrator.

**openHop API tokens can't be limited.** A token has full administrator access, exactly like your own sign-in. It never expires, and a token can create more tokens. Mesh Lens only reads with it, but the token itself could do anything. Anyone or anything that gets the token controls your repeater.

What Mesh Lens does to reduce the risk:

- **A private file.** The token is stored only in a file in the plugin's data directory, mode `0600`, written atomically. Mesh Lens refuses to use it if the file is a symlink, is owned by someone else, or is readable by anyone but its owner. (`meshlens/token.py`)
- **Never shown or logged.** The token is not kept in `config.json` or `runtime.json`, and it is never displayed, logged or put in an error message. The page handles it only while connecting. If a token-like value ever turns up in the plugin's settings, the page warns you and offers to remove it. (`meshlens/token.py`, `meshlens/openhop.py`, `ui/js/app.js`)
- **Six read-only endpoints.** The service sends the token only on `GET` requests to `/api/adverts_by_contact_type`, `/api/adverts_count_by_contact_type`, `/api/stats`, `/api/filtered_packets` (advert and group-text packets only, at most 1,000 rows a request), `/api/packet_by_hash` and `/api/neighbor_scopes`. Any other path is refused in the code. (`ALLOWED_GET_PATHS` in `meshlens/constants.py`, checked in `meshlens/openhop.py`)
- **Only to openHop on this machine.** The `openhop_url` setting must be `http://` to `127.0.0.1`, `::1` or `localhost`. Mesh Lens follows no redirects and uses no proxy. Anything else is rejected and the default `http://127.0.0.1:8000` is used. (`check_openhop_url` in `meshlens/openhop.py`)

None of this makes the token safe from other software on the same machine: openHop plugins aren't sandboxed and run as the same operating-system user. Install only plugins you trust.

### Disconnect, Reconnect and leftover tokens

- **Disconnect** revokes the token in openHop first, then deletes Mesh Lens's copy. If openHop can't revoke it, Mesh Lens stays connected rather than forget a token that still works. Collected history is kept.
- **Reconnect** creates a new token, gives it to Mesh Lens, and then revokes the old one. Use it if openHop says the token was rejected (for example, you revoked it) or if the token was exposed.
- **Leftover tokens.** If an earlier install or an interrupted connect left tokens named `Mesh Lens plugin (meshlens)...` in openHop, the page lists them under **Leftover tokens** so you can revoke them. Each still has full access until you do.

**Disconnect before uninstalling.** If you uninstall Mesh Lens while connected, its token stays valid in openHop. The page reminds you of this, and the leftover list will show it if you reinstall.

## Privacy

Mesh Lens keeps what it learns on the repeater, in its own data directory. It sends nothing to any outside service unless you turn on map tiles.

- **Map tiles are off by default.** The map is drawn locally from the positions. If you turn on **map tiles** in Settings, your browser loads `https://tile.openstreetmap.org/{z}/{x}/{y}.png`, so OpenStreetMap sees your IP address, the area of the map you view, and this repeater's web address: the page sends its origin (scheme, host and port, never a path) as the `Referer`, because OpenStreetMap's tile usage policy blocks browser requests without one. This is the only outside host the page may contact (`ui/index.html`, `ui/js/map.js`). The **Open in OpenStreetMap** links on a node go to OpenStreetMap only when you click them.
- **Companion and sensor trails are off by default.** Mesh Lens records movement trails for repeaters and room servers. It records them for companions (`Chat Node`) and sensors only if you turn on **companion trails**, and then keeps them for 7 days. Turning the setting off deletes the ones already kept. (`prune` in `meshlens/store.py`)
- **What is stored, and for how long** (`meshlens.db` in the data directory):

  | Data | Kept |
  |---|---|
  | Nodes seen (key, name, type, position, first and last seen, advert count) | Until the cap of 50,000 nodes; then the least recently heard are dropped |
  | Position history, repeaters and room servers | 90 days, at most 500 points per node; a point is added only when the node moves more than 50 m |
  | Position history, companions and sensors (if enabled) | 7 days, same caps |
  | Census snapshots (one row per node type per day) | 400 days |
  | Channels: hash byte, name, how the name was found, first and last heard, total packets | Kept; at most 256 channel hash bytes, 1,000 candidate names and 100 names you added. Remove a name on the Channels tab |
  | Channel and region packet counts per day, and the daily share of packets with no region | 400 days |
  | Which packet (by its openHop packet hash) matched which channel or region, so relayed copies count once | 31 days |

  Mesh Lens keeps its own first-seen record because openHop prunes adverts after 31 days by default, which would make old nodes look new. Disconnecting does not delete this history.
- **Channel messages are never kept.** To name a channel, Mesh Lens test-decrypts a channel packet in memory and keeps only whether it matched. The message text and the sender are never stored, logged or shown, and a test checks that a known message never reaches the database, logs or the page. Encrypted samples used by the name search (at most 8 per channel, 7 days) stay in the service's memory and are never written to disk. If you turn on **Find channel names mentioned in chat**, only the hashtag is kept, and names that look private are masked until you reveal them. You can hide any channel.
- **As advertised, unverified.** Names, types and positions come from adverts that nodes send about themselves. Anyone can create a node with any name and position. Mesh Lens cleans names (32 characters, control and direction-override characters removed) and ignores impossible coordinates, but it can't tell whether a node is where it says. Every table and the map are labelled this way.

## How the features work

Mesh Lens asks openHop for the adverts heard in the last 30 days, once for each node type, every 5 minutes (change this in Settings, 1 to 60). **Refresh now** polls at once, at most every 30 seconds. A poll that fails changes nothing.

- **New Node Log.** A node is "new" the first time Mesh Lens or openHop saw it, whichever is earlier. "Since install" means first seen after Mesh Lens's first poll.
- **Mesh Census.** Once a day, on the first successful poll, Mesh Lens counts the nodes of each type heard in the last 24 hours and saves one snapshot. openHop keeps no such history, so the chart starts the day you connect and has gaps for days the service wasn't running.
- **Hop-Hash Collisions.** A path in the mesh names each hop by the first 1, 2 or 3 bytes of a repeater's public key, so two repeaters with the same prefix can't be told apart in a route. Mesh Lens groups the repeaters heard in the last 30 days by prefix at each size and lists every group of two or more (up to 200 groups per size). Groups with a repeater heard in the last 7 days are marked active. Use it to pick a hash size, or to see which neighbours your choice collides with.
- **Map.** Shows nodes with a valid position heard in the last 30 days (up to 2,000). Scroll or pinch to zoom, drag to pan, and select a node for its details and, if it has moved, its trail.
- **Channels.** Each poll also reads the group-text packets openHop stored since the last one. A hashtag channel's key is the first 16 bytes of `sha256("#name")`, and every packet starts with one byte derived from that key, so Mesh Lens can count packets per channel before it knows the name. A name is confirmed only when two different packets decrypt correctly under it.
- **Regions.** Mesh Lens reads the regions your neighbours declare (`/api/neighbor_scopes`) and the regions this repeater serves, and counts packets whose region code matches one of them. Packets this repeater sent itself are left out. Region names are labelled "declared by neighbour, unverified" or "seen on traffic": anyone can use a public region name.

### How channel names are found

Mesh Lens tries names in this order, and labels each channel with where its name came from:

1. **Built-in list:** about 7,300 channel names bundled with the plugin, including names confirmed on the air in Texas.
2. **Your names:** add a name on the Channels tab and Mesh Lens checks it against the last 31 days of packets.
3. **Region names:** each region name is also tried as a channel name.
4. **Hashtags in chat** (off by default; see Settings).
5. **Search:** in the background, every name of up to 6 letters and digits, then a 230,000-word dictionary and two-word combinations. It uses at most a quarter of one CPU core, and progress is shown on the Channels tab.

Mesh Lens never looks names up on the internet.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| Poll interval (minutes) | `5` | How often to read openHop, 1 to 60 |
| Map tiles | off | Load OpenStreetMap tiles under the map |
| Companion trails | off | Keep movement trails for companions and sensors, for 7 days |
| Find channel names mentioned in chat | off | Learn channel names from hashtags inside public-channel messages; only the hashtag is kept |

`openhop_url` (default `http://127.0.0.1:8000`) is in the plugin's `config.json` and isn't on the page. Set it only if openHop listens on another local port.

## Development

Python 3.10 or newer.

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"
ruff check .
pytest
```

The design and threat-model notes are in [docs/DESIGN.md](docs/DESIGN.md) (each revision overrides the ones above it). openHop plugin facts are in [docs/GUIDE.md](docs/GUIDE.md), and [docs/CATALOGUE.md](docs/CATALOGUE.md) covers listing a release in a catalogue.

Mesh Lens is built from [openhop-plugin-starter](https://github.com/zfouts/openhop-plugin-starter).

## License

MIT. See [LICENSE](LICENSE).
Licenses and attribution, outside services and what leaves the repeater: [docs/ATTRIBUTION.md](docs/ATTRIBUTION.md).
