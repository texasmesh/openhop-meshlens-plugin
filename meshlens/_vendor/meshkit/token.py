"""The openHop API token at rest (Mesh Lens docs/DESIGN.md, Revision 1, R2 and R2a).

The token is administrator-equivalent. It lives only in ``<data>/openhop_token``: JSON
``{"token", "token_id", "created_at"}``, mode 0600, written through a temp file created
O_CREAT|O_EXCL|O_NOFOLLOW and renamed over the old one, read with O_NOFOLLOW. No message
built here ever contains the token.
"""

from __future__ import annotations

import errno
import json
import math
import os
import re
import secrets
import stat
import time
from pathlib import Path
from typing import Any

TOKEN_FILE = "openhop_token"
TOKEN_FILE_MAX_BYTES = 4096
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{20,200}")  # use fullmatch, never match
TOKEN_LIKE_MIN = 32  # token_like_in: shorter strings are not flagged
_TOKEN_ID_MAX = 2**63 - 1  # openHop's SQLite rowid
_TMP_RE = re.compile(re.escape(f".{TOKEN_FILE}.") + r"[0-9a-f]{16}\.tmp")
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


class TokenStoreError(Exception):
    """A short message, safe to show in the UI (never the token or a path)."""


def validate_token(token: Any) -> bool:
    """20-200 chars of ``[A-Za-z0-9_-]`` (openHop's own are 64 hex chars)."""
    return type(token) is str and TOKEN_RE.fullmatch(token) is not None


def validate_token_id(token_id: Any) -> bool:
    """A positive int (not a bool), as openHop's ``token_id``."""
    return type(token_id) is int and 0 < token_id <= _TOKEN_ID_MAX


def token_like_in(obj: Any) -> bool:
    """True if any string value anywhere in ``obj`` (nested dicts and lists) looks like a
    token: the token pattern, at least TOKEN_LIKE_MIN chars. For R2a's ``token_in_config``.
    Keys are not checked. Iterative, so any nesting depth is fine."""
    stack = [obj]
    while stack:
        item = stack.pop()
        if type(item) is str:
            if len(item) >= TOKEN_LIKE_MIN and TOKEN_RE.fullmatch(item):
                return True
        elif isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return False


class TokenStore:
    """``<data_dir>/openhop_token``. Not shared between threads without a lock."""

    def __init__(self, data_dir: Path | str):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / TOKEN_FILE
        # Why the last load() returned None for a file that exists (None when it worked or
        # there was simply no file). Short and token-free: the service shows it as a problem.
        self.problem: str | None = None

    def __repr__(self) -> str:
        return f"TokenStore({str(self.data_dir)!r})"

    # ---------------------------------------------------------------- load

    def load(self) -> dict | None:
        """``{"token", "token_id", "created_at"}``, or None.

        None with ``problem`` None: no token file. None with ``problem`` set: the file is a
        symlink, not a regular file, not ours, readable by anyone else (mode wider than
        0600), too large, or not a valid token record. Such a file is left in place (clear()
        removes it); it is never used.
        """
        self.problem = None
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _O_CLOEXEC)
        except FileNotFoundError:
            return None
        except OSError as exc:
            # O_NOFOLLOW on a symlink: ELOOP (Linux, macOS) or EMLINK (FreeBSD).
            if exc.errno in (errno.ELOOP, errno.EMLINK):
                return self._refuse("token file is a symlink; refused")
            return self._refuse("token file is unreadable")
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return self._refuse("token file is not a regular file; refused")
            if st.st_uid != os.getuid():
                return self._refuse("token file is not owned by this user; refused")
            if stat.S_IMODE(st.st_mode) & ~0o600:
                return self._refuse("token file permissions are wider than 0600; refused")
            if st.st_size > TOKEN_FILE_MAX_BYTES:
                return self._refuse("token file is too large; refused")
            raw = _read_all(fd, TOKEN_FILE_MAX_BYTES + 1)
        except OSError:
            return self._refuse("token file is unreadable")
        finally:
            os.close(fd)
        if len(raw) > TOKEN_FILE_MAX_BYTES:
            return self._refuse("token file is too large; refused")
        record = _parse(raw)
        if record is None:
            return self._refuse("token file is not valid")
        return record

    def _refuse(self, problem: str) -> None:
        self.problem = problem
        return None

    # ---------------------------------------------------------------- save / clear

    def save(self, token: str, token_id: int) -> None:
        """Write the token atomically: a fresh 0600 temp file (O_EXCL|O_NOFOLLOW), fsync,
        rename over ``openhop_token`` (rename replaces a symlink, never follows it), fsync
        the directory. Raises ValueError on a bad token or id, TokenStoreError on I/O."""
        if not validate_token(token):
            raise ValueError("invalid token")
        if not validate_token_id(token_id):
            raise ValueError("invalid token_id")
        record = {"token": token, "token_id": token_id, "created_at": time.time()}
        data = json.dumps(record, separators=(",", ":")).encode("ascii")
        self._sweep_temps()
        tmp = self.data_dir / f".{TOKEN_FILE}.{secrets.token_hex(8)}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _O_CLOEXEC
        try:
            fd = os.open(tmp, flags, 0o600)
        except OSError:
            raise TokenStoreError("could not create the token file") from None
        # From here on the temp file is ours: every failure path removes it.
        try:
            try:
                os.fchmod(fd, 0o600)  # exact, whatever the umask
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view):]
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, self.path)
        except BaseException as exc:
            _unlink_quietly(tmp)
            if not isinstance(exc, Exception):
                raise
            raise TokenStoreError("could not write the token file") from None
        self._fsync_dir()

    def clear(self) -> None:
        """Remove the token file (a symlink there is removed, not followed) and any temp
        file a crashed save() left behind. A missing file is fine."""
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        except OSError:
            raise TokenStoreError("could not remove the token file") from None
        self._sweep_temps()
        self.problem = None
        self._fsync_dir()

    def _sweep_temps(self) -> None:
        try:
            names = os.listdir(self.data_dir)
        except OSError:
            return
        for name in names:
            if _TMP_RE.fullmatch(name):
                _unlink_quietly(self.data_dir / name)

    def _fsync_dir(self) -> None:
        try:
            fd = os.open(self.data_dir, os.O_RDONLY | _O_CLOEXEC)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass  # not supported for directories everywhere; the rename itself is atomic
        finally:
            os.close(fd)


def _read_all(fd: int, limit: int) -> bytes:
    buf = bytearray()
    while len(buf) < limit:
        chunk = os.read(fd, limit - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def _parse(raw: bytes) -> dict | None:
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(obj, dict):
        return None
    token, token_id, created_at = obj.get("token"), obj.get("token_id"), obj.get("created_at")
    if not validate_token(token) or not validate_token_id(token_id):
        return None
    if (type(created_at) not in (int, float) or not math.isfinite(created_at)
            or created_at < 0):
        return None
    return {"token": token, "token_id": token_id, "created_at": float(created_at)}


def _unlink_quietly(path: Path) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass
