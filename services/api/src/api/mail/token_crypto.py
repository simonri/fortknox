"""AES-256-GCM for mailbox tokens, and the signed state of the OAuth flow (port of
src/extensions/general/mail/lib/crypto.ts).

A mail grant is the hottest credential this product holds: it reads someone's correspondence. So the key is its own by
preference (FORTKNOX_MAIL_TOKEN_ENCRYPTION_KEY, 32 bytes hex) and can be rotated without touching any other secret.

Two formats, told apart by a prefix rather than by trying keys:

  v2.<base64url>   sealed with MAIL_TOKEN_ENCRYPTION_KEY. Read only with that key: without it the token is unusable, never
                   retried with another key.
  <base64url>      legacy, sealed with a key derived from the server secret. Always read with the derived key, so setting
                   the dedicated key never strands a stored grant; the connection re-seals it in the new format the next
                   time it reads it (api.mail.connections.get_access_token).

Without the dedicated key everything is sealed the legacy way, so local development and self-hosted deployments work before
anyone sets it. base64url has no '.', so no legacy ciphertext can start with the prefix. The TS derived the legacy key from
Supabase's service role key; here it is CREDENTIALS_ENCRYPTION_KEY, as for the cloud backup.
"""

import base64
import hashlib
import json
import re
import secrets
import time
from dataclasses import dataclass
from typing import Final

from api.common.aes_gcm import open_aes_gcm, seal_aes_gcm, sha256_key
from api.settings import settings

DEDICATED_PREFIX: Final = "v2."
STATE_TTL_MS: Final = 10 * 60 * 1000


class MailTokenKeyError(Exception):
  """A token that cannot be read or sealed because a key is missing or malformed."""


def b64url_encode(data: bytes) -> str:
  return base64.urlsafe_b64encode(data).decode().rstrip("=")


def b64url_decode(value: str) -> bytes:
  """Buffer.from(value, 'base64url'), padded or not."""
  bare = value.rstrip("=")
  if len(bare) % 4 == 1:
    bare = bare[:-1]
  return base64.urlsafe_b64decode(bare + "=" * (-len(bare) % 4))


def _dedicated_key() -> bytes | None:
  """None when MAIL_TOKEN_ENCRYPTION_KEY is unset."""
  raw = settings.MAIL_TOKEN_ENCRYPTION_KEY.strip()
  if not raw:
    return None
  if not re.fullmatch(r"[0-9a-fA-F]{64}", raw):
    raise MailTokenKeyError("FORTKNOX_MAIL_TOKEN_ENCRYPTION_KEY must be 32 bytes of hex: openssl rand -hex 32 | tr -d '\\n'")
  return bytes.fromhex(raw)


def _derived_key() -> bytes:
  if not settings.CREDENTIALS_ENCRYPTION_KEY:
    raise MailTokenKeyError("FORTKNOX_CREDENTIALS_ENCRYPTION_KEY is required for legacy mail tokens")
  return sha256_key("mail-connections:v1:" + settings.CREDENTIALS_ENCRYPTION_KEY)


def encrypt_token(plaintext: str) -> str:
  key = _dedicated_key()
  if key is not None:
    return DEDICATED_PREFIX + b64url_encode(seal_aes_gcm(key, plaintext))
  return b64url_encode(seal_aes_gcm(_derived_key(), plaintext))


def decrypt_token(ciphertext: str) -> str:
  if ciphertext.startswith(DEDICATED_PREFIX):
    key = _dedicated_key()
    # Fail closed: a token sealed with the dedicated key is never tried with the derived one, which would only turn a
    # configuration error into a confusing authentication failure.
    if key is None:
      raise MailTokenKeyError("This mail token needs FORTKNOX_MAIL_TOKEN_ENCRYPTION_KEY, which is not set")
    return open_aes_gcm(key, b64url_decode(ciphertext[len(DEDICATED_PREFIX) :]))
  return open_aes_gcm(_derived_key(), b64url_decode(ciphertext))


def should_reseal(ciphertext: str) -> bool:
  """Whether a stored ciphertext is in the legacy format while the dedicated key is available, so reading it is the moment to
  re-seal it. False when the key is unset or malformed: then there is nothing better to seal it with."""
  if ciphertext.startswith(DEDICATED_PREFIX):
    return False
  try:
    return _dedicated_key() is not None
  except MailTokenKeyError:
    return False


def _now_ms() -> int:
  return int(time.time() * 1000)


@dataclass(frozen=True, slots=True)
class OAuthState:
  user_id: str
  company_id: str
  # PKCE code verifier; None for a flow started without one.
  code_verifier: str | None
  # The allowlisted origin (the app or a brand domain) the consent started on. Google redirects to the one registered
  # callback on the canonical host, which carries no session for someone signed in on a brand domain, so the callback sends
  # the browser back there. Sealed, so it cannot be pointed anywhere else.
  origin: str | None


@dataclass(frozen=True, slots=True)
class OAuthFlow:
  state: str
  code_challenge: str


def create_oauth_state(user_id: str, company_id: str, code_verifier: str | None = None, origin: str | None = None) -> str:
  """The signed state: stateless and valid for ten minutes, so a callback needs no database round trip to be trusted."""
  payload = {
    "u": user_id,
    "c": company_id,
    "e": _now_ms() + STATE_TTL_MS,
    **({"v": code_verifier} if code_verifier else {}),
    **({"o": origin} if origin else {}),
  }
  return encrypt_token(json.dumps(payload))


def create_oauth_flow(user_id: str, company_id: str, origin: str | None = None) -> OAuthFlow:
  """A new consent flow: the signed state, carrying a fresh PKCE verifier (RFC 7636) inside its encryption, and the S256
  challenge for the authorization URL. The browser only ever holds the encrypted state, so an intercepted code is worthless
  without the state it was issued with."""
  code_verifier = b64url_encode(secrets.token_bytes(32))
  return OAuthFlow(create_oauth_state(user_id, company_id, code_verifier, origin), pkce_s256_challenge(code_verifier))


def pkce_s256_challenge(code_verifier: str) -> str:
  """The S256 transform of RFC 7636 section 4.2."""
  return b64url_encode(hashlib.sha256(code_verifier.encode("ascii")).digest())


def verify_oauth_state(state: str) -> OAuthState | None:
  """None for a state that is not ours, or too old."""
  try:
    payload = json.loads(decrypt_token(state))
    if _now_ms() > payload["e"]:
      return None
    return OAuthState(payload["u"], payload["c"], payload.get("v"), payload.get("o"))
  except Exception:
    return None
