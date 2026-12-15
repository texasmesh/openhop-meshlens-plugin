"""MeshCore packet headers and region (transport) codes.

Ported from OpenBot's openhop_openbot/mesh/frames.py (``decode_frame_header``,
``region_key``, ``transport_code``). tests/check_openbot_parity.py runs OpenBot's versions
over tests/vectors/frames.json to catch drift.

A frame is ``header (1) | [transport codes (4)] | path_len (1) | path | payload``. The
header packs the route type in bits[1:0], the payload type in bits[5:2] and the payload
version in bits[7:6]. Routes 0 (TRANSPORT_FLOOD) and 3 (TRANSPORT_DIRECT) carry two
little-endian uint16 transport codes. ``path_len`` packs the hop count in bits[5:0] and
``hash_size - 1`` in bits[7:6]; the path is hop count * hash_size bytes.

A region is a flood scope: a scoped packet carries codes, each ``HMAC-SHA256(region_key,
payload_type || payload)[:2]``, so a node that knows a region's name can tell whether a
packet was sent under it. Everything decoded here is mesh-sourced and untrusted.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from typing import Any, Mapping, Optional, Sequence

_TRANSPORT_ROUTES = (0, 3)  # TRANSPORT_FLOOD, TRANSPORT_DIRECT
_REGION_RE = re.compile(r"#?[a-z0-9_-]{1,30}")  # use fullmatch


def decode_header(raw: bytes) -> Optional[dict[str, Any]]:
    """Split a raw frame into its fields, or None if it is short or malformed.

    Keys: ``route_type`` (0-3), ``has_transport``, ``transport_codes`` (``(int, int)`` or
    None), ``payload_type`` (0-15), ``payload_version`` (0-3), ``hash_size`` (1-3),
    ``path`` (bytes, hop count * hash_size), ``path_len`` (the raw path_len byte, as OpenBot
    keeps it) and ``payload`` (bytes). Never raises. One difference from OpenBot: a
    ``hash_size`` of 4 (path_len bits[7:6] = 3) is reserved in MeshCore, so it gives None.
    """
    try:
        raw = bytes(raw)
    except (TypeError, ValueError):
        return None
    if len(raw) < 2:
        return None
    header = raw[0]
    route = header & 0x03
    pos = 1
    codes = None
    if route in _TRANSPORT_ROUTES:
        if len(raw) < 5:
            return None
        codes = (int.from_bytes(raw[1:3], "little"), int.from_bytes(raw[3:5], "little"))
        pos = 5
    if len(raw) <= pos:
        return None
    path_len = raw[pos]
    hash_size = (path_len >> 6) + 1
    if hash_size > 3:
        return None
    start = pos + 1
    end = start + (path_len & 0x3F) * hash_size
    if len(raw) < end:
        return None
    return {
        "route_type": route,
        "has_transport": codes is not None,
        "transport_codes": codes,
        "payload_type": (header >> 2) & 0x0F,
        "payload_version": header >> 6,
        "hash_size": hash_size,
        "path": raw[start:end],
        "path_len": path_len,
        "payload": raw[end:],
    }


def _canonical(name: Any) -> str:
    if type(name) is not str or not name.isascii():
        raise ValueError("not a valid region name")
    name = name.lower()
    if not _REGION_RE.fullmatch(name):
        raise ValueError("not a valid region name")
    return name if name.startswith("#") else "#" + name


def region_key(name: str) -> bytes:
    """The 16-byte transport key of a named region: ``sha256("#name")[:16]``.

    The name is lowercased and the leading ``#`` is optional (``TX-DFW``, ``tx-dfw`` and
    ``#tx-dfw`` are the same region). ValueError for anything but ``#?[a-z0-9_-]{1,30}``
    after lowercasing: non-strings, non-ASCII, ``$``-prefixed, ``*``, ``?``, empty, bare
    ``#``, whitespace, over 30 characters. Stricter than OpenBot,
    which keys any ASCII name as given.
    """
    return hashlib.sha256(_canonical(name).encode("ascii")).digest()[:16]


def transport_code(key: bytes, payload_type: int, payload: bytes) -> int:
    """The 16-bit code a packet scoped to ``key`` carries.

    ``HMAC-SHA256(key, payload_type (1) || payload)``, first 2 bytes little-endian; 0 maps
    to 1 and 0xFFFF to 0xFFFE, as both are reserved.
    """
    digest = hmac.new(bytes(key), bytes([payload_type & 0x0F]) + bytes(payload),
                      hashlib.sha256).digest()
    code = int.from_bytes(digest[:2], "little")
    if code == 0:
        return 1
    if code == 0xFFFF:
        return 0xFFFE
    return code


def region_matches(codes: Optional[Sequence[int]], payload_type: int, payload: bytes,
                   keys: Mapping[str, bytes]) -> list[str]:
    """The names in ``keys`` (name -> region_key) whose code equals either of ``codes``.

    ``codes`` is ``decode_header(...)["transport_codes"]``; None or empty gives ``[]``.
    Names come back in ``keys`` order. Only the first code is the sender's region in
    practice, but both are checked.
    """
    if not codes:
        return []
    wanted = set(codes)
    return [name for name, key in keys.items()
            if transport_code(key, payload_type, payload) in wanted]
