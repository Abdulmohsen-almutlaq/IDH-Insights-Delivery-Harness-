"""Connection profiles, with the credential encrypted at rest.

**What this does not encrypt, and why.** The obvious candidate is
`runs/<id>/extract.parquet`, and encrypting it here would be a mistake. The
sandbox bind-mounts that file and runs model-written code against it with
`--network=none` and, in its own words, "no credentials in the environment".
Encrypting it means the key must travel *into* that container — handing a
decryption key to the least trusted component in the system, to protect a file
it is already allowed to read. Extracts are protected by the disk they sit on
(LUKS, EBS/GCE volume encryption, BitLocker) and by the retention sweep in
`aid/retention.py`, which deletes them.

What genuinely needs encrypting is the thing that is plaintext today: the
database password. `AID_DB_DSN` carries it, so it lives in `.env`, in the
process environment, and in the shell history of whoever exported it. A DSN is
also the unit a customer maps to — one profile per database — so this is the
seam per-customer separation is built on later.

**The key never lives next to the ciphertext.** `AID_SECRET_KEY` comes from the
environment, a secret manager, or the OS keyring. A key stored in the same
directory as the profiles would make the encryption decorative: anyone who can
read one can read the other, which is the only threat this defends against.
"""

from __future__ import annotations

import base64
import json
import os
import stat
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
PROFILES_PATH = REPO / "profiles.json"

KEY_ENV = "AID_SECRET_KEY"
KEYRING_SERVICE = "aid"
KEYRING_USER = "secret-key"

# Marks a value this module encrypted, so a plaintext DSN pasted into the file
# by hand is recognised as plaintext rather than fed to the decrypter and
# reported as corruption.
CIPHER_PREFIX = "enc:v1:"


class SecretsError(RuntimeError):
    """Key missing, key wrong, or ciphertext damaged. Never silently ignored."""


# --------------------------------------------------------------------------
# the key
# --------------------------------------------------------------------------


def generate_key() -> str:
    from cryptography.fernet import Fernet

    return Fernet.generate_key().decode()


def load_key(required: bool = True) -> str | None:
    """The key, from the environment or the OS keyring. Never from disk here.

    Environment first: it is what a container, a systemd unit and a secret
    manager all inject, and it is the only one available on a headless host.
    The keyring is the developer-laptop convenience, tried second so a deployed
    process never silently picks up a stale local key.
    """
    key = (os.environ.get(KEY_ENV) or "").strip()
    if key:
        return key

    try:
        import keyring

        stored = keyring.get_password(KEYRING_SERVICE, KEYRING_USER)
        if stored:
            return stored.strip()
    except Exception:                              # noqa: BLE001
        # No backend, a locked keyring, a headless box. Not an error on its own
        # — the environment is the supported path and it simply was not set.
        pass

    if required:
        raise SecretsError(
            f"no encryption key. Set {KEY_ENV}, or run `aid secrets init` to "
            f"generate one and store it in your OS keyring.")
    return None


# --------------------------------------------------------------------------
# encrypt / decrypt
# --------------------------------------------------------------------------


def encrypt(plaintext: str, key: str | None = None) -> str:
    from cryptography.fernet import Fernet

    try:
        token = Fernet((key or load_key()).encode()).encrypt(plaintext.encode())
    except SecretsError:
        raise
    except Exception as exc:                       # noqa: BLE001
        raise SecretsError(f"could not encrypt: {type(exc).__name__}: {exc}") from exc
    return CIPHER_PREFIX + token.decode()


def decrypt(value: str, key: str | None = None) -> str:
    """Decrypt, or return the value unchanged if it was never encrypted.

    Passing plaintext through is deliberate: an operator editing profiles.json
    to drop in a DSN by hand should get a working profile, not a stack trace.
    `Profile.encrypted` reports which happened, so "this one is in the clear"
    stays visible rather than being smoothed over.
    """
    if not value.startswith(CIPHER_PREFIX):
        return value

    from cryptography.fernet import Fernet, InvalidToken

    token = value[len(CIPHER_PREFIX):].encode()
    try:
        return Fernet((key or load_key()).encode()).decrypt(token).decode()
    except SecretsError:
        raise
    except InvalidToken as exc:
        raise SecretsError(
            f"the stored credential could not be decrypted with the current "
            f"{KEY_ENV}. The key changed, or {PROFILES_PATH.name} came from "
            f"another machine.") from exc
    except Exception as exc:                       # noqa: BLE001
        raise SecretsError(f"could not decrypt: {type(exc).__name__}: {exc}") from exc


def is_encrypted(value: str) -> bool:
    return value.startswith(CIPHER_PREFIX)


# --------------------------------------------------------------------------
# profiles
# --------------------------------------------------------------------------


