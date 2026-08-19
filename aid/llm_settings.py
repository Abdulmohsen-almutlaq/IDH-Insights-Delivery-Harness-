"""The model connection, stored instead of exported.

`LlmConfig.from_env()` reads `AID_LLM_*`, which is right for a server someone
configured deliberately and wrong for a container someone is setting up through
a browser: env vars cannot be changed from inside a running process, and a
restart to add an API key is a bad first experience.

So this is a second, lower-priority source. **The environment always wins** —
an operator who exported `AID_LLM_API_KEY` said what they wanted and is not
overruled by a file. This fills absences, exactly like `harden_dsn` does.

The key is encrypted with the same machinery that protects database
credentials (`aid/secrets.py`), under a key that deliberately does not live
beside it. Without `AID_SECRET_KEY` this refuses to store anything rather than
writing a plaintext key to disk — a credential typed into a browser must not
end up less protected than one typed into a terminal.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from aid.secrets import SecretsError, decrypt, encrypt, load_key
from aid.workspace import REPO

SETTINGS_PATH = REPO / "llm.json"

# Everything except the key. Stored in the clear because none of it is secret
# and all of it is useful to read at a glance in the file itself.
PLAIN_FIELDS = ("provider", "model", "base_url", "max_tokens",
                "structured_mode", "thinking", "reasoning_effort")


def path() -> Path:
    override = (os.environ.get("AID_LLM_SETTINGS_PATH") or "").strip()
    return Path(override) if override else SETTINGS_PATH


def storable() -> bool:
    """Whether a key could be stored right now.

    Asked before offering the form, so an operator is told what is missing
    instead of typing a credential into a field that will refuse it.
    """
    try:
        return load_key(required=True) is not None
    except SecretsError:
        return False


def load() -> dict[str, Any]:
    """The stored settings, with the key decrypted. `{}` when there are none.

    A file that cannot be decrypted returns the non-secret half rather than
    raising: the provider and model are still worth showing, and "your key
    cannot be read" is a more useful thing for the UI to say than a blank page.
    """
    target = path()
    if not target.is_file():
        return {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}

    out = {k: raw[k] for k in PLAIN_FIELDS if raw.get(k)}
    if raw.get("api_key"):
        try:
            out["api_key"] = decrypt(raw["api_key"])
        except SecretsError as exc:
            out["api_key_error"] = str(exc)
    return out


def save(**fields: Any) -> dict[str, Any]:
    """Store a model connection. Returns the redacted result.

    Merges rather than replaces, so setting a model does not silently drop the
    key that was already there — the UI sends one field at a time and a
    replace would make each save undo the last.
    """
    if "api_key" in fields and fields["api_key"] and not storable():
        raise SecretsError(
            "no encryption key, so the API key cannot be stored safely. Run "
            "`aid secrets init` (or set AID_SECRET_KEY) and try again. Storing "
            "it unencrypted is not offered."
        )

    target = path()
    existing: dict[str, Any] = {}
    if target.is_file():
        try:
            existing = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            existing = {}

    for name, value in fields.items():
        if value is None:
            continue
        if name == "api_key":
            # An empty string is "forget it", which is different from "leave it
            # alone" — the second is expressed by not sending the field at all.
            existing["api_key"] = encrypt(value) if value else ""
        elif name in PLAIN_FIELDS:
            existing[name] = value

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(existing, indent=2), encoding="utf-8")
    try:
        # Owner-only. Belt and braces on top of the encryption: the ciphertext
        # is useless without the key, but there is no reason to hand it out.
        target.chmod(0o600)
    except OSError:
        pass                                   # Windows and some mounts: no-op
    return status()


def clear() -> dict[str, Any]:
    """Forget the stored connection entirely."""
    target = path()
    if target.is_file():
        target.unlink()
    return status()


def status() -> dict[str, Any]:
    """What the UI renders. Never contains the key.

    Reports which source each value came from, because "I set that env var and
    the page shows something else" is otherwise unexplainable — and with env
    winning over the file, it is a question that will be asked.
    """
    # The same .env `LlmConfig.from_env` reads. Without this the page reports
    # "no key" on an install whose key is sitting in .env and working fine.
    try:
        from aid.llm import _load_dotenv

        _load_dotenv()
    except Exception:               # noqa: BLE001, S110 — .env is optional, and
        pass                        # failing to read it must not blank the page

    stored = load()
    env_key = bool((os.environ.get("AID_LLM_API_KEY") or "").strip())
    stored_key = bool(stored.get("api_key"))

    provider = (os.environ.get("AID_LLM_PROVIDER") or "").strip() or stored.get("provider")
    model = (os.environ.get("AID_LLM_MODEL") or "").strip() or stored.get("model")
    base_url = (os.environ.get("AID_LLM_BASE_URL") or "").strip() or stored.get("base_url")

    return {
        "provider": provider or None,
        "model": model or None,
        "base_url": base_url or None,
        # Length only. Enough to tell a pasted key from a truncated one, and
        # not enough to be worth intercepting.
        "key_set": env_key or stored_key,
        "key_length": len((os.environ.get("AID_LLM_API_KEY") or "").strip())
                      or len(stored.get("api_key") or ""),
        "key_source": "environment" if env_key else ("stored" if stored_key else None),
        # `local` servers legitimately need no key, so "no key" is only a
        # problem for the three providers that authenticate.
        "key_required": (provider or "anthropic") != "local",
        "storable": storable(),
        "error": stored.get("api_key_error"),
    }
