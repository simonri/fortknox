"""AES-256-GCM sealing in the one layout every stored secret uses (port of lib/crypto/aes-gcm.ts): a 12-byte IV, the
16-byte tag, then the ciphertext. Each caller keeps its own key, encoding, prefix and AAD, so every value Accounted
stored opens unchanged (tests/platform/test_aes_gcm.py opens fixtures sealed by the code this replaced).
"""

import hashlib
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

IV_BYTES = 12
TAG_BYTES = 16


def sha256_key(material: str) -> bytes:
  """A 32-byte key from text key material: SHA-256 of it, as every caller derives."""
  return hashlib.sha256(material.encode()).digest()


def seal_aes_gcm(key: bytes, plaintext: str, aad: str | None = None) -> bytes:
  """iv | tag | ciphertext. `aad`, when given, must be given again to open."""
  iv = os.urandom(IV_BYTES)
  sealed = AESGCM(key).encrypt(iv, plaintext.encode(), aad.encode() if aad is not None else None)
  # AESGCM appends the tag; Node's layout puts it before the ciphertext.
  return iv + sealed[-TAG_BYTES:] + sealed[:-TAG_BYTES]


def open_aes_gcm(key: bytes, sealed: bytes, aad: str | None = None) -> str:
  """Opens what seal_aes_gcm sealed; raises when the key, tag or AAD do not match (cryptography's InvalidTag)."""
  iv, tag, ciphertext = sealed[:IV_BYTES], sealed[IV_BYTES : IV_BYTES + TAG_BYTES], sealed[IV_BYTES + TAG_BYTES :]
  return AESGCM(key).decrypt(iv, ciphertext + tag, aad.encode() if aad is not None else None).decode()
