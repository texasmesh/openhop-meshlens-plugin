"""meshlens/token.py: the token at rest (R2) and token_like_in (R2a)."""

from __future__ import annotations

import json
import os
import stat

import pytest

from meshlens.constants import TOKEN_FILE
from meshlens.token import (
    TokenStore,
    TokenStoreError,
    token_like_in,
    validate_token,
    validate_token_id,
)

TOKEN = "0123456789abcdef" * 4
TOKEN2 = "fedcba9876543210" * 4


def _mode(path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def _write_record(path, mode=0o600, **overrides):
    record = {"token": TOKEN, "token_id": 3, "created_at": 1.0, **overrides}
    path.write_text(json.dumps(record))
    os.chmod(path, mode)


# ---------------------------------------------------------------------- validation

@pytest.mark.parametrize("token", [
    "a" * 20, "Z" * 200, TOKEN, "abc_DEF-123" * 2, "-" * 20,
])
def test_valid_tokens(token):
    assert validate_token(token)


@pytest.mark.parametrize("token", [
    "a" * 19, "a" * 201, "", None, 123, b"a" * 30, "a" * 30 + "\n", "a" * 30 + " ",
    "a" * 30 + "=", "a" * 30 + ".", "ä" * 30, "a" * 15 + "\x00" + "a" * 15,
])
def test_invalid_tokens(token):
    assert not validate_token(token)


def test_token_ids():
    assert validate_token_id(1) and validate_token_id(2**63 - 1)
    for bad in (0, -1, True, 1.0, "1", None, 2**63):
        assert not validate_token_id(bad)


# ---------------------------------------------------------------------- save / load

def test_round_trip_and_mode(tmp_path):
    store = TokenStore(tmp_path)
    assert store.load() is None and store.problem is None
    store.save(TOKEN, 42)
    path = tmp_path / TOKEN_FILE
    assert _mode(path) == 0o600
    assert stat.S_ISREG(os.lstat(path).st_mode)
    record = store.load()
    assert record["token"] == TOKEN and record["token_id"] == 42
    assert isinstance(record["created_at"], float)
    assert set(json.loads(path.read_text())) == {"token", "token_id", "created_at"}
    assert store.problem is None


def test_mode_is_0600_whatever_the_umask(tmp_path):
    old = os.umask(0)
    try:
        TokenStore(tmp_path).save(TOKEN, 1)
    finally:
        os.umask(old)
    assert _mode(tmp_path / TOKEN_FILE) == 0o600


def test_atomic_replace_leaves_no_temp(tmp_path):
    store = TokenStore(tmp_path)
    store.save(TOKEN, 1)
    inode = os.stat(tmp_path / TOKEN_FILE).st_ino
    store.save(TOKEN2, 2)
    assert store.load()["token"] == TOKEN2
    # A new file was renamed into place (not the old one rewritten).
    assert os.stat(tmp_path / TOKEN_FILE).st_ino != inode
    assert sorted(os.listdir(tmp_path)) == [TOKEN_FILE]


def test_failed_write_keeps_old_token_and_cleans_up(tmp_path, monkeypatch):
    store = TokenStore(tmp_path)
    store.save(TOKEN, 1)

    def broken(fd):
        raise OSError("disk full")

    monkeypatch.setattr(os, "fsync", broken)
    with pytest.raises(TokenStoreError) as info:
        store.save(TOKEN2, 2)
    assert TOKEN2 not in str(info.value) and str(tmp_path) not in str(info.value)
    monkeypatch.undo()
    assert store.load()["token"] == TOKEN
    assert sorted(os.listdir(tmp_path)) == [TOKEN_FILE]


def test_save_replaces_a_symlink_without_following_it(tmp_path):
    victim = tmp_path / "victim"
    victim.write_text("keep me")
    data = tmp_path / "data"
    data.mkdir()
    os.symlink(victim, data / TOKEN_FILE)
    TokenStore(data).save(TOKEN, 1)
    assert victim.read_text() == "keep me"
    assert not os.path.islink(data / TOKEN_FILE)
    assert TokenStore(data).load()["token"] == TOKEN


def test_temp_file_symlink_is_never_followed(tmp_path, monkeypatch):
    """A planted symlink at the exact temp name makes save fail, never write through."""
    victim = tmp_path / "victim"
    victim.write_text("keep me")
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr("meshlens.token.secrets.token_hex", lambda n: "ab" * n)
    planted = data / f".{TOKEN_FILE}.{'ab' * 8}.tmp"
    store = TokenStore(data)
    monkeypatch.setattr(store, "_sweep_temps", lambda: None)  # attacker plants after the sweep
    os.symlink(victim, planted)
    with pytest.raises(TokenStoreError, match="could not create"):
        store.save(TOKEN, 1)
    assert victim.read_text() == "keep me"
    assert not (data / TOKEN_FILE).exists()


def test_save_validates(tmp_path):
    store = TokenStore(tmp_path)
    with pytest.raises(ValueError) as info:
        store.save(TOKEN + "!", 1)
    assert TOKEN not in str(info.value)
    with pytest.raises(ValueError):
        store.save(TOKEN, 0)
    with pytest.raises(ValueError):
        store.save(TOKEN, True)
    assert os.listdir(tmp_path) == []


def test_load_refuses_symlink(tmp_path):
    real = tmp_path / "elsewhere"
    _write_record(real)
    data = tmp_path / "data"
    data.mkdir()
    os.symlink(real, data / TOKEN_FILE)
    store = TokenStore(data)
    assert store.load() is None
    assert "symlink" in store.problem


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o700, 0o601, 0o660, 0o666])
def test_load_refuses_wide_mode(tmp_path, mode):
    _write_record(tmp_path / TOKEN_FILE, mode=mode)
    store = TokenStore(tmp_path)
    assert store.load() is None
    assert "0600" in store.problem
    assert TOKEN not in store.problem


