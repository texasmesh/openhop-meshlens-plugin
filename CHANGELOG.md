# Changelog

## Unreleased

### Changed

- New logo and icon, cut out on a transparent background so they sit on
  light and dark pages alike.

## 1.1.3

- **Channels:** MeshCore's default Public channel (hash byte `?11`) is now named "Public". Its key is fixed rather than derived from a hashtag, so the name search could never find it. Mesh Lens now tries that key like a built-in name, and existing installs check it against retained packets on the next retest.

## 1.1.2

Repository moved to github.com/texasmesh; links updated. No functional change.

## 1.1.1

Docs only; the plugin itself is unchanged.

- The user guide moved from the README to `docs/USING.md`. `docs/site.json` publishes it, with the licenses and data page, as this plugin's wiki on [openbot.party](https://openbot.party/plugins/meshlens/), pinned to this release.
- CI checks `docs/site.json` and the pages it lists (`scripts/check_site_docs.py`).

## 1.1.0

- **Sortable tables.** Click a column heading to sort, and again to reverse; on a phone, use the **Sort by** menu above the table. The order and keyboard focus stay while the page refreshes. Applies to New nodes, Census, Channels, Regions and the About tables (Collisions is a list of groups, not a table).
- **New nodes sorts across every page.** The table is loaded 50 nodes at a time, so Mesh Lens sorts it on the repeater (by name, type, first heard, last heard or adverts) and page 2 carries on in the same order. Nodes without a name go last.

## 1.0.1

- New logo and icon, provided by the project owner.
- The plugin's description now mentions public channels and regions.

## 1.0.0

First release.

- **New Node Log:** nodes first heard today, this week or since install, with type, name, position, and first and last seen. Mesh Lens keeps its own first-seen record, so nodes don't look new when openHop prunes old adverts.
- **Mesh Census:** a daily snapshot of how many repeaters, companions, room servers and sensors were heard in the last 24 hours, kept for 400 days, with a history chart.
- **Hop-Hash Collisions:** repeaters that share a 1, 2 or 3 byte public-key prefix, with recently active ones marked.
- **Map:** nodes with positions, with zoom, pan and a details card for the selected node, and movement trails. OpenStreetMap tiles are optional and off by default. Trails for companions and sensors are optional, off by default, and kept 7 days.
- **Channels:** the public hashtag channels this repeater hears, with 24-hour, 7-day and 30-day packet counts. Mesh Lens names them itself from a bundled list of about 7,300 names, names you add, region names, an optional hashtag-in-chat finder, and a background search of short names, a dictionary and two-word combinations. A name is confirmed only when two different packets decrypt under it. Message text and senders are never stored, logged or shown. Channels can be hidden, and names that look private are masked.
- **Regions:** regions this repeater serves, regions neighbours declare, and regions seen on traffic, with daily counts and the share of packets that carry no region.
- **About tab:** version, licence, attribution and the software bill of materials.
- **Connect, Reconnect and Disconnect** from the page. Mesh Lens creates an openHop API token, stores it in a `0600` file, and uses it only for six read-only request types to openHop on the same machine. It lists and revokes leftover Mesh Lens tokens, and reminds you to disconnect before uninstalling.
- Receive-only: it never transmits and runs no companion. Needs openHop Repeater 1.1.4 or newer.
