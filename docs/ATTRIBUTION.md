# Licenses and attribution

Mesh Lens is free software under the [MIT License](../LICENSE).
Copyright (c) 2026 openhop-meshlens-plugin contributors.

The plugin page shows the same information on its **About** tab, from
[`about/about.toml`](../about/about.toml).

## Data and services

Mesh Lens reads its data from openHop on this repeater. Its page can use
these outside services; each has its own terms, and the attribution each asks
for is given here and on the page.

| Service | Used for | License and terms |
|---|---|---|
| [OpenStreetMap tiles](https://www.openstreetmap.org/) | A street map under the Map tab (opt-in: **Load OpenStreetMap map tiles** in Settings, off by default) | Map data © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright), under the [Open Database License (ODbL)](https://opendatacommons.org/licenses/odbl/). Tiles used under the [OpenStreetMap Foundation's tile usage policy](https://operations.osmfoundation.org/policies/tiles/). The Map tab shows the credit while tiles are on. |
| [OpenStreetMap](https://www.openstreetmap.org/) | **Open in OpenStreetMap** links for a node's position | Map data © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright) (ODbL). The page only links to openstreetmap.org; a link sends nothing until you follow it. |

## What leaves the repeater

Nothing is sent anywhere unless a feature that needs it is in use. No
telemetry.

| To | What is sent | When |
|---|---|---|
| openHop on this repeater (`127.0.0.1:8000` by default; loopback only) | `GET /api/adverts_by_contact_type` (the last 30 days, one request per node type) and `GET /api/stats`, with the API token in `X-API-Key` and User-Agent `meshlens/<version>`. Stays on this machine. | Every `poll_minutes` (default 5) while connected, on **Refresh** (at most every 30 seconds), and once to test a new token |
| openHop's plugin manager on this repeater (local socket `plugin-manager.sock`) | A status request for Mesh Lens itself. Stays on this machine. | Every 30 seconds |
| From your browser: OpenStreetMap (`tile.openstreetmap.org`) | Requests for the map tiles covering the nodes on the map (so the area you're viewing), with your browser's IP address and a Referer of the page's origin only (scheme, host and port; never the path) | Only while **Load OpenStreetMap map tiles** is on and the Map tab is open |

Nothing else; no telemetry. With map tiles off, the page loads nothing from
other sites. OpenStreetMap's tile policy blocks browser requests that carry no
Referer, which is why the tiles send the page's origin.

## Software

Mesh Lens depends on [openhop-core](https://pypi.org/project/openhop-core/)
(MIT), which openHop Repeater already installs, for MeshCore channel
decryption, and bundles [meshkit](https://github.com/texasmesh/openhop-meshkit)
(MIT) inside its own package. The full list of what ships, with versions and licenses, is
in the SBOM (`sbom.cdx.json`, CycloneDX) attached to each
[release](https://github.com/texasmesh/openhop-meshlens-plugin/releases) and
summarised on the About tab.

Mesh Lens reads [MeshCore](https://github.com/meshcore-dev/MeshCore) adverts
(MeshCore is MIT licensed) through openHop and runs as a plugin of openHop
Repeater ([openhop-dev](https://github.com/openhop-dev)). The page draws its
own map: no map library.

## Fonts

The page and panel titles use [Michroma](https://github.com/googlefonts/Michroma-font)
(`ui/fonts/Michroma-Regular.ttf`), Copyright 2011 The Michroma Project
Authors, under the [SIL Open Font License 1.1](../ui/fonts/OFL.txt). The page
loads no web fonts or scripts from other sites.

## Icon

The Mesh Lens icon (`ui/icon.png`) was generated programmatically for this
project (a stdlib PNG script), with no third-party assets. It is part of this
project, under its license.

## Channel name list

The channel names Mesh Lens tries against the channel hashes it hears
(`meshlens/data/channel_names.txt`, about 7,300 names, and
`meshlens/data/channel_table.json`, generated from it by
`scripts/make_channel_table.py`) were written for this project: mesh, radio,
community, emergency and amateur radio terms, US state names and postal codes,
the largest US cities, metro nicknames and common English words, in common
casings. They are not copied from any other project's name list. City names
and their population ranking are US Census Bureau facts (public domain). The
list is part of this project, under its license.

The list also includes the names of channels seen on the air in Texas, as
reported by the public channel lists of the CoreScope instances at
scope.txme.sh and analyzer.meshtexas.org (channel names only, collected
2026-12-15). Names in use are facts, not creative work. No code or data file
from CoreScope (GPL-3.0) is copied, including its `channel-rainbow.json`.

The tokens Mesh Lens combines into compound names
(`meshlens/data/tokens.txt`: place abbreviations, US postal state codes and
mesh words such as `mesh`, `bot` and `wx`) were written for this project in
the same way, are not copied from any other project's list, and are part of
this project, under its license. Mesh Lens finds channel names by itself: no
outside channel list is used anywhere.

## Dictionary

`meshlens/data/words.txt.gz` (about 234,000 words) is derived from two word
lists that ship with macOS and the BSDs in `/usr/share/dict`:

- `web2`: the word list of *Webster's Second International Dictionary*
  (1934). Its README says the 1934 copyright has lapsed; it is in the public
  domain.
- `propernames`: a list of about 1,300 common given names distributed with it
  in BSD Unix. Lists of names are facts.

`scripts/make_channel_table.py` reads both at build time and ships only the
derived file: every `web2` word lowercased that is 2-20 letters, plus each
proper name as written and lowercased, minus the names already in the channel
name list, filed by channel hash byte and gzip-compressed. The file's first
line records the SHA-256 of the two source files it was built from. The
sources themselves are not shipped. CI has no `/usr/share/dict`, so its
`--check` verifies the committed file on its own (valid format, every word
valid and under its own hash byte, no duplicates, nothing from the name list,
the count) instead of rebuilding it; regenerate it on a machine that has the
sources.

## Acknowledgements

- The [MeshCore](https://github.com/meshcore-dev/MeshCore) protocol (MIT),
  whose adverts, node types and hop hashes Mesh Lens reads.
- [openHop Repeater](https://github.com/openhop-dev), whose API Mesh Lens
  reads. Mesh Lens is one of its plugins.
- [openhop-plugin-starter](https://github.com/texasmesh/openhop-plugin-starter),
  the template Mesh Lens was made from.
- [OpenBot](https://github.com/texasmesh/openhop-openbot-plugin), whose page and
  service patterns Mesh Lens follows.

## Disclaimer

Mesh Lens is open-source software under the MIT license, provided as is, with
no warranty, and we aren't responsible for what happens when you run it. We
test it and run it ourselves, but we're human: mistakes happen, and any
software can have bugs or security holes nobody has found yet.

openHop plugins aren't sandboxed. They run with your repeater's full
permissions, so do your own checks before you install anything. If you install
plugins from a catalogue, whoever controls it decides what your repeater
installs, so only use one run by someone you trust.

We're not affiliated with or endorsed by the openHop project.
