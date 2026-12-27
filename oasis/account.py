"""Who owns this app: the app password (hashed) and the VeSync login (encrypted), both set in the app and kept in the
database. The encryption key comes from the environment, so a copy of the database alone does not give the login away."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time

from cryptography.fernet import Fernet, InvalidToken

from .store import Store

ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # nothing that looks alike
MIN_PASSWORD, MIN_KEY = 12, 32


def _hash(password: str, salt: str) -> str:
    return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1).hex()


class Account:
    """The app and its code are public, so the first visitor must prove they own the server: they need the
    setup code, which only appears in the server log. It is long enough that guessing it is hopeless."""

    def __init__(self, store: Store, storage_key: str = "", reset: str = ""):
        self.store, self.storage_key = store, storage_key
        if reset and reset != store.get("reset"):  # once per value, so leaving it set does no harm
            store.delete("account")
            store.put("reset", reset)
        self.data: dict | None = store.get("account")
        self.code = None if self.data else "-".join(
            "".join(secrets.choice(ALPHABET) for _ in range(4)) for _ in range(3))

    @property
    def vesync(self) -> tuple[str, str, str] | None:
        """The stored login, or None if there is none or this key cannot open it."""
        if not (self.data and self.can_store):
            return None
        try:
            return tuple(json.loads(self._box(self.data["salt"]).decrypt(self.data["vesync"])))
        except InvalidToken:
            return None

    @property
    def can_store(self) -> bool:
        return len(self.storage_key) >= MIN_KEY

    def _box(self, salt: str) -> Fernet:
        key = hashlib.scrypt(self.storage_key.encode(), salt=b"vesync" + bytes.fromhex(salt), n=2**14, r=8, p=1,
                             dklen=32)
        return Fernet(base64.urlsafe_b64encode(key))

    def _seal(self, vesync: tuple[str, str, str], salt: str) -> str:
        if not self.can_store:
            raise ValueError("No storage key")
        return self._box(salt).encrypt(json.dumps(vesync).encode()).decode()

    def code_ok(self, code: str) -> bool:
        def plain(s):
            return "".join(c for c in s.lower() if c.isalnum()).encode()
        return self.code is not None and hmac.compare_digest(plain(code), plain(self.code))

    def create(self, password: str, vesync: tuple[str, str, str]):
        salt = secrets.token_hex(16)
        self._save({"salt": salt, "hash": _hash(password, salt), "key": secrets.token_hex(32),
                    "vesync": self._seal(vesync, salt)})
        self.code = None

    def set_vesync(self, vesync: tuple[str, str, str]):
        self._save({**self.data, "vesync": self._seal(vesync, self.data["salt"])})

    def _save(self, data: dict):
        self.store.put("account", data)
        self.data = data

    def password_ok(self, password: str) -> bool:
        return self.data is not None and hmac.compare_digest(_hash(password, self.data["salt"]), self.data["hash"])

    def sign(self, exp: int) -> str:
        return f"{exp}.{hmac.new(bytes.fromhex(self.data['key']), str(exp).encode(), 'sha256').hexdigest()}"

    def session_ok(self, cookie: str) -> bool:
        exp = cookie.split(".")[0]
        return (self.data is not None and exp.isascii() and exp.isdigit() and len(exp) < 12 and int(exp) > time.time()
                and hmac.compare_digest(cookie.encode(), self.sign(int(exp)).encode()))
