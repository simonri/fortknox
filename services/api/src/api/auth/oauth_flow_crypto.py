"""At-rest encryption for the secrets an oauth_flows row holds between /authorize and /callback (port of
src/lib/auth/oauth-flow-crypto.ts, ported early by auth.api.01 from auth.api.02).

AES-256-GCM under a purpose-scoped derivation of the server secret, with the row identity as additional
authenticated data so a ciphertext cannot be moved between rows or columns. Plaintext or unreadable values never
decrypt. Accounted derived the key as SHA-256("oauth-flows:v1:" + SUPABASE_SERVICE_ROLE_KEY); Fortknox has no
service-role key, so the secret is FORTKNOX_CREDENTIALS_ENCRYPTION_KEY (as for oauth_codes, DECISIONS 2026-11-15).
At f55bc8614 the sealing moved into src/lib/crypto/aes-gcm.ts (platform.api.09) with the same iv | tag | ciphertext
layout and AAD, which this module writes inline.
"""

import base64
import hashlib
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class OAuthFlowCryptoError(ValueError):
  """A value that is not a readable ciphertext for this context."""


def _key() -> bytes:
  from api.settings import settings

  secret = settings.CREDENTIALS_ENCRYPTION_KEY
  if not secret:
    raise ValueError("CREDENTIALS_ENCRYPTION_KEY is required")
  return hashlib.sha256(("oauth-flows:v1:" + secret).encode()).digest()


def _b64url(data: bytes) -> str:
  return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64url_decode(value: str) -> bytes:
  """Buffer.from(value, 'base64url'): stops at the first character outside the alphabet."""
  valid = []
  for ch in value:
    if ch.isascii() and (ch.isalnum() or ch in "-_+/"):
      valid.append(ch)
    elif ch == "=":
      break
    else:
      break
  text = "".join(valid).replace("+", "-").replace("/", "_")
  text = text[: len(text) - (len(text) % 4 == 1)]  # a dangling single character carries no byte
  return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def encrypt_oauth_flow_value(plaintext: str, context: str) -> str:
  iv = os.urandom(12)
  sealed = AESGCM(_key()).encrypt(iv, plaintext.encode(), context.encode())
  # AESGCM appends the 16-byte tag; Node's layout is iv | tag | ciphertext.
  ciphertext, tag = sealed[:-16], sealed[-16:]
  return "v1:" + _b64url(iv + tag + ciphertext)


def decrypt_oauth_flow_value(ciphertext: str, context: str) -> str:
  if not ciphertext.startswith("v1:"):
    raise OAuthFlowCryptoError("Invalid OAuth flow ciphertext")
  combined = _b64url_decode(ciphertext[3:])
  iv, tag, body = combined[:12], combined[12:28], combined[28:]
  try:
    return AESGCM(_key()).decrypt(iv, body + tag, context.encode()).decode()
  except Exception as e:
    raise OAuthFlowCryptoError("Unsupported state or unable to authenticate data") from e
