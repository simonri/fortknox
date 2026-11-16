"""BankID helpers (port of src/lib/auth/bankid.ts and bankid-flags.ts).

BankID is only available on the hosted deployment (it needs TIC's Identity API). Self-hosted deployments never show
the BankID option.

Personnummer are stored twice in bankid_identities: a SHA-256 hash for lookup and an AES-256-GCM ciphertext
(iv 12 | tag 16 | ciphertext) for display in settings.
"""

import hashlib
import json
import os
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from api.common.public_flags import flag_enabled, is_self_hosted


def is_bankid_enabled() -> bool:
  from api.settings import settings

  if is_self_hosted():
    return False
  return flag_enabled(settings.BANKID_ENABLED)


def hash_personal_number(personal_number: str) -> str:
  """SHA-256 hash of a personnummer for fast DB lookup."""
  return hashlib.sha256(personal_number.encode()).hexdigest()


def _encryption_key() -> bytes:
  from api.settings import settings

  key = settings.BANKID_ENCRYPTION_KEY
  if not key:
    raise ValueError("BANKID_ENCRYPTION_KEY is required for BankID operations")
  return bytes.fromhex(key)


def encrypt_personal_number(personal_number: str) -> bytes:
  """AES-256-GCM encrypt a personnummer for storage: iv (12) + tag (16) + ciphertext."""
  key = _encryption_key()
  iv = os.urandom(12)
  sealed = AESGCM(key).encrypt(iv, personal_number.encode(), None)
  ciphertext, tag = sealed[:-16], sealed[-16:]
  return iv + tag + ciphertext


def decrypt_personal_number(data: bytes) -> str:
  """AES-256-GCM decrypt a stored personnummer; raises on a tampered value."""
  key = _encryption_key()
  iv, tag, ciphertext = data[:12], data[12:28], data[28:]
  return AESGCM(key).decrypt(iv, ciphertext + tag, None).decode()


def encrypt_personal_number_for_storage(personal_number: str) -> str:
  r"""The ciphertext as bytea's `\x`-prefixed hex text (what PostgREST took and gave back)."""
  return "\\x" + encrypt_personal_number(personal_number).hex()


def _is_serialized_buffer(value: Any) -> bool:
  return isinstance(value, dict) and value.get("type") == "Buffer" and isinstance(value.get("data"), list)


def decrypt_stored_personal_number(stored: str | bytes | dict[str, Any]) -> str:
  r"""Decode and decrypt a personal_number_enc value: raw bytes (the column as SQLAlchemy reads it), `\x`-hex text,
  or a legacy JSON-serialized Node Buffer (`{"type":"Buffer","data":[...]}`, as an object or as its UTF-8 text in
  the column), which rows written before Accounted's migration 20260727170000 hold."""
  if isinstance(stored, bytes | bytearray | memoryview):
    raw = bytes(stored)
  elif isinstance(stored, str):
    raw = bytes.fromhex(stored[2:]) if stored.startswith("\\x") else stored.encode()
  elif _is_serialized_buffer(stored):
    raw = bytes(stored["data"])
  else:
    raise ValueError("Unsupported personal_number_enc value")

  # Legacy JSON-serialized Buffer stored as text: unwrap to the real bytes.
  if raw[:1] == b"{":
    try:
      parsed = json.loads(raw.decode())
    except ValueError:
      parsed = None
    if _is_serialized_buffer(parsed):
      raw = bytes(parsed["data"])

  return decrypt_personal_number(raw)


def mask_personal_number(personal_number: str) -> str:
  """Mask a personnummer for display: "XXXXXXXX-1234"."""
  if len(personal_number) < 4:
    return "****"
  last4 = personal_number[-4:]
  masked = "XXXXXXXX" if len(personal_number) == 12 else "XXXXXX"
  return f"{masked}-{last4}"
