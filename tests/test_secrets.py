"""Connection profiles and credential encryption.

The threat this defends against is narrow and worth naming: someone who can
read a file on this host. That is why the key must come from somewhere else,
why a redacted DSN must not leak the password's length, and why a profile that
cannot be decrypted is an error rather than a fallback.
"""

from __future__ import annotations

import json
import stat
import sys

import pytest

pytest.importorskip("cryptography")

from aid.secrets import (  # noqa: E402
    CIPHER_PREFIX,
    KEY_ENV,
    Profile,
    ProfileStore,
    SecretsError,
    decrypt,
    encrypt,
    generate_key,
    is_encrypted,
    load_key,
    resolve_dsn,
)

DSN = "postgresql://bi_user:sup3rs3cret@warehouse.acme.com:5439/analytics"


@pytest.fixture
def key():
    return generate_key()


@pytest.fixture
def store(tmp_path):
    return ProfileStore(path=tmp_path / "profiles.json")


@pytest.fixture(autouse=True)
def _no_ambient_config(monkeypatch):
    """Each test states its own environment. Picking up a developer's real
    AID_PROFILE would make these pass or fail by accident."""
    for var in (KEY_ENV, "AID_PROFILE", "AID_DB_DSN", "AID_DB_READONLY"):
        monkeypatch.delenv(var, raising=False)


# --------------------------------------------------------------------------
# the primitive
# --------------------------------------------------------------------------


def test_a_credential_round_trips(key):
    assert decrypt(encrypt(DSN, key), key) == DSN


def test_the_ciphertext_does_not_contain_the_password(key):
    token = encrypt(DSN, key)
    assert "sup3rs3cret" not in token
    assert "warehouse.acme.com" not in token
    assert is_encrypted(token) and token.startswith(CIPHER_PREFIX)


def test_encryption_is_not_deterministic(key):
    """Identical DSNs must not produce identical ciphertext, or the file leaks
    which customers share a database."""
    assert encrypt(DSN, key) != encrypt(DSN, key)


def test_the_wrong_key_fails_loudly(key):
    token = encrypt(DSN, key)
    with pytest.raises(SecretsError, match="could not be decrypted"):
        decrypt(token, generate_key())


def test_plaintext_passes_through_untouched(key):
    """An operator dropping a DSN into the file by hand should get a working
    profile, not a stack trace — but it must stay visibly plaintext."""
    assert decrypt(DSN, key) == DSN
    assert not is_encrypted(DSN)


def test_a_missing_key_is_an_error_not_a_default():
    with pytest.raises(SecretsError, match=KEY_ENV):
        load_key()
    assert load_key(required=False) is None


def test_the_environment_key_is_preferred_over_the_keyring(monkeypatch, key):
    """A deployed process must never silently pick up a stale local key."""
    monkeypatch.setenv(KEY_ENV, key)
    assert load_key() == key


# --------------------------------------------------------------------------
# redaction
# --------------------------------------------------------------------------


def test_a_redacted_dsn_keeps_the_target_and_drops_the_password(key, monkeypatch):
    monkeypatch.setenv(KEY_ENV, key)
    profile = Profile(id="acme", dsn=encrypt(DSN, key))
    redacted = profile.redacted()

    assert "sup3rs3cret" not in redacted
    assert "bi_user" in redacted and "warehouse.acme.com" in redacted
    assert "5439" in redacted and "analytics" in redacted


def test_redaction_does_not_leak_the_password_length(key, monkeypatch):
    """A mask that preserves length leaks length, and a short password is worth
    knowing about."""
    monkeypatch.setenv(KEY_ENV, key)
    short = Profile(id="a", dsn=encrypt("postgresql://u:x@h/d", key)).redacted()
    long = Profile(id="b", dsn=encrypt("postgresql://u:" + "z" * 60 + "@h/d", key)).redacted()
    assert short == long


def test_the_public_view_never_carries_the_secret(key, monkeypatch):
    monkeypatch.setenv(KEY_ENV, key)
    public = Profile(id="acme", dsn=encrypt(DSN, key)).public()
    assert "sup3rs3cret" not in json.dumps(public)
    assert public["encrypted"] is True


def test_redaction_survives_a_missing_key(key):
    """Listing profiles must work on a machine that cannot decrypt them."""
    profile = Profile(id="acme", dsn=encrypt(DSN, key))
    assert profile.redacted() == "<encrypted, key unavailable>"


# --------------------------------------------------------------------------
# the store
# --------------------------------------------------------------------------


def test_a_stored_profile_is_encrypted_on_disk(store, key, monkeypatch):
    monkeypatch.setenv(KEY_ENV, key)
    store.add("acme", DSN, label="Acme replica", readonly=True)

    raw = store.path.read_text(encoding="utf-8")
    assert "sup3rs3cret" not in raw
    assert CIPHER_PREFIX in raw

    loaded = store.get("acme")
    assert loaded.secret() == DSN
    assert loaded.readonly is True and loaded.label == "Acme replica"