def test_load_accepts_narrower_mode(tmp_path):
    _write_record(tmp_path / TOKEN_FILE, mode=0o400)
    assert TokenStore(tmp_path).load()["token_id"] == 3


def test_load_refuses_a_fifo_without_hanging(tmp_path):
    os.mkfifo(tmp_path / TOKEN_FILE, 0o600)
    store = TokenStore(tmp_path)
    assert store.load() is None
    assert "regular file" in store.problem


def test_load_refuses_a_directory(tmp_path):
    (tmp_path / TOKEN_FILE).mkdir(mode=0o700)
    store = TokenStore(tmp_path)
    assert store.load() is None
    assert store.problem


@pytest.mark.parametrize("content", [
    "", "not json", "[]", "{}", json.dumps({"token": "short", "token_id": 1, "created_at": 1}),
    json.dumps({"token": TOKEN, "token_id": 0, "created_at": 1}),
    json.dumps({"token": TOKEN, "token_id": 1}),
    json.dumps({"token": TOKEN, "token_id": 1, "created_at": "now"}),
    '{"token": "%s", "token_id": 1, "created_at": NaN}' % TOKEN,
    json.dumps({"token": TOKEN, "token_id": 1, "created_at": 1, "pad": "x" * 5000}),
])
def test_load_refuses_invalid_content(tmp_path, content):
    path = tmp_path / TOKEN_FILE
    path.write_text(content)
    os.chmod(path, 0o600)
    store = TokenStore(tmp_path)
    assert store.load() is None
    assert store.problem
    assert TOKEN not in store.problem


def test_problem_resets_after_a_good_load(tmp_path):
    store = TokenStore(tmp_path)
    _write_record(tmp_path / TOKEN_FILE, mode=0o644)
    assert store.load() is None and store.problem
    os.chmod(tmp_path / TOKEN_FILE, 0o600)
    assert store.load() is not None and store.problem is None


def test_repr_has_no_token(tmp_path):
    store = TokenStore(tmp_path)
    store.save(TOKEN, 1)
    store.load()
    assert TOKEN not in repr(store) and TOKEN not in repr(vars(store))


# ---------------------------------------------------------------------- clear

def test_clear(tmp_path):
    store = TokenStore(tmp_path)
    store.save(TOKEN, 1)
    store.clear()
    assert not (tmp_path / TOKEN_FILE).exists()
    assert store.load() is None and store.problem is None
    store.clear()  # missing is fine


def test_clear_removes_symlink_not_target_and_stale_temps(tmp_path):
    victim = tmp_path / "victim"
    victim.write_text("keep me")
    data = tmp_path / "data"
    data.mkdir()
    os.symlink(victim, data / TOKEN_FILE)
    stale = data / f".{TOKEN_FILE}.0123456789abcdef.tmp"
    stale.write_text(TOKEN)
    unrelated = data / f".{TOKEN_FILE}.other.tmp"
    unrelated.write_text("not ours")
    TokenStore(data).clear()
    assert victim.read_text() == "keep me"
    assert sorted(os.listdir(data)) == [unrelated.name]


def test_save_sweeps_stale_temps(tmp_path):
    stale = tmp_path / f".{TOKEN_FILE}.0123456789abcdef.tmp"
    stale.write_text(TOKEN2)
    TokenStore(tmp_path).save(TOKEN, 1)
    assert sorted(os.listdir(tmp_path)) == [TOKEN_FILE]


# ---------------------------------------------------------------------- token_like_in

def test_token_like_in():
    assert token_like_in({"openhop_api": {"token": TOKEN, "token_id": 1}})
    assert token_like_in({"a": [1, {"b": [None, "x" * 32]}]})
    assert token_like_in(["x" * 200])
    assert token_like_in(TOKEN)
    assert not token_like_in({"openhop_url": "http://127.0.0.1:8000", "poll_minutes": 5,
                              "map_tiles": False, "companion_trails": False,
                              "schema_version": 1})
    assert not token_like_in({"k": "x" * 31})
    assert not token_like_in({"k": "x" * 201})  # beyond the token pattern
    assert not token_like_in({"k": "x" * 40 + " "})
    assert not token_like_in({"x" * 64: 1})  # keys are not values
    assert not token_like_in({"k": 10**40})
    assert not token_like_in(None)


def test_token_like_in_deep_nesting():
    obj: object = TOKEN
    for _ in range(10_000):
        obj = [obj]
    assert token_like_in({"deep": obj})
