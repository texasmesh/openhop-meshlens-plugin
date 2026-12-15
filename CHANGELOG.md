# Changelog

## 1.0.0

First release.

- **New Node Log:** nodes first heard today, this week or since install, with type, name, position, and first and last seen. Mesh Lens keeps its own first-seen record, so nodes don't look new when openHop prunes old adverts.
- **Mesh Census:** a daily snapshot of how many repeaters, companions, room servers and sensors were heard in the last 24 hours, kept for 400 days, with a history chart.
- **Hop-Hash Collisions:** repeaters that share a 1, 2 or 3 byte public-key prefix, with recently active ones marked.
- **Map:** nodes with positions on a plain grid, with movement trails. OpenStreetMap tiles are optional and off by default. Trails for companions and sensors are optional, off by default, and kept 7 days.
- **Connect, Reconnect and Disconnect** from the page. Mesh Lens creates an openHop API token, stores it in a `0600` file, and uses it only for three read-only requests to openHop on the same machine. It lists and revokes leftover Mesh Lens tokens, and reminds you to disconnect before uninstalling.
- Receive-only: it never transmits and runs no companion. Needs openHop Repeater 1.1.4 or newer.
