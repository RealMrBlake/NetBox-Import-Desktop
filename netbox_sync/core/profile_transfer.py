"""Export and import of a single customer profile as a portable file.

Stored secrets are protected with DPAPI and only readable by the Windows account
that saved them, so they cannot travel as they are. An export either leaves all
secrets out or encrypts them with a password (scrypt + AES-GCM)::

    {"format": "netbox-synchronizer-profile", "version": 1, "app_version": "...",
     "created": "...", "profile": {... without secrets ...},
     "secrets": null | {"kdf": "scrypt", "salt": b64, "nonce": b64, "data": b64}}
"""

import base64
import copy
import json
import os
import time

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from netbox_sync import APP_VERSION
from netbox_sync.core.config import SECRET_KEYS, empty_profile

FILE_FORMAT = "netbox-synchronizer-profile"
FILE_SUFFIX = ".nbprofile"
FORMAT_VERSION = 1
PROFILE_SECRETS = ("netbox_token", "agent_key")
SECRET_LISTS = ("sources", "switches", "snmp_credentials")
_SCRYPT = {"n": 2 ** 15, "r": 8, "p": 1}


class ProfileTransferError(ValueError):
    """The file is not a profile export, or the password is wrong."""


def _key(password, salt, params):
    return Scrypt(salt=salt, length=32, **params).derive(password.encode("utf-8"))


def _split(profile):
    """Return ``(profile without secrets and runtime keys, secrets)``."""
    plain = {key: copy.deepcopy(value) for key, value in profile.items() if not key.startswith("_")}
    secrets = {key: plain.pop(key, "") for key in PROFILE_SECRETS}
    for list_key in SECRET_LISTS:
        items, hidden = [], []
        for record in plain.get(list_key) or []:
            item = {key: value for key, value in record.items() if not key.startswith("_")}
            hidden.append({key: item.pop(key) for key in SECRET_KEYS if key in item})
            items.append(item)
        plain[list_key] = items
        secrets[list_key] = hidden
    return plain, secrets


def build_profile_export(profile, password=None):
    """Export data for one profile; secrets only when a password is given."""
    plain, secrets = _split(profile)
    sealed = None
    if password:
        salt, nonce = os.urandom(16), os.urandom(12)
        data = AESGCM(_key(password, salt, _SCRYPT)).encrypt(
            nonce, json.dumps(secrets, ensure_ascii=False).encode("utf-8"), FILE_FORMAT.encode())
        sealed = {"kdf": "scrypt", **_SCRYPT, "salt": base64.b64encode(salt).decode(),
                  "nonce": base64.b64encode(nonce).decode(), "data": base64.b64encode(data).decode()}
    return {"format": FILE_FORMAT, "version": FORMAT_VERSION, "app_version": APP_VERSION,
            "created": time.strftime("%Y-%m-%dT%H:%M:%S"), "profile": plain, "secrets": sealed}


def has_secrets(data):
    return bool(data.get("secrets"))


def read_profile_export(path):
    try:
        with open(path, "r", encoding="utf-8") as stream:
            data = json.load(stream)
    except json.JSONDecodeError as error:
        raise ProfileTransferError(f"Keine gültige JSON-Datei: {error}") from error
    if not isinstance(data, dict) or data.get("format") != FILE_FORMAT or not isinstance(data.get("profile"), dict):
        raise ProfileTransferError("Die Datei ist kein Profil-Export des NetBox Synchronizers.")
    if int(data.get("version", 0)) > FORMAT_VERSION:
        raise ProfileTransferError("Der Profil-Export stammt aus einer neueren Programmversion.")
    return data


def write_profile_export(path, data):
    temp = f"{path}.tmp"
    with open(temp, "w", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2, ensure_ascii=False)
    os.replace(temp, path)


def profile_from_export(data, name=None, password=None):
    """Rebuild a profile from export data; secrets need the export password."""
    profile = empty_profile(name or data["profile"].get("name", "").strip() or "Importiert")
    profile.update({key: copy.deepcopy(value) for key, value in data["profile"].items()
                    if key in profile and key != "name"})
    profile["clients"] = {**empty_profile("")["clients"], **(data["profile"].get("clients") or {})}
    sealed = data.get("secrets")
    if not sealed or password is None:
        return profile
    try:
        params = {key: int(sealed[key]) for key in ("n", "r", "p")}
        plain = AESGCM(_key(password, base64.b64decode(sealed["salt"]), params)).decrypt(
            base64.b64decode(sealed["nonce"]), base64.b64decode(sealed["data"]), FILE_FORMAT.encode())
    except InvalidTag as error:
        raise ProfileTransferError("Falsches Passwort.") from error
    except (KeyError, ValueError, TypeError) as error:
        raise ProfileTransferError("Die verschlüsselten Zugangsdaten sind beschädigt.") from error
    secrets = json.loads(plain)
    for key in PROFILE_SECRETS:
        profile[key] = secrets.get(key, "")
    for list_key in SECRET_LISTS:
        for record, hidden in zip(profile.get(list_key) or [], secrets.get(list_key) or []):
            record.update(hidden)
    return profile
