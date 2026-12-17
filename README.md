# openhop-meshlens-plugin

<p align="center"><img src="docs/logo.png" alt="Mesh Lens logo" width="360"></p>

**Mesh Lens** is a plugin for the [openHop](https://openhop.dev) Repeater that shows what your repeater has heard about the mesh: which nodes are new, how many of each kind are around, which repeaters share a hop hash, where nodes are, which public channels are busy and which regions are in use. It is receive-only. It never transmits and runs no companion. It reads the adverts and packets openHop has already stored, through openHop's own HTTP API on the same machine.

It needs openHop Repeater 1.1.4 or newer, and it needs an openHop API token. Read [Connect](docs/USING.md#connect) before you install it: that token is more powerful than Mesh Lens needs.

## Features

- **New Node Log:** nodes first heard today, this week or since you installed Mesh Lens, newest first, with type, name, position, and first and last seen.
- **Mesh Census:** how many repeaters, companions, room servers and sensors were heard in the last 24 hours, with a daily history chart.
- **Hop-Hash Collisions:** repeaters whose public keys start with the same 1, 2 or 3 bytes, with the ones heard in the last 7 days marked active.
- **Map:** nodes that advertise a position, with zoom, pan and a details card for the node you select, and movement trails for nodes whose position changes. It is drawn on a plain latitude/longitude grid; street-map tiles are optional and off by default.
- **Channels:** the public hashtag channels this repeater hears, busiest first, with packet counts for 24 hours, 7 days and a 30-day chart. Mesh Lens works out channel names itself (see [How channel names are found](docs/USING.md#how-channel-names-are-found)). It counts packets; it never stores or shows what anyone said.
- **Regions:** the regions your repeater serves, the regions neighbours declare, and the regions seen on traffic, with daily counts and the share of packets that carry no region.

## Install

Either:

- Install **Mesh Lens** from the [openCatalog plugin](https://github.com/texasmesh/openhop-opencatalog-plugin), which reads the [texasmesh/opencatalog](https://github.com/texasmesh/opencatalog) catalogue; or
- Download `openhop_meshlens_plugin-<version>-py3-none-any.whl` from the [Releases page](https://github.com/texasmesh/openhop-meshlens-plugin/releases) and upload it with **Install** on the repeater's **Plugins** page.

Then enable **Mesh Lens**, open its page, go to **Settings** and choose **Connect to openHop**.

## Guide

Setting it up, every setting, and what it stores and sends: [docs/USING.md](docs/USING.md), also at [openbot.party/plugins/meshlens/guide](https://openbot.party/plugins/meshlens/guide).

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

Mesh Lens is built from [openhop-plugin-starter](https://github.com/texasmesh/openhop-plugin-starter).

## Support

If Mesh Lens is useful to you, you can [buy me a coffee](https://buymeacoffee.com/zfouts).

## License

MIT. See [LICENSE](LICENSE).
Licenses and attribution, outside services and what leaves the repeater: [docs/ATTRIBUTION.md](docs/ATTRIBUTION.md).
