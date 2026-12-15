"""MeshCore group channels: hashtag keys, the channel hash byte, and GRP_TXT decryption.

Ported from OpenBot's openhop_openbot/mesh/frames.py. tests/check_openbot_parity.py runs
OpenBot's ``group_text_plain`` over tests/vectors/group_text.json to catch drift.

A GRP_TXT payload is ``channel hash (1) | MAC (2) | ciphertext``. The key is the channel
secret zero-padded to 32 bytes; the MAC is HMAC-SHA256 over the ciphertext with it (first
2 bytes), and AES-128-ECB uses its first 16 bytes, as openhop_core's GroupTextHandler and
the firmware do. The plaintext is ``timestamp (4, LE) | flags (1) | "sender: text"``,
zero-padded to the block.

Everything decrypted here is mesh-sourced and untrusted: pass the sender and text through
sanitize.clean_name / clean_text (or relay_text) before storing or showing them.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, NamedTuple, Optional

from openhop_core.protocol.crypto import CryptoUtils

CIPHER_MAC = 2
HASHTAG_RE = re.compile(r"#[A-Za-z0-9_-]{1,31}")  # use fullmatch
_SECRET_LENGTHS = (16, 32)


class GroupText(NamedTuple):
    timestamp: int  # the sender's own clock, seconds (unverified)
    sender: str  # "" when the text has no "sender: " prefix
    text: str


def hashtag_secret(name: str) -> bytes:
    """The key MeshCore derives for a public ``#`` channel: ``sha256(name)[:16]``.

    ``name`` must be ``#`` plus 1-31 of ``[A-Za-z0-9_-]`` (ValueError otherwise). The name
    is hashed exactly as given: ``#Bot`` and ``#bot`` are different channels.
    """
    if type(name) is not str or not HASHTAG_RE.fullmatch(name):
        raise ValueError("not a valid hashtag channel name")
    return hashlib.sha256(name.encode("ascii")).digest()[:16]


def _secret_bytes(secret: Any) -> bytes:
    if not isinstance(secret, (bytes, bytearray, memoryview)):
        raise TypeError("secret must be bytes")
    key = bytes(secret)
    if len(key) not in _SECRET_LENGTHS:
        raise ValueError("secret must be 16 or 32 bytes")
    return key


def channel_hash_byte(secret: bytes) -> int:
    """The 1-byte channel hash a GRP_TXT payload starts with: ``sha256(key)[0]``, where a
    32-byte key whose second half is zero hashes as its first 16 bytes (as openhop_core's
    PacketBuilder and GroupTextHandler). ``secret`` is 16 or 32 bytes."""
    key = _secret_bytes(secret)
    if len(key) == 32 and key[16:] == b"\x00" * 16:
        key = key[:16]
    return hashlib.sha256(key).digest()[0]


def decrypt_group_text(secret: bytes, payload: bytes) -> Optional[GroupText]:
    """Decrypt a GRP_TXT ``payload`` (not the whole frame) with a channel ``secret``.

    None when the payload is too short, its channel hash byte is not this secret's, its
    MAC does not check out, or the plaintext is not plain text (flags text type != 0).
    The hash byte is checked first: it is a cheap filter (1 in 256 others pass it), never
    a substitute for the MAC. The text stops at the first NUL; invalid UTF-8 becomes
    U+FFFD. ``sender`` is everything before the first ": " (none: sender "").
    """
    key = _secret_bytes(secret)
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        return None
    payload = bytes(payload)
    if len(payload) <= 1 + CIPHER_MAC:
        return None
    if payload[0] != channel_hash_byte(key):
        return None
    key = key.ljust(32, b"\x00")
    try:
        plain = CryptoUtils.mac_then_decrypt(key[:16], key, payload[1:])
    except ValueError:
        return None
    if len(plain) < 5 or plain[4] >> 2:
        return None
    body = plain[5:]
    nul = body.find(b"\x00")
    if nul >= 0:
        body = body[:nul]
    message = body.decode("utf-8", errors="replace")
    sender, sep, text = message.partition(": ")
    if not sep:
        sender, text = "", message
    return GroupText(int.from_bytes(plain[:4], "little"), sender, text)


_WORD = r"A-Za-z0-9_\-\x80-\U0010ffff"  # a tag may not touch these (or another #)
_TAG_RE = re.compile(rf"(?<![{_WORD}#])(#[A-Za-z0-9_-]+)(?![{_WORD}])")
_PROBE_TAG_RE = re.compile(r"#[a-z0-9_-]{1,31}")  # use fullmatch
_MAX_PROBE_TAGS = 16


def probe_group_text(secret: bytes, payload: bytes, *,
                     harvest_tags: bool = False) -> tuple[bool, list[str]]:
    """Does ``secret`` open this GRP_TXT ``payload``? Returns ``(ok, tags)``, never the text.

    For channel discovery: it answers "is this a real message on that channel" without
    handing the plaintext or sender to the caller. ``ok`` needs the channel hash byte and
    MAC to match, valid UTF-8 (no U+FFFD), and the ``sender: text`` shape (non-empty sender).
    ``tags`` is empty unless ``harvest_tags``; then it holds the ``#tags`` in the text part
    only, lowercased, each ``#[a-z0-9_-]{1,31}``, de-duplicated in first-seen order, at most
    16. Any error, including a bad secret, gives ``(False, [])``; nothing is logged.
    """
    try:
        msg = decrypt_group_text(secret, payload)
        if msg is None or not msg.sender or "�" in msg.sender or "�" in msg.text:
            return False, []
        tags: list[str] = []
        if harvest_tags:
            for found in _TAG_RE.findall(msg.text):
                tag = found.lower()
                if _PROBE_TAG_RE.fullmatch(tag) and tag not in tags:
                    tags.append(tag)
                    if len(tags) == _MAX_PROBE_TAGS:
                        break
        return True, tags
    except Exception:  # noqa: BLE001 - a probe must never raise on hostile input
        return False, []
