"""The signer's link, /signera/<token> (port of src/lib/signing/tokens.ts, ported early by corporate.api.01). The token IS the
authentication on the public surface, so it is a credential: 32 random bytes (base64url, 43 characters), sha256-hashed at
rest, the clear token only in the URL and the mail that carried it. The same posture as the bank consent and payment signing
links, kept here because the ledger kernel imports no block."""

import re
import secrets
from hashlib import sha256
from typing import NamedTuple
from urllib.parse import quote

_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


class SigningToken(NamedTuple):
  token: str
  hash: str


def generate_signing_token() -> SigningToken:
  token = secrets.token_urlsafe(32)
  return SigningToken(token, hash_signing_token(token))


def hash_signing_token(token: str) -> str:
  return sha256(token.encode()).hexdigest()


def is_valid_signing_token_format(token: str) -> bool:
  return _TOKEN.fullmatch(token) is not None


def signing_path(token: str) -> str:
  """The signer's page."""
  return f"/signera/{quote(token, safe="-_.!~*'()")}"


def signing_url(base_url: str, token: str) -> str:
  return f"{base_url.rstrip('/')}{signing_path(token)}"