def test_adding_the_same_id_twice_is_refused(store, key, monkeypatch):
    monkeypatch.setenv(KEY_ENV, key)
    store.add("acme", DSN)
    with pytest.raises(SecretsError, match="already exists"):
        store.add("acme", DSN)
    store.add("acme", "postgresql://u:p@other/db", overwrite=True)
    assert store.get("acme").secret().endswith("/db")


def test_removing_a_profile(store, key, monkeypatch):
    monkeypatch.setenv(KEY_ENV, key)
    store.add("acme", DSN)
    assert store.remove("acme") is True
    assert store.remove("acme") is False
    assert store.load() == {}


def test_an_absent_file_is_no_profiles_not_an_error(store):
    assert store.load() == {}


def test_a_corrupt_file_is_reported_rather_than_treated_as_empty(store):
    """Silently reading zero profiles would send a run to the env-var DSN —
    quite possibly a different customer's database."""
    store.path.write_text("{not json", encoding="utf-8")
    with pytest.raises(SecretsError, match="unreadable"):
        store.load()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_the_profile_file_is_owner_only(store, key, monkeypatch):
    monkeypatch.setenv(KEY_ENV, key)
    store.add("acme", DSN)
    mode = stat.S_IMODE(store.path.stat().st_mode)
    assert mode & (stat.S_IRGRP | stat.S_IROTH) == 0


# --------------------------------------------------------------------------
# rotation
# --------------------------------------------------------------------------


def test_rotation_re_encrypts_every_credential(store, key, monkeypatch):
    monkeypatch.setenv(KEY_ENV, key)
    store.add("acme", DSN)
    store.add("beta", "postgresql://u:p@beta/db")
    before = store.path.read_text(encoding="utf-8")

    new_key = generate_key()
    assert store.rotate(key, new_key) == 2

    assert store.path.read_text(encoding="utf-8") != before
    assert store.get("acme").secret(new_key) == DSN
    with pytest.raises(SecretsError):
        store.get("acme").secret(key)          # the old key no longer opens it


def test_a_failed_rotation_changes_nothing(store, key, monkeypatch):
    """A half-rotated file needs two different keys to read, and nothing on disk
    records which row needs which."""
    monkeypatch.setenv(KEY_ENV, key)
    store.add("acme", DSN)
    before = store.path.read_text(encoding="utf-8")

    with pytest.raises(SecretsError):
        store.rotate(generate_key(), generate_key())    # wrong "old" key
    assert store.path.read_text(encoding="utf-8") == before


# --------------------------------------------------------------------------
# resolution — which database a run actually reaches
# --------------------------------------------------------------------------


def test_a_named_profile_wins(store, key, monkeypatch):
    monkeypatch.setenv(KEY_ENV, key)
    monkeypatch.setenv("AID_DB_DSN", "postgresql://env:env@env-host/env")
    store.add("acme", DSN, readonly=True)

    dsn, readonly = resolve_dsn("acme", store=store)
    assert dsn == DSN and readonly is True


def test_aid_profile_selects_without_an_argument(store, key, monkeypatch):
    monkeypatch.setenv(KEY_ENV, key)
    store.add("acme", DSN)
    monkeypatch.setenv("AID_PROFILE", "acme")
    assert resolve_dsn(store=store)[0] == DSN


def test_the_env_var_still_works_when_no_profile_is_named(store, monkeypatch):
    """Requiring a keyring to run the bundled demo would be an absurd cost for
    a threat that does not exist there."""
    monkeypatch.setenv("AID_DB_DSN", "postgresql://u:p@localhost/aid")
    dsn, readonly = resolve_dsn(store=store)
    assert dsn == "postgresql://u:p@localhost/aid" and readonly is False


def test_a_typo_in_the_profile_name_never_falls_back(store, key, monkeypatch):
    """Connecting to the wrong customer's database because of a typo is the
    exact failure this whole idea exists to prevent."""
    monkeypatch.setenv(KEY_ENV, key)
    monkeypatch.setenv("AID_DB_DSN", "postgresql://u:p@localhost/aid")
    store.add("acme", DSN)

    with pytest.raises(SecretsError, match="no profile 'acmee'"):
        resolve_dsn("acmee", store=store)


def test_the_readonly_flag_travels_with_the_profile(store, key, monkeypatch):
    """It is a fact about that database, not about this process — so it must
    not come from a global env var once profiles are in use."""
    monkeypatch.setenv(KEY_ENV, key)
    store.add("replica", DSN, readonly=True)
    store.add("scratch", DSN, readonly=False)

    assert resolve_dsn("replica", store=store)[1] is True
    assert resolve_dsn("scratch", store=store)[1] is False
