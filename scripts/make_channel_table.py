#!/usr/bin/env python3
"""Generate meshlens/data/channel_table.json from meshlens/data/channel_names.txt.

    python scripts/make_channel_table.py           # write the table
    python scripts/make_channel_table.py --check   # fail if the committed table is stale

The table is Mesh Lens's bundled list of hashtag channel names, keyed by each name's
precomputed channel hash byte, so the service only tries names whose byte was heard
(docs/DESIGN.md Revision 5, N2). Format:

    {"version": 1, "count": N, "by_hash": {"a3": ["#name", ...], ...}}

A hashtag channel's key is sha256("#name")[:16] and its hash byte sha256(key)[0], with
the name hashed exactly as written (#Public and #public are different channels). The
names file has one name per line; blank lines and lines starting with "#!" are skipped.
A name that is not "#" plus 1-31 of [A-Za-z0-9_-], or a duplicate, is an error.
Stdlib only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAMES = ROOT / "meshlens" / "data" / "channel_names.txt"
TABLE = ROOT / "meshlens" / "data" / "channel_table.json"
VERSION = 1
NAME_RE = re.compile(r"#[A-Za-z0-9_-]{1,31}")  # use fullmatch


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--check", action="store_true",
                        help="fail if the table is not what the names file generates")
    parser.add_argument("--names", type=Path, default=NAMES)
    parser.add_argument("--table", type=Path, default=TABLE)
    args = parser.parse_args(argv)
    text = dumps(build(read_names(args.names)))
    if args.check:
        try:
            current = args.table.read_text(encoding="utf-8")
        except FileNotFoundError:
            current = None
        if current != text:
            print(f"::error::{args.table.name} is out of date; run "
                  "scripts/make_channel_table.py and commit it")
            return 1
        print(f"{args.table.name} is up to date ({json.loads(text)['count']} names)")
        return 0
    args.table.write_text(text, encoding="utf-8")
    print(f"wrote {args.table}: {json.loads(text)['count']} names")
    return 0


if __name__ == "__main__":
    sys.exit(main())
