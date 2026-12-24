"""The clear token of a link that is its own login (src/lib/bank-feed/invites.ts generateInviteToken, hashInviteToken and
isValidInviteTokenFormat), ported early by purchasing.api.07 for the attest mails' links; the signatory link itself
(banking.api.11) uses the same three.

32 random bytes, sha256-hashed at rest: the clear token exists only in the URL and the mail that carried it. Never store
or log it.
"""

import base64
import hashlib
import re
import secrets
from typing import NamedTuple

# 32 bytes base64url = 43 chars, alphabet [A-Za-z0-9_-].
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


class InviteToken(NamedTuple):
  token: str
  hash: str


def generate_invite_token() -> InviteToken:
  token = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
  return InviteToken(token=token, hash=hash_invite_token(token))


def hash_invite_token(token: str) -> str:
  return hashlib.sha256(token.encode("utf-8")).hexdigest()


def is_valid_invite_token_format(token: str) -> bool:
  return _TOKEN.fullmatch(token) is not None
