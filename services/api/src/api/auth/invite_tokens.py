"""Invite tokens (port of src/lib/auth/invite-tokens.ts). The raw `gnubok_inv_` token is mailed; only its SHA-256
hash is stored. The prefix is a wire identifier and stays (PLAN 1 decision 2)."""

import base64
import hashlib
import os
from datetime import UTC, datetime, timedelta

INVITE_PREFIX = "gnubok_inv_"
INVITE_TTL_DAYS = 7


def _base64url(data: bytes) -> str:
  return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def hash_invite_token(token: str) -> str:
  return hashlib.sha256(token.encode()).hexdigest()


def generate_invite_token() -> tuple[str, str]:
  """(token, hash)."""
  token = f"{INVITE_PREFIX}{_base64url(os.urandom(32))}"
  return token, hash_invite_token(token)


def get_invite_expiry(now: datetime | None = None) -> datetime:
  """Seven days from now."""
  return (now or datetime.now(UTC)) + timedelta(days=INVITE_TTL_DAYS)
