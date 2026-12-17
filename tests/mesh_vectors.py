"""Real MeshCore packets for the fake openHop, built with openhop_core (as meshkit's
tests/vectors/make_group_text.py and make_frames.py do): encrypted GRP_TXT payloads from
PacketBuilder, transport codes from openhop_core's own transport_keys."""

from __future__ import annotations

import hashlib

from openhop_core.protocol.identity import LocalIdentity
from openhop_core.protocol.packet_builder import PacketBuilder
from openhop_core.protocol.transport_keys import calc_transport_code, get_auto_key_for

ADVERT, GRP_TXT = 4, 5
_IDENT = LocalIdentity(seed=bytes(range(32)))


def hashtag(name: str) -> bytes:
    return hashlib.sha256(name.encode("ascii")).digest()[:16]


PUBLIC_KEY = bytes.fromhex("8b3387e9c5cdea6ac9e5edbaa115cd72")  # MeshCore's default channel


def group_text(channel: str, sender: str, text: str, ts: int = 1765800000) -> bytes:
    """A GRP_TXT payload on a hashtag channel (or ``Public``), as a node would build it."""
    secret = PUBLIC_KEY if channel == "Public" else hashtag(channel)
    packet = PacketBuilder.create_group_datagram(
        channel, _IDENT, text, sender, [{"name": channel, "secret": secret}],
        timestamp=ts)
    return bytes(packet.get_payload())


def advert_payload(name: str = "node-a") -> bytes:
    return bytes(PacketBuilder.create_advert(_IDENT, name, lat=32.7, lon=-96.8).get_payload())


class _P:
    def __init__(self, ptype, payload):
        self.t, self.p = ptype, payload

    def get_payload_type(self):
        return self.t

    def get_payload(self):
        return self.p


def code(region: str, ptype: int, payload: bytes) -> int:
    return calc_transport_code(get_auto_key_for(region), _P(ptype, payload))


def frame(route: int, ptype: int, payload: bytes, *, codes=None, hops: int = 1) -> bytes:
    path = bytes((i * 37 + 11) & 0xFF for i in range(hops))
    out = bytes([route | (ptype << 2)])
    if codes is not None:
        out += codes[0].to_bytes(2, "little") + codes[1].to_bytes(2, "little")
    return out + bytes([hops]) + path + payload


def row(ptype: int, payload: bytes, ts: float, *, route: int = 1, region: str | None = None,
        codes=None, transmitted: bool = False, rssi=-90, salt: str = "") -> dict:
    """A full openHop packets row (filtered_packets drops raw_packet and header). A row
    scoped to ``region`` is a transport flood (route 0) carrying that region's code."""
    if region is not None:
        route, codes = 0, (code(region, ptype, payload), 0)
    if route in (0, 3) and codes is None:
        codes = (0xBEEF, 0)
    raw = frame(route, ptype, payload, codes=codes)
    # openHop: calculate_packet_hash().hex().upper()[:16]; relay copies share it.
    h = hashlib.sha256(bytes([ptype]) + payload + salt.encode()).hexdigest().upper()[:16]
    return {"id": abs(hash((h, ts))) % 10**9, "timestamp": ts, "type": ptype, "route": route,
            "length": len(raw), "rssi": rssi, "snr": 5.0, "score": 0.5,
            "transmitted": int(transmitted), "is_duplicate": 0, "drop_reason": None,
            "header": "0x%02X" % raw[0], "transport_codes": None, "payload": payload.hex(),
            "payload_length": len(payload), "packet_hash": h, "raw_packet": raw.hex()}
