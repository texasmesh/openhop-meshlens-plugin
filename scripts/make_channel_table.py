#!/usr/bin/env python3
"""Generate Mesh Lens's bundled channel-name data in meshlens/data/.

    python scripts/make_channel_table.py           # write the table (and the dictionary)
    python scripts/make_channel_table.py --check   # fail if anything committed is stale or bad

channel_table.json (docs/DESIGN.md Revision 5, N2) comes from channel_names.txt, our own
curated list, keyed by each name's precomputed channel hash byte, so the service only tries
names whose byte was heard. Format:

    {"version": 1, "count": N, "by_hash": {"a3": ["#name", ...], ...}}

A hashtag channel's key is sha256("#name")[:16] and its hash byte sha256(key)[0], with
the name hashed exactly as written (#Public and #public are different channels). The
names file has one name per line; blank lines and lines starting with "#!" are skipped.
A name that is not "#" plus 1-31 of [A-Za-z0-9_-], or a duplicate, is an error.

words.txt.gz (Revision 6, N10) is the dictionary, built from Webster's Second International
(1934, public domain) as /usr/share/dict/web2, and /usr/share/dict/propernames (macOS and
the BSDs ship both; --dict-dir points elsewhere). It holds every web2 word, lowercased, that
is [a-z]{2,20}, plus each proper name as given and lowercased, minus the names already in
channel_names.txt. Only this derived file ships. It is gzip'd ASCII text (gzip mtime 0, so
the same sources always give the same bytes):

    {"count": N, "sources": {"propernames": "<sha256>", "web2": "<sha256>"}, "version": 1}
    =00
    word            <- names without the "#", sorted, under their hash byte
    ...
    =01
    ...

The service streams it one hash byte at a time and never holds it all.

--check never needs the dictionary sources, because CI has no /usr/share/dict. It checks
that channel_table.json is what channel_names.txt generates, and that words.txt.gz is sound
on its own: valid gzip and header, hash bytes in order, every word valid and filed under its
own hash byte, no duplicates, no name that is in channel_names.txt, and the right count.
Where the sources are present and are the ones the header names, it also rebuilds the file
and compares the bytes. It checks tokens.txt (Revision 6, N11) too. Adding a name to
channel_names.txt that is also a dictionary word fails --check until the dictionary is
rebuilt, on a machine with the sources. With a --names other than the default, the
dictionary is left alone unless --words is given. Stdlib only.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "meshlens" / "data"
NAMES = DATA / "channel_names.txt"
TABLE = DATA / "channel_table.json"
WORDS = DATA / "words.txt.gz"
TOKENS = DATA / "tokens.txt"
DICT_DIR = Path("/usr/share/dict")
VERSION = 1
WORDS_VERSION = 1
NAME_RE = re.compile(r"#[A-Za-z0-9_-]{1,31}")  # use fullmatch
WEB2_RE = re.compile(r"[a-z]{2,20}")
PROPER_RE = re.compile(r"[A-Za-z][A-Za-z-]{0,18}[A-Za-z]")  # also Jean-Pierre
TOKEN_RE = re.compile(r"[a-z0-9]{1,16}")
TOKEN_SECTIONS = ("places", "states", "pieces")
MAX_ERRORS = 20


def hash_byte(name: str) -> int:
    return hashlib.sha256(hashlib.sha256(name.encode("ascii")).digest()[:16]).digest()[0]


def read_names(path: Path) -> list[str]:
    names, seen, errors = [], set(), []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        name = line.strip()
        if not name or name.startswith("#!"):
            continue
        if not NAME_RE.fullmatch(name):
            errors.append(f"{path.name}:{n}: not a valid channel name: {name[:40]!r}")
        elif name in seen:
            errors.append(f"{path.name}:{n}: duplicate name {name}")
        else:
            seen.add(name)
            names.append(name)
    if errors:
        raise SystemExit("\n".join(errors))
    return names


def build(names: list[str]) -> dict:
    by_hash: dict[str, list[str]] = {}
    for name in names:
        by_hash.setdefault("%02x" % hash_byte(name), []).append(name)
    return {"version": VERSION, "count": len(names),
            "by_hash": {h: sorted(by_hash[h]) for h in sorted(by_hash)}}


def dumps(table: dict) -> str:
    return json.dumps(table, indent=1, ensure_ascii=True) + "\n"


# ---------------------------------------------------------------- the dictionary (N10)

def valid_word(word: str) -> bool:
    return bool(WEB2_RE.fullmatch(word) or PROPER_RE.fullmatch(word))


def dictionary_words(web2: Path, propernames: Path, curated: set[str]) -> list[str]:
    words: set[str] = set()
    for line in web2.read_text(encoding="utf-8").splitlines():
        word = line.strip().lower()
        if WEB2_RE.fullmatch(word):
            words.add(word)
    for line in propernames.read_text(encoding="utf-8").splitlines():
        word = line.strip()
        if PROPER_RE.fullmatch(word):
            words.update((word, word.lower()))
    return sorted(w for w in words if "#" + w not in curated)


def sources_of(web2: Path, propernames: Path) -> dict:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (propernames, web2)}


def build_words(web2: Path, propernames: Path, curated: set[str]) -> bytes:
    by_hash: dict[int, list[str]] = {}
    for word in dictionary_words(web2, propernames, curated):
        by_hash.setdefault(hash_byte("#" + word), []).append(word)
    header = {"count": sum(len(v) for v in by_hash.values()), "version": WORDS_VERSION,
              "sources": sources_of(web2, propernames)}
    lines = [json.dumps(header, sort_keys=True)]
    for h in sorted(by_hash):
        lines.append("=%02x" % h)
        lines.extend(sorted(by_hash[h]))
    return gzip.compress(("\n".join(lines) + "\n").encode("ascii"), 9, mtime=0)


def check_words(path: Path, curated: set[str]) -> tuple[list[str], dict]:
    """(errors, header) for the committed dictionary, judged on its own."""
    try:
        text = gzip.decompress(path.read_bytes()).decode("ascii")
    except FileNotFoundError:
        return [f"{path.name} is missing"], {}
    except (OSError, EOFError, UnicodeDecodeError) as exc:
        return [f"{path.name} is not gzip'd ASCII text ({type(exc).__name__})"], {}
    lines = text.split("\n")
    try:
        header = json.loads(lines[0])
        if not (isinstance(header, dict) and header.get("version") == WORDS_VERSION
                and type(header.get("count")) is int
                and isinstance(header.get("sources"), dict)):
            raise ValueError
    except ValueError:
        return [f"{path.name}: bad header line"], {}
    errors: list[str] = []
    if lines[-1] != "":
        errors.append(f"{path.name}: does not end with a newline")
    section, previous, count = None, "", 0
    for n, line in enumerate(lines[1:-1], 2):
        if len(errors) >= MAX_ERRORS:
            errors.append("... (stopped after %d errors)" % MAX_ERRORS)
            break
        if line.startswith("="):
            if not re.fullmatch(r"=[0-9a-f]{2}", line) or (
                    section is not None and int(line[1:], 16) <= section):
                errors.append(f"{path.name}:{n}: bad or out-of-order hash byte {line[:8]!r}")
                section = 256  # every word after it is reported until a good one
                continue
            section, previous = int(line[1:], 16), ""
            continue
        count += 1
        if section is None or section > 255:
            errors.append(f"{path.name}:{n}: a word outside a hash byte section")
        elif not valid_word(line):
            errors.append(f"{path.name}:{n}: not a valid dictionary word {line[:40]!r}")
        elif line <= previous:
            errors.append(f"{path.name}:{n}: {line} is a duplicate or out of order")
        elif hash_byte("#" + line) != section:
            errors.append(f"{path.name}:{n}: #{line} is not under its hash byte")
        elif "#" + line in curated:
            errors.append(f"{path.name}:{n}: #{line} is in {NAMES.name}; rebuild the dictionary")
        previous = line
    if not errors and count != header["count"]:
        errors.append(f"{path.name}: the header says {header['count']} words, it has {count}")
    return errors, header


# ---------------------------------------------------------------- compound tokens (N11)

def check_tokens(path: Path) -> list[str]:
    errors: list[str] = []
    section, seen = None, {s: set() for s in TOKEN_SECTIONS}
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return [f"{path.name} is missing"]
    for n, line in enumerate(text.splitlines(), 1):
        token = line.strip()
        if not token or token.startswith("#!"):
            continue
        if token.startswith("["):
            section = token[1:-1] if token.endswith("]") else None
            if section not in TOKEN_SECTIONS:
                errors.append(f"{path.name}:{n}: unknown section {token[:20]!r}")
            continue
        if section not in TOKEN_SECTIONS:
            errors.append(f"{path.name}:{n}: a token outside a section")
        elif not TOKEN_RE.fullmatch(token):
            errors.append(f"{path.name}:{n}: not a valid token {token[:20]!r}")
        elif token in seen[section]:
            errors.append(f"{path.name}:{n}: duplicate token {token}")
        else:
            seen[section].add(token)
    errors += [f"{path.name}: no [{s}] tokens" for s in TOKEN_SECTIONS if not seen[s]]
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--check", action="store_true",
                        help="fail if the table is stale or the dictionary or tokens are bad")
    parser.add_argument("--names", type=Path, default=NAMES)
    parser.add_argument("--table", type=Path, default=TABLE)
    parser.add_argument("--words", type=Path, default=None,
                        help="the dictionary (default meshlens/data/words.txt.gz)")
    parser.add_argument("--tokens", type=Path, default=TOKENS)
    parser.add_argument("--dict-dir", type=Path, default=DICT_DIR,
                        help="where web2 and propernames are (default /usr/share/dict)")
    args = parser.parse_args(argv)
    words = args.words or (WORDS if args.names == NAMES else None)
    names = read_names(args.names)
    curated = set(names)
    text = dumps(build(names))
    web2, proper = args.dict_dir / "web2", args.dict_dir / "propernames"
    have_sources = web2.is_file() and proper.is_file()
    errors: list[str] = []
    if args.check:
        try:
            current = args.table.read_text(encoding="utf-8")
        except FileNotFoundError:
            current = None
        if current != text:
            errors.append(f"{args.table.name} is out of date; run "
                          "scripts/make_channel_table.py and commit it")
        else:
            print(f"{args.table.name} is up to date ({json.loads(text)['count']} names)")
        if words is not None:
            word_errors, header = check_words(words, curated)
            if not word_errors and have_sources \
                    and header["sources"] == sources_of(web2, proper) \
                    and gzip.decompress(build_words(web2, proper, curated)) \
                    != gzip.decompress(words.read_bytes()):
                word_errors.append(f"{words.name} is not what its sources build; run "
                                   "scripts/make_channel_table.py and commit it")
            if not word_errors:
                print(f"{words.name} is sound ({header['count']} words)")
            errors += word_errors
    else:
        args.table.write_text(text, encoding="utf-8")
        print(f"wrote {args.table}: {json.loads(text)['count']} names")
        if words is not None and have_sources:
            data = build_words(web2, proper, curated)
            words.write_bytes(data)
            print(f"wrote {words}: {check_words(words, curated)[1]['count']} words, "
                  f"{len(data)} bytes")
        elif words is not None:
            print(f"left {words.name} as it is: no web2 and propernames in {args.dict_dir}")
    token_errors = check_tokens(args.tokens)
    if not token_errors:
        print(f"{args.tokens.name} is sound")
    errors += token_errors
    for e in errors:
        print(f"::error::{e}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
