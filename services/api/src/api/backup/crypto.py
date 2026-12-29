"""Encryption of the refresh tokens in extension_data, and the signed state of the OAuth flow (port of
src/extensions/general/cloud-backup/lib/crypto.ts, ported early by import_export.api.05 part 1). The TS derived the key
from Supabase's service role key; here it is CREDENTIALS_ENCRYPTION_KEY."""

import base64
import json
import time
from dataclasses import dataclass

from api.common.aes_gcm import open_aes_gcm, seal_aes_gcm, sha256_key
from api.settings import settings

_STATE_TTL_MS = 10 * 60 * 1000


def _key() -> bytes:
  if not settings.CREDENTIALS_ENCRYPTION_KEY:
    raise RuntimeError("FORTKNOX_CREDENTIALS_ENCRYPTION_KEY is required")
  # The purpose keeps this key apart from every other one derived from the same secret.
  return sha256_key("cloud-backup:v1:" + settings.CREDENTIALS_ENCRYPTION_KEY)


def encrypt_token(plaintext: str) -> str:
  return base64.urlsafe_b64encode(seal_aes_gcm(_key(), plaintext)).decode().rstrip("=")


def decrypt_token(ciphertext: str) -> str:
  return open_aes_gcm(_key(), base64.urlsafe_b64decode(ciphertext + "=" * (-len(ciphertext) % 4)))


def _now_ms() -> int:
  return int(time.time() * 1000)


@dataclass(frozen=True, slots=True)
class OAuthState:
  user_id: str
  company_id: str
  origin: str | None


def create_oauth_state(user_id: str, company_id: str, origin: str | None = None) -> str:
  """The state parameter: sealed, valid for ten minutes, and stored nowhere. `origin` is the app or brand origin the flow
  started on, already checked. The provider always redirects to the app's host, which has no session for someone signed in
  on a brand domain, so the callback sends the browser back there."""
  payload = {"u": user_id, "c": company_id, **({"o": origin} if origin is not None else {}), "e": _now_ms() + _STATE_TTL_MS}
  return encrypt_token(json.dumps(payload))


def verify_oauth_state(state: str) -> OAuthState | None:
  """None for a state that is not ours, or too old."""
  try:
    payload = json.loads(decrypt_token(state))
    if _now_ms() > payload["e"]:
      return None
    return OAuthState(payload["u"], payload["c"], payload.get("o"))
  except Exception:
    return None
