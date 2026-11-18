"""AES-256-GCM encryption under a rotating key-encryption key (LLD 00 section 10).

``HUB_KEK`` is ``kid:base64key,kid2:base64key``; the first entry encrypts, all entries decrypt.
Ciphertext layout is ``nonce (12 bytes) || ciphertext || tag``; the key id is stored next to it.
"""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

NONCE_BYTES = 12


class CryptoError(Exception):
    pass


@dataclass(frozen=True)
class Encrypted:
    kek_id: str
    blob: bytes


class KeyRing:
    def __init__(self, keys: dict[str, bytes], active_id: str) -> None:
        if active_id not in keys:
            raise CryptoError("active key id missing from key ring")
        for kid, key in keys.items():
            if len(key) != 32:
                raise CryptoError(f"key {kid} must be 32 bytes for AES-256")
        self._keys = keys
        self.active_id = active_id

    @classmethod
    def parse(cls, spec: str) -> KeyRing:
        keys: dict[str, bytes] = {}
        order: list[str] = []
        for part in (p.strip() for p in spec.split(",")):
            if not part:
                continue
            kid, sep, encoded = part.partition(":")
            if not sep or not kid:
                raise CryptoError("HUB_KEK entries must look like kid:base64key")
            try:
                keys[kid] = base64.b64decode(encoded, validate=True)
            except ValueError as exc:
                raise CryptoError(f"key {kid} is not valid base64") from exc
            order.append(kid)
        if not order:
            raise CryptoError("HUB_KEK is empty")
        return cls(keys, order[0])

    @staticmethod
    def generate_spec(kid: str = "k1") -> str:
        return f"{kid}:{base64.b64encode(os.urandom(32)).decode()}"

    def encrypt(self, plaintext: bytes, aad: bytes | None = None) -> Encrypted:
        nonce = os.urandom(NONCE_BYTES)
        sealed = AESGCM(self._keys[self.active_id]).encrypt(nonce, plaintext, aad)
        return Encrypted(self.active_id, nonce + sealed)

    def decrypt(self, value: Encrypted, aad: bytes | None = None) -> bytes:
        key = self._keys.get(value.kek_id)
        if key is None:
            raise CryptoError(f"unknown key id {value.kek_id}")
        nonce, sealed = value.blob[:NONCE_BYTES], value.blob[NONCE_BYTES:]
        try:
            return AESGCM(key).decrypt(nonce, sealed, aad)
        except InvalidTag as exc:
            raise CryptoError("ciphertext failed authentication") from exc
