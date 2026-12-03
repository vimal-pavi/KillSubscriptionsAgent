"""Encryption for secrets at rest (Gmail refresh tokens)."""
from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken


class SecretBox:
    def __init__(self, master_key: str):
        try:
            self._f = Fernet(master_key.encode())
        except Exception as e:  # noqa: BLE001
            raise ValueError("KILLSUBS_MASTER_KEY is not a valid Fernet key") from e

    @staticmethod
    def new_key() -> str:
        return Fernet.generate_key().decode()

    def encrypt(self, plaintext: str) -> bytes:
        return self._f.encrypt(plaintext.encode())

    def decrypt(self, token: bytes) -> str:
        try:
            return self._f.decrypt(token).decode()
        except InvalidToken as e:
            raise ValueError("Could not decrypt stored secret: wrong KILLSUBS_MASTER_KEY?") from e
