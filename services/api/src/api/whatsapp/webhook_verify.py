"""Meta webhook authenticity checks (port of src/extensions/general/whatsapp-inbox/lib/webhook-verify.ts).

POST: X-Hub-Signature-256 is 'sha256=' + hex(HMAC-SHA256(raw body, app secret)). It is checked before any JSON parse: a body that
fails the HMAC is untrusted input and must never reach a parser.

GET: the one-time subscription handshake sends hub.verify_token; hub.challenge is echoed only when the token matches.
"""

import hashlib
import hmac
import re

_SIGNATURE_PREFIX = "sha256="
_HEX_PAIRS = re.compile(r"(?:[0-9a-fA-F]{2})*")


def verify_meta_signature(raw_body: bytes, header: str | None, app_secret: str) -> bool:
  if not header or not app_secret:
    return False
  pairs = _HEX_PAIRS.match(header.removeprefix(_SIGNATURE_PREFIX))
  # Buffer.from(x, 'hex'): invalid hex ends the value, so a malformed header is a short one, not an exception.
  provided = bytes.fromhex(pairs[0]) if pairs else b""
  return hmac.compare_digest(hmac.new(app_secret.encode(), raw_body, hashlib.sha256).digest(), provided)


def verify_challenge_token(token: str | None, expected: str | None) -> bool:
  """Constant-time compare of the GET handshake's hub.verify_token."""
  if not token or not expected:
    return False
  return hmac.compare_digest(token.encode("utf-8", "replace"), expected.encode())
