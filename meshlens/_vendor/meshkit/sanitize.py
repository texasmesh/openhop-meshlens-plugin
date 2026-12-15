"""Sanitising mesh-sourced strings (names, message text) before they are stored or shown.

Everything heard on the mesh is attacker-controlled. These helpers remove what could
corrupt a log line, a table cell or a rendered page: C0 and C1 controls, DEL, line and
paragraph separators, bidi marks, embeddings, overrides and isolates (Trojan Source
style reordering), and lone surrogates (which cannot be encoded as UTF-8). They then
trim and cap the length. They do not HTML-escape: rendering stays textContent-only.
"""

from __future__ import annotations

import re
from typing import Any

NAME_MAX = 32
TEXT_MAX = 400

# C0, DEL, C1, U+061C (Arabic letter mark), U+200E/F (LRM/RLM), U+2028/9 (line and
# paragraph separators), U+202A-202E (embeddings and overrides), U+2066-2069 (isolates),
# and lone surrogates.
_STRIP_RE = re.compile(
    "[\u0000-\u001f\u007f-\u009f؜‎‏  "
    "‪-‮⁦-⁩\ud800-\udfff]")
# What clean_text and relay_text turn into a space instead of deleting: CR LF as one,
# then any single line break, tab, vertical tab, form feed, NEL, LS or PS.
_BREAK_RE = re.compile("\r\n|[\n\r\t\u000b\u000c\u0085  ]")
_SPACES_RE = re.compile(r"\s+")


def _check_max(max_len: Any) -> int:
    if type(max_len) is not int or max_len < 1:
        raise ValueError("max_len must be a positive int")
    return max_len


def clean_name(s: Any, max_len: int = NAME_MAX) -> str:
    """A node or sender name: controls, separators and bidi characters removed, trimmed,
    at most ``max_len`` characters. Anything that is not a str becomes ""."""
    max_len = _check_max(max_len)
    if not isinstance(s, str):
        return ""
    return _STRIP_RE.sub("", s).strip()[:max_len].strip()


def clean_text(s: Any, max_len: int = TEXT_MAX) -> str:
    """Message text: as clean_name, except that line breaks and tabs become a space
    (so "a\\nb" reads "a b", not "ab"). Runs of spaces are kept."""
    max_len = _check_max(max_len)
    if not isinstance(s, str):
        return ""
    s = _BREAK_RE.sub(" ", s)
    return _STRIP_RE.sub("", s).strip()[:max_len].strip()


def relay_text(s: Any, max_len: int) -> str:
    """Mesh text about to be relayed somewhere else (a webhook, another channel): line
    breaks and tabs become a space, controls and bidi characters are removed, every run of
    whitespace is collapsed to one space, and only then is it trimmed and cut to
    ``max_len`` characters, so a padded message cannot push its real content past the cut
    or smuggle a line break into a one-line format."""
    max_len = _check_max(max_len)
    if not isinstance(s, str):
        return ""
    s = _STRIP_RE.sub("", _BREAK_RE.sub(" ", s))
    return _SPACES_RE.sub(" ", s).strip()[:max_len].strip()


def defang_urls(s: str) -> str:
    """``https://x`` becomes ``https[:]//x``, so a chat client does not turn mesh text into
    a live link. Callers decide whether to apply it."""
    return s.replace("://", "[:]//")
