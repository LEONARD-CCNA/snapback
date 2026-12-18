"""Encryption and object naming.

Every repository has one random 64-byte master key: 32 bytes encrypt data
with AES-256-GCM and 32 bytes name chunks with HMAC-SHA256. The master key is
stored in the repository config, encrypted with a key derived from the
passphrase by scrypt, so the passphrase can be changed without re-encrypting
the backups.

Chunks are named by a keyed hash rather than a plain SHA-256 so that someone
holding the repository but not the passphrase can't test whether a known
file is in the backup.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

NONCE = 12
KEY_AAD = b"snapback master key"

# scrypt with N=2^15, r=8 uses 32 MiB of memory and takes a fraction of a
# second, which makes guessing passphrases slow.
DEFAULT_KDF = {"name": "scrypt", "n": 2**15, "r": 8, "p": 1}


class CryptoError(Exception):
    """Data could not be decrypted: wrong key, or it was changed or damaged."""


class WrongPassphrase(CryptoError):
    pass


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def unb64(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"), validate=True)


def derive(passphrase: str, kdf: dict) -> bytes:
    if kdf.get("name") != "scrypt":
        raise CryptoError(f"unknown key derivation {kdf.get('name')!r}")
    n, r, p = int(kdf["n"]), int(kdf["r"]), int(kdf["p"])
    return hashlib.scrypt(
        passphrase.encode("utf-8"),
        salt=unb64(kdf["salt"]),
        n=n,
        r=r,
        p=p,
        maxmem=256 * n * r + (1 << 20),
        dklen=32,
    )


class Key:
    """The repository master key."""

    def __init__(self, master: bytes):
        if len(master) != 64:
            raise ValueError("master key must be 64 bytes")
        self._master = master
        self._aead = AESGCM(master[:32])
        self._id_key = master[32:]

    @classmethod
    def generate(cls) -> "Key":
        return cls(os.urandom(64))

    def object_id(self, data: bytes) -> str:
        return hmac.new(self._id_key, data, hashlib.sha256).hexdigest()

    def seal(self, data: bytes, aad: bytes) -> bytes:
        nonce = os.urandom(NONCE)
        return nonce + self._aead.encrypt(nonce, data, aad)

    def open(self, blob: bytes, aad: bytes) -> bytes:
        if len(blob) < NONCE + 16:
            raise CryptoError("too short to be encrypted data")
        try:
            return self._aead.decrypt(blob[:NONCE], blob[NONCE:], aad)
        except InvalidTag:
            raise CryptoError("authentication failed") from None

    def wrap(self, passphrase: str, kdf_params: dict | None = None) -> dict:
        """Encrypt the master key with a passphrase, for the config file."""
        kdf = dict(DEFAULT_KDF if kdf_params is None else kdf_params)
        kdf["salt"] = b64(os.urandom(16))
        wrapping = AESGCM(derive(passphrase, kdf))
        nonce = os.urandom(NONCE)
        return {"kdf": kdf, "data": b64(nonce + wrapping.encrypt(nonce, self._master, KEY_AAD))}

    @classmethod
    def unwrap(cls, passphrase: str, wrapped: dict) -> "Key":
        blob = unb64(wrapped["data"])
        wrapping = AESGCM(derive(passphrase, wrapped["kdf"]))
        try:
            master = wrapping.decrypt(blob[:NONCE], blob[NONCE:], KEY_AAD)
        except InvalidTag:
            raise WrongPassphrase("wrong passphrase") from None
        return cls(master)