@dataclass
class Profile:
    """One database this installation can point at. One per customer, later."""

    id: str
    label: str = ""
    dsn: str = ""                       # as stored: ciphertext or plaintext
    readonly: bool = False              # the connector that never issues DDL
    created_at: str = ""

    @property
    def encrypted(self) -> bool:
        return is_encrypted(self.dsn)

    def secret(self, key: str | None = None) -> str:
        """The usable DSN. Decrypts on demand and is never persisted decrypted."""
        return decrypt(self.dsn, key)

    def redacted(self) -> str:
        """Safe to print, log and return over HTTP.

        The password is removed rather than starred over its real length: a mask
        that preserves length leaks length, and a short password is worth
        knowing about.
        """
        from psycopg.conninfo import conninfo_to_dict

        if self.encrypted:
            try:
                raw = self.secret()
            except SecretsError:
                return "<encrypted, key unavailable>"
        else:
            raw = self.dsn
        try:
            parts = conninfo_to_dict(raw)
        except Exception:                          # noqa: BLE001
            return "<unparseable>"
        user = parts.get("user") or ""
        host = parts.get("host") or "(socket)"
        port = parts.get("port") or ""
        dbname = parts.get("dbname") or ""
        at = f"{user}@" if user else ""
        colon = f":{port}" if port else ""
        return f"postgresql://{at}{host}{colon}/{dbname}"

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id, "label": self.label, "readonly": self.readonly,
            "created_at": self.created_at, "encrypted": self.encrypted,
            "dsn": self.redacted(),
        }


@dataclass
class ProfileStore:
    path: Path = field(default_factory=lambda: PROFILES_PATH)

    def load(self) -> dict[str, Profile]:
        if not self.path.is_file():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SecretsError(f"{self.path.name} is unreadable: {exc}") from exc
        return {p["id"]: Profile(**p) for p in raw.get("profiles", [])}

    def save(self, profiles: dict[str, Profile]) -> Path:
        """Atomic, and owner-only.

        The file holds ciphertext, but the mode is still tightened: a profile
        added by hand is plaintext until someone encrypts it, and the moment
        after a key rotation is exactly when a readable file matters most.
        """
        payload = {"profiles": [vars(p) for p in profiles.values()]}
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)     # 0600; a no-op on Windows
        except OSError:
            pass
        tmp.replace(self.path)
        return self.path

    def add(self, profile_id: str, dsn: str, *, label: str = "",
            readonly: bool = False, key: str | None = None,
            overwrite: bool = False) -> Profile:
        profiles = self.load()
        if profile_id in profiles and not overwrite:
            raise SecretsError(
                f"profile {profile_id!r} already exists; pass overwrite to replace it")

        profile = Profile(
            id=profile_id, label=label or profile_id,
            dsn=encrypt(dsn, key), readonly=readonly,
            created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        profiles[profile_id] = profile
        self.save(profiles)
        return profile

    def remove(self, profile_id: str) -> bool:
        profiles = self.load()
        if profiles.pop(profile_id, None) is None:
            return False
        self.save(profiles)
        return True

    def get(self, profile_id: str) -> Profile | None:
        return self.load().get(profile_id)

    def rotate(self, old_key: str, new_key: str) -> int:
        """Re-encrypt every credential under a new key. Returns how many.

        Read with the old key, write with the new, one atomic save. A rotation
        that half-succeeds leaves a file whose rows need different keys, and
        nothing records which is which — so it is all or nothing.
        """
        profiles = self.load()
        rewritten: dict[str, Profile] = {}
        for pid, profile in profiles.items():
            plaintext = decrypt(profile.dsn, old_key) if profile.encrypted else profile.dsn
            rewritten[pid] = Profile(
                id=profile.id, label=profile.label, dsn=encrypt(plaintext, new_key),
                readonly=profile.readonly, created_at=profile.created_at,
            )
        self.save(rewritten)
        return len(rewritten)


# --------------------------------------------------------------------------
# resolution
# --------------------------------------------------------------------------


def active_profile_id() -> str | None:
    value = (os.environ.get("AID_PROFILE") or "").strip()
    return value or None


def resolve_dsn(profile_id: str | None = None,
                store: ProfileStore | None = None) -> tuple[str, bool]:
    """The DSN to connect with, and whether it must use the read-only connector.

    Order: the named profile, then `AID_PROFILE`, then `AID_DB_DSN`. The env var
    stays supported and stays first-class — it is how the local Docker database
    is reached, and requiring a keyring to run the bundled demo would be an
    absurd cost for a threat that does not exist there.

    A profile that is asked for by name and does not exist is an error, never a
    silent fall back to the env var: connecting to the wrong customer's database
    because of a typo is the exact failure this whole idea exists to prevent.
    """
    store = store or ProfileStore()
    wanted = profile_id or active_profile_id()

    if wanted:
        profile = store.get(wanted)
        if profile is None:
            known = sorted(store.load())
            raise SecretsError(
                f"no profile {wanted!r}. Known: {known or '(none)'}. "
                f"Add one with `aid secrets add`.")
        return profile.secret(), profile.readonly

    dsn = os.environ.get("AID_DB_DSN")
    if not dsn:
        from aid.db.postgres import DEFAULT_DSN

        dsn = DEFAULT_DSN
    readonly = (os.environ.get("AID_DB_READONLY") or "").strip().lower() in {
        "1", "true", "yes", "on"}
    return dsn, readonly
