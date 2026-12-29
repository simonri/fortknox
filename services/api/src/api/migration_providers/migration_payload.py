"""Sealed source snapshots of a migration's records (port of src/lib/providers/migration-payload.ts). They can contain
private customer identities, so they have the key lifecycle of the encrypted customer register with a KDF salt of their
own, and what Accounted sealed opens here."""

import base64
import hashlib
from functools import cache
from typing import Any, TypedDict

from api.common.aes_gcm import open_aes_gcm, seal_aes_gcm
from api.common.js_json import js_stringify, json_parse, to_js_value
from api.salary.personnummer import PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED, PersonnummerEncryptionNotConfiguredError, _env_key


class SealedPayload(TypedDict):
  payload: str
  payload_hash: str
  """SHA-256 of the JSON text: the same source gives the same digest, whatever the seal's randomness."""


@cache
def _derived(secret: str) -> bytes:
  return hashlib.scrypt(secret.encode(), salt=b"accounted-provider-migration-v1", n=16384, r=8, p=1, dklen=32)


def _key() -> bytes:
  secret = _env_key()
  if not secret:
    raise PersonnummerEncryptionNotConfiguredError(PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED)
  return _derived(secret)


def seal_migration_payload(value: Any) -> SealedPayload:
  plaintext = js_stringify(to_js_value(value))
  return {"payload": base64.b64encode(seal_aes_gcm(_key(), plaintext)).decode(), "payload_hash": hashlib.sha256(plaintext.encode()).hexdigest()}


def open_migration_payload(payload: str) -> Any:
  return json_parse(open_aes_gcm(_key(), base64.b64decode(payload)))
