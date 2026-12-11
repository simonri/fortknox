"""Stateless OAuth authorization codes (port of src/lib/auth/oauth-codes.ts, ported early by auth.api.01).

A code is the AES-256-GCM sealed JSON payload (iv 12 | tag 16 | ciphertext, base64url), valid five minutes; the
integration OAuth callbacks (Stripe, Zettle) mint and read them. Accounted keyed the cipher with
SHA-256(SUPABASE_SERVICE_ROLE_KEY); Fortknox has no service-role key, so the key is SHA-256 of
FORTKNOX_CREDENTIALS_ENCRYPTION_KEY, the server secret that already guards third-party credentials. At f55bc8614 the
sealing moved into src/lib/crypto/aes-gcm.ts (platform.api.09) with the same layout, which this module writes inline.
"""

import base64
import hashlib
import json
import os
import time
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

CODE_TTL_MS = 5 * 60 * 1000


def _key() -> bytes:
  from api.settings import settings

  secret = settings.CREDENTIALS_ENCRYPTION_KEY
  if not secret:
    raise ValueError("CREDENTIALS_ENCRYPTION_KEY is required")
  return hashlib.sha256(secret.encode()).digest()


def _now_ms() -> int:
  return int(time.time() * 1000)


def _b64url(data: bytes) -> str:
  return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64url_decode(value: str) -> bytes:
  """Buffer.from(value, 'base64url'): lenient, stops at the first character outside the alphabet."""
  valid = []
  for ch in value:
    if ch.isalnum() or ch in "-_":
      valid.append(ch)
    elif ch == "=":
      break
    else:
      break
  text = "".join(valid)
  return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def create_auth_code(payload: dict[str, Any], *, now: int | None = None) -> str:
  """Seal {userId, codeChallenge, redirectUri, scopes?, companyId?, companyIds?, readOnlyCompanyIds?,
  partnerClientId?} with exp. partnerClientId (f55bc8614) is the oauth_partner_clients slug /authorize resolved the
  redirect URI to: /token records the key under that client and, when it holds a secret, exchanges the code only for a
  request that authenticates as it."""
  data = {**payload, "exp": (_now_ms() if now is None else now) + CODE_TTL_MS}
  key = _key()
  iv = os.urandom(12)
  sealed = AESGCM(key).encrypt(iv, json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode(), None)
  ciphertext, tag = sealed[:-16], sealed[-16:]
  return _b64url(iv + tag + ciphertext)


def decrypt_auth_code(code: str, *, now: int | None = None) -> dict[str, Any] | None:
  """The payload, or None for a tampered, malformed or expired code."""
  try:
    key = _key()
    combined = _b64url_decode(code)
    iv, tag, ciphertext = combined[:12], combined[12:28], combined[28:]
    payload = json.loads(AESGCM(key).decrypt(iv, ciphertext + tag, None).decode())
    if (_now_ms() if now is None else now) > payload["exp"]:
      return None
    return payload
  except Exception:
    return None


def verify_pkce(code_verifier: str, code_challenge: str) -> bool:
  """base64url(SHA-256(verifier)) == challenge; an empty challenge never verifies."""
  return _b64url(hashlib.sha256(code_verifier.encode()).digest()) == code_challenge


def hash_auth_code(code: str) -> str:
  return hashlib.sha256(code.encode()).hexdigest()
